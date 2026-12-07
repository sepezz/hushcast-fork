"""Built-in account authentication, signed full sessions, and optional TOTP."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from datetime import timedelta
from pathlib import Path

import pyotp
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .api.deps import get_session
from .config import get_config
from .models import AuthAccount, AuthLoginChallenge, AuthRecoveryCode, utcnow

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])
COOKIE_NAME = "hushcast_session"
CHALLENGE_COOKIE = "hushcast_pre_auth"
SESSION_TTL_S = 30 * 24 * 3600
CHALLENGE_TTL_S = 300
PENDING_TTL_S = 600
MIN_PASSWORD_LEN = 8
MAX_FIELD_LEN = 200
FAILED_LOGIN_DELAY_S = 1.0
PUBLIC_API_PATHS = {
    "/api/auth/status", "/api/auth/setup", "/api/auth/login",
    "/api/auth/logout", "/api/auth/2fa/verify",
}
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 16384, 8, 1
_signing_key: bytes | None = None


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R,
                            p=_SCRYPT_P, maxmem=64 * 1024 * 1024)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_hex, digest_hex = stored.split("$")
        if algo != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex),
                                n=int(n), r=int(r), p=int(p), maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(digest, bytes.fromhex(digest_hex))
    except (ValueError, TypeError):
        return False


def _load_secret() -> bytes:
    path = get_config().config_dir / "session_secret"
    if path.is_file():
        value = path.read_text().strip()
        if value:
            return value.encode()
    value = secrets.token_hex(32)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(value)
    return value.encode()


def _fernet() -> Fernet:
    return Fernet(_totp_key_material())


def _totp_key_material() -> bytes:
    path = get_config().totp_key_file
    if path is None:
        raise RuntimeError("TOTP encryption key file is not configured")
    try:
        key = Path(path).read_bytes().strip()
        Fernet(key)  # validate format before using it for domain-separated HMAC
        return key
    except (OSError, ValueError) as exc:
        raise RuntimeError("TOTP encryption key is unavailable or invalid") from exc


def _encrypt(secret: str) -> str:
    return _fernet().encrypt(secret.encode()).decode()


def _decrypt(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except InvalidToken as exc:
        raise RuntimeError("TOTP ciphertext cannot be decrypted") from exc


def _recovery_hash(code: str) -> str:
    normalized = re.sub(r"[\s-]", "", code).upper()
    recovery_key = hmac.new(_totp_key_material(), b"hushcast-recovery-hash-v1", hashlib.sha256).digest()
    return hmac.new(recovery_key, normalized.encode(), hashlib.sha256).hexdigest()


def _new_recovery_codes() -> list[str]:
    codes = []
    for _ in range(8):
        raw = secrets.token_hex(16).upper()
        codes.append("-".join(raw[i:i + 4] for i in range(0, 32, 4)))
    return codes


def _token_parts(token: str) -> tuple[int, int, str, int] | None:
    if _signing_key is None:
        return None
    parts = token.split(".")
    if len(parts) != 6 or parts[0] != "v2":
        return None
    try:
        account_id, version, nonce, expires = int(parts[1]), int(parts[2]), parts[3], int(parts[4])
    except ValueError:
        return None
    if expires < time.time() or not re.fullmatch(r"[0-9a-f]{32}", nonce):
        return None
    payload = ".".join(parts[:-1])
    expected = hmac.new(_signing_key, payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts[-1]):
        return None
    return account_id, version, nonce, expires


def issue_token(account: AuthAccount) -> str:
    assert _signing_key is not None
    payload = f"v2.{account.id}.{account.session_version}.{secrets.token_hex(16)}.{int(time.time()) + SESSION_TTL_S}"
    signature = hmac.new(_signing_key, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def _cookie_options(max_age: int) -> dict:
    return {"max_age": max_age, "httponly": True, "secure": get_config().secure_cookies,
            "samesite": "lax", "path": "/"}


def _set_session_cookie(response: Response, account: AuthAccount) -> None:
    response.set_cookie(COOKIE_NAME, issue_token(account), **_cookie_options(SESSION_TTL_S))


def _clear_cookie(response: Response, name: str) -> None:
    response.delete_cookie(name, path="/", secure=get_config().secure_cookies, samesite="lax")


async def refresh(session: AsyncSession) -> None:
    global _signing_key
    _signing_key = hashlib.sha256(_load_secret() + b":full-session-v2").digest()
    account = (await session.execute(select(AuthAccount))).scalar_one_or_none()
    if account and account.totp_secret_ciphertext:
        _decrypt(account.totp_secret_ciphertext)  # fail closed at startup


async def _account(session: AsyncSession) -> AuthAccount | None:
    return (await session.execute(select(AuthAccount))).scalar_one_or_none()


def mode() -> str:
    if get_config().auth_disabled:
        return "disabled"
    # The account existence is queried by the status endpoint. This remains a
    # small single-process app; setup status is initialized by refresh().
    return "login" if _account_exists else "setup"


_account_exists = False


async def initialize_mode(session: AsyncSession) -> None:
    global _account_exists
    _account_exists = await _account(session) is not None


async def request_authenticated(request: Request, session: AsyncSession) -> bool:
    if get_config().auth_disabled:
        return True
    token = request.cookies.get(COOKIE_NAME)
    parts = _token_parts(token) if token else None
    if parts is None:
        return False
    account = await session.get(AuthAccount, parts[0])
    return account is not None and account.session_version == parts[1]


def is_protected(path: str) -> bool:
    return (path == "/api" or path.startswith("/api/")) and path not in PUBLIC_API_PATHS


def check_origin(request: Request) -> None:
    if get_config().auth_disabled:
        return
    if request.method in {"GET", "HEAD", "OPTIONS"} or not request.url.path.startswith("/api/"):
        return
    # Browsers send Origin for JSON POST/PUT/PATCH/DELETE. Reject absent Origin
    # too, to avoid treating a missing header as a bypass.
    if request.headers.get("origin") != get_config().allowed_origin.rstrip("/"):
        raise HTTPException(403, "request origin not allowed")


def _status(account: AuthAccount | None, authenticated: bool) -> dict:
    m = "disabled" if get_config().auth_disabled else ("login" if account else "setup")
    return {"mode": m, "authenticated": m == "disabled" or authenticated,
            "username": account.username if authenticated and m == "login" else None}


def _require_builtin() -> None:
    if get_config().auth_disabled:
        raise HTTPException(409, "built-in authentication is disabled")


def _validate_username(username: str) -> str:
    username = username.strip()
    if not username or len(username) > MAX_FIELD_LEN:
        raise HTTPException(400, "username must be 1-200 characters")
    return username


def _validate_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LEN or len(password) > MAX_FIELD_LEN:
        raise HTTPException(400, "password must be 8-200 characters")
    return password


def _cooldown(account: AuthAccount) -> None:
    if account.cooldown_until and account.cooldown_until > utcnow():
        raise HTTPException(429, "try again later")


def _failure(account: AuthAccount, kind: str) -> None:
    now = utcnow()
    if kind == "password":
        start, count, window = account.password_window_at, account.password_failures, 60
    else:
        start, count, window = account.factor_window_at, account.factor_failures, 300
    count = count + 1 if start and now - start < timedelta(seconds=window) else 1
    if kind == "password":
        account.password_failures, account.password_window_at = count, now if count == 1 else start
    else:
        account.factor_failures, account.factor_window_at = count, now if count == 1 else start
    if count >= 5:
        account.cooldown_until = now + timedelta(seconds=min(900, 30 * 2 ** min(count - 5, 5)))


def _clear_failures(account: AuthAccount) -> None:
    account.password_failures = account.factor_failures = 0
    account.password_window_at = account.factor_window_at = account.cooldown_until = None


async def _write_lock(session: AsyncSession) -> None:
    await session.execute(text("BEGIN IMMEDIATE"))


async def _current_account(request: Request, session: AsyncSession) -> AuthAccount:
    _require_builtin()
    token = request.cookies.get(COOKIE_NAME)
    parts = _token_parts(token) if token else None
    if parts is None:
        raise HTTPException(401, "authentication required")
    account = await session.get(AuthAccount, parts[0])
    if account is None or account.session_version != parts[1]:
        raise HTTPException(401, "authentication required")
    return account


def _binding(request: Request) -> str:
    parts = _token_parts(request.cookies.get(COOKIE_NAME, ""))
    if parts is None:
        raise HTTPException(401, "authentication required")
    return hashlib.sha256(parts[2].encode()).hexdigest()


def _totp_step(secret: str, code: str, account: AuthAccount | None = None) -> int | None:
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    current = int(time.time() // 30)
    totp = pyotp.TOTP(secret, digits=6, interval=30, digest=hashlib.sha1)
    for step in (current, current - 1, current + 1):
        if (account is None or account.last_accepted_totp_step is None
                or step > account.last_accepted_totp_step) and totp.at(step * 30) == code:
            return step
    return None


async def _verify_factor(session: AsyncSession, account: AuthAccount, code: str,
                         allow_recovery: bool = True) -> bool:
    if not account.totp_secret_ciphertext:
        return False
    step = _totp_step(_decrypt(account.totp_secret_ciphertext), code, account)
    if step is not None:
        account.last_accepted_totp_step = step
        return True
    if allow_recovery and len(code) <= 64:
        digest = _recovery_hash(code)
        row = (await session.execute(select(AuthRecoveryCode).where(
            AuthRecoveryCode.account_id == account.id,
            AuthRecoveryCode.code_hash == digest,
            AuthRecoveryCode.used_at.is_(None),
        ))).scalar_one_or_none()
        if row is not None:
            row.used_at = utcnow()
            return True
    return False


class SetupBody(BaseModel):
    username: str
    password: str


class LoginBody(SetupBody):
    pass


class ChangeBody(BaseModel):
    current_password: str
    username: str | None = None
    new_password: str | None = None


class PasswordBody(BaseModel):
    current_password: str
    code: str | None = None


class CodeBody(BaseModel):
    code: str


class SecurityBody(PasswordBody):
    code: str


@router.get("/status")
async def auth_status(request: Request, session: AsyncSession = Depends(get_session)) -> dict:
    account = await _account(session)
    return _status(account, await request_authenticated(request, session))


@router.post("/setup")
async def setup(body: SetupBody, response: Response, session: AsyncSession = Depends(get_session)) -> dict:
    _require_builtin()
    await _write_lock(session)
    if await _account(session):
        raise HTTPException(409, "setup already completed")
    account = AuthAccount(username=_validate_username(body.username),
                          password_hash=hash_password(_validate_password(body.password)),
                          session_version=1, pending_attempts=0, password_failures=0, factor_failures=0)
    session.add(account)
    await session.flush()
    await session.commit()
    global _account_exists
    _account_exists = True
    _set_session_cookie(response, account)
    log.info("auth: initial credentials created")
    return _status(account, True)


@router.post("/login")
async def login(body: LoginBody, request: Request, response: Response,
                session: AsyncSession = Depends(get_session)) -> dict:
    _require_builtin()
    await _write_lock(session)
    account = await _account(session)
    if account is None:
        raise HTTPException(409, "login is not available in this mode")
    _cooldown(account)
    username_ok = hmac.compare_digest(body.username.encode(), account.username.encode())
    password_ok = verify_password(body.password, account.password_hash) if username_ok else False
    if not password_ok:
        _failure(account, "password")
        await session.commit()
        log.warning("auth: failed login")
        await asyncio.sleep(FAILED_LOGIN_DELAY_S)
        raise HTTPException(401, "invalid username or password")
    _clear_cookie(response, CHALLENGE_COOKIE)
    if account.totp_secret_ciphertext:
        # A pre-existing full cookie must not carry over this password step.
        _clear_cookie(response, COOKIE_NAME)
        token = secrets.token_urlsafe(32)
        challenge = AuthLoginChallenge(account_id=account.id,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=utcnow() + timedelta(seconds=CHALLENGE_TTL_S), attempt_count=0)
        session.add(challenge)
        await session.commit()
        response.set_cookie(CHALLENGE_COOKIE, token, **_cookie_options(CHALLENGE_TTL_S))
        response.headers["Cache-Control"] = "no-store"
        return {"two_factor_required": True}
    _clear_failures(account)
    await session.commit()
    _set_session_cookie(response, account)
    return _status(account, True)


@router.post("/2fa/verify")
async def verify_login(body: CodeBody, request: Request, response: Response,
                       session: AsyncSession = Depends(get_session)) -> dict:
    _require_builtin()
    await _write_lock(session)
    token = request.cookies.get(CHALLENGE_COOKIE, "")
    digest = hashlib.sha256(token.encode()).hexdigest()
    challenge = (await session.execute(select(AuthLoginChallenge).where(
        AuthLoginChallenge.token_hash == digest))).scalar_one_or_none()
    account = await session.get(AuthAccount, challenge.account_id) if challenge else None
    if (not challenge or not account or challenge.consumed_at or
            challenge.expires_at <= utcnow() or challenge.attempt_count >= 5):
        _clear_cookie(response, CHALLENGE_COOKIE)
        raise HTTPException(401, "invalid or expired authentication code")
    _cooldown(account)
    if not await _verify_factor(session, account, body.code):
        challenge.attempt_count += 1
        _failure(account, "factor")
        await session.commit()
        raise HTTPException(401, "invalid or expired authentication code")
    challenge.consumed_at = utcnow()
    _clear_failures(account)
    await session.commit()
    _clear_cookie(response, CHALLENGE_COOKIE)
    _set_session_cookie(response, account)
    return _status(account, True)


@router.post("/logout")
async def logout(response: Response) -> dict:
    _clear_cookie(response, COOKIE_NAME)
    _clear_cookie(response, CHALLENGE_COOKIE)
    return {"ok": True}


@router.post("/change")
async def change_credentials(body: ChangeBody, request: Request, response: Response,
                             session: AsyncSession = Depends(get_session)) -> dict:
    await _write_lock(session)
    account = await _current_account(request, session)
    _cooldown(account)
    if not verify_password(body.current_password, account.password_hash):
        _failure(account, "password")
        await session.commit()
        await asyncio.sleep(FAILED_LOGIN_DELAY_S)
        raise HTTPException(403, "current password is incorrect")
    if body.username is not None:
        account.username = _validate_username(body.username)
    if body.new_password is not None:
        account.password_hash = hash_password(_validate_password(body.new_password))
    account.session_version += 1
    _clear_failures(account)
    await session.commit()
    _set_session_cookie(response, account)
    log.info("auth: credentials updated")
    return _status(account, True)


@router.get("/2fa/status")
async def factor_status(request: Request, session: AsyncSession = Depends(get_session)) -> dict:
    account = await _current_account(request, session)
    remaining = (await session.execute(select(func.count()).select_from(AuthRecoveryCode).where(
        AuthRecoveryCode.account_id == account.id, AuthRecoveryCode.used_at.is_(None)
    ))).scalar_one()
    return {"enabled": bool(account.totp_secret_ciphertext), "recovery_codes_remaining": remaining}


@router.post("/2fa/setup")
async def factor_setup(body: PasswordBody, request: Request, response: Response,
                       session: AsyncSession = Depends(get_session)) -> dict:
    await _write_lock(session)
    account = await _current_account(request, session)
    _cooldown(account)
    if not verify_password(body.current_password, account.password_hash):
        _failure(account, "password")
        await session.commit()
        raise HTTPException(403, "reauthentication failed")
    if account.totp_secret_ciphertext and (not body.code or not await _verify_factor(session, account, body.code)):
        _failure(account, "factor")
        await session.commit()
        raise HTTPException(403, "reauthentication failed")
    secret = pyotp.random_base32(length=32)
    account.pending_totp_ciphertext = _encrypt(secret)
    account.pending_expires_at = utcnow() + timedelta(seconds=PENDING_TTL_S)
    account.pending_session_binding = _binding(request)
    account.pending_attempts = 0
    await session.commit()
    response.headers.update({"Cache-Control": "no-store", "Pragma": "no-cache",
                             "Referrer-Policy": "no-referrer"})
    return {"provisioning_uri": pyotp.TOTP(secret).provisioning_uri(
        name=account.username, issuer_name="Hushcast"), "manual_key": secret}


def _pending(account: AuthAccount, request: Request) -> str:
    if (not account.pending_totp_ciphertext or not account.pending_expires_at or
            account.pending_expires_at <= utcnow() or
            account.pending_session_binding != _binding(request)):
        raise HTTPException(409, "setup expired or unavailable")
    return _decrypt(account.pending_totp_ciphertext)


@router.post("/2fa/cancel")
async def cancel_setup(request: Request, session: AsyncSession = Depends(get_session)) -> dict:
    await _write_lock(session)
    account = await _current_account(request, session)
    _pending(account, request)
    account.pending_totp_ciphertext = account.pending_expires_at = account.pending_session_binding = None
    account.pending_attempts = 0
    await session.commit()
    return {"ok": True}


@router.post("/2fa/confirm")
async def confirm_setup(body: CodeBody, request: Request, response: Response,
                        session: AsyncSession = Depends(get_session)) -> dict:
    await _write_lock(session)
    account = await _current_account(request, session)
    _cooldown(account)
    secret = _pending(account, request)
    if account.pending_attempts >= 5:
        raise HTTPException(429, "setup attempt limit reached")
    step = _totp_step(secret, body.code)
    if step is None:
        account.pending_attempts += 1
        _failure(account, "factor")
        await session.commit()
        raise HTTPException(401, "invalid authentication code")
    account.totp_secret_ciphertext = account.pending_totp_ciphertext
    account.totp_confirmed_at = utcnow()
    account.pending_totp_ciphertext = account.pending_expires_at = account.pending_session_binding = None
    account.pending_attempts = 0
    account.last_accepted_totp_step = step
    await session.execute(delete(AuthRecoveryCode).where(AuthRecoveryCode.account_id == account.id))
    codes = _new_recovery_codes()
    session.add_all(AuthRecoveryCode(account_id=account.id, code_hash=_recovery_hash(code)) for code in codes)
    account.session_version += 1
    _clear_failures(account)
    await session.commit()
    _set_session_cookie(response, account)
    response.headers["Cache-Control"] = "no-store"
    return {"recovery_codes": codes}


@router.post("/2fa/recovery-codes")
async def regenerate_codes(body: SecurityBody, request: Request, response: Response,
                           session: AsyncSession = Depends(get_session)) -> dict:
    await _write_lock(session)
    account = await _current_account(request, session)
    _cooldown(account)
    if (not account.totp_secret_ciphertext or
            not verify_password(body.current_password, account.password_hash) or
            not await _verify_factor(session, account, body.code, allow_recovery=False)):
        _failure(account, "factor")
        await session.commit()
        raise HTTPException(403, "reauthentication failed")
    await session.execute(delete(AuthRecoveryCode).where(AuthRecoveryCode.account_id == account.id))
    codes = _new_recovery_codes()
    session.add_all(AuthRecoveryCode(account_id=account.id, code_hash=_recovery_hash(code)) for code in codes)
    account.session_version += 1
    _clear_failures(account)
    await session.commit()
    _set_session_cookie(response, account)
    response.headers["Cache-Control"] = "no-store"
    return {"recovery_codes": codes}


@router.post("/2fa/disable")
async def disable_factor(body: SecurityBody, request: Request, response: Response,
                         session: AsyncSession = Depends(get_session)) -> dict:
    await _write_lock(session)
    account = await _current_account(request, session)
    _cooldown(account)
    if (not account.totp_secret_ciphertext or
            not verify_password(body.current_password, account.password_hash) or
            not await _verify_factor(session, account, body.code)):
        _failure(account, "factor")
        await session.commit()
        raise HTTPException(403, "reauthentication failed")
    account.totp_secret_ciphertext = account.totp_confirmed_at = None
    account.pending_totp_ciphertext = account.pending_expires_at = account.pending_session_binding = None
    account.last_accepted_totp_step = None
    await session.execute(delete(AuthRecoveryCode).where(AuthRecoveryCode.account_id == account.id))
    account.session_version += 1
    _clear_failures(account)
    await session.commit()
    _set_session_cookie(response, account)
    return {"ok": True}
