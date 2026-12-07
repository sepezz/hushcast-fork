"""TOTP integration tests use isolated SQLite files and disposable test keys."""
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pyotp
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from hushcast import auth
from hushcast.config import get_config
from hushcast.db import session_factory
from hushcast.models import AuthAccount, AuthLoginChallenge, Episode, Feed, utcnow


@pytest.fixture
def client(tmp_path, monkeypatch):
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    data.mkdir()
    key = tmp_path / "key"
    key.write_bytes(Fernet.generate_key())
    monkeypatch.setenv("HUSHCAST_CONFIG_DIR", str(config))
    monkeypatch.setenv("HUSHCAST_DATA_DIR", str(data))
    monkeypatch.setenv("HUSHCAST_TOTP_KEY_FILE", str(key))
    monkeypatch.setenv("HUSHCAST_ALLOWED_ORIGIN", "https://hushcast.example.com")
    monkeypatch.setenv("HUSHCAST_SECURE_COOKIES", "true")
    monkeypatch.delenv("HUSHCAST_AUTH", raising=False)
    monkeypatch.setattr(auth, "FAILED_LOGIN_DELAY_S", 0)
    get_config.cache_clear()
    from hushcast import settings_store
    settings_store.invalidate_cache()
    from hushcast.main import app
    with TestClient(app, base_url="https://hushcast.example.com",
                    headers={"Origin": "https://hushcast.example.com"}) as test_client:
        yield test_client, config, key
    get_config.cache_clear()


def setup_account(client):
    response = client.post("/api/auth/setup", json={"username": "owner", "password": "correct-password"})
    assert response.status_code == 200


def enrol(client):
    response = client.post("/api/auth/2fa/setup", json={"current_password": "correct-password"})
    assert response.status_code == 200, response.text
    secret = response.json()["manual_key"]
    response = client.post("/api/auth/2fa/confirm", json={"code": pyotp.TOTP(secret).now()})
    assert response.status_code == 200, response.text
    return secret, response.json()["recovery_codes"]


def test_setup_confirmation_encryption_and_one_time_codes(client):
    c, config, _ = client
    setup_account(c)
    assert c.post("/api/auth/2fa/setup", json={"current_password": "wrong"}).status_code == 403
    response = c.post("/api/auth/2fa/setup", json={"current_password": "correct-password"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["referrer-policy"] == "no-referrer"
    secret = response.json()["manual_key"]
    assert len(secret) >= 32
    assert pyotp.parse_uri(response.json()["provisioning_uri"]).secret == secret
    assert secret.encode() not in (config / "hushcast.db").read_bytes()
    assert c.post("/api/auth/2fa/confirm", json={"code": "000000"}).status_code == 401
    assert c.get("/api/auth/2fa/status").json()["enabled"] is False
    old = c.cookies[auth.COOKIE_NAME]
    confirmation = c.post("/api/auth/2fa/confirm", json={"code": pyotp.TOTP(secret).now()})
    assert confirmation.status_code == 200
    codes = confirmation.json()["recovery_codes"]
    assert len(codes) == len(set(codes)) == 8
    assert all(len(code.replace("-", "")) == 32 for code in codes)
    raw_db = (config / "hushcast.db").read_bytes()
    assert secret.encode() not in raw_db
    assert all(code.encode() not in raw_db for code in codes)
    assert c.get("/api/auth/2fa/status").json() == {"enabled": True, "recovery_codes_remaining": 8}
    assert c.post("/api/auth/2fa/confirm", json={"code": pyotp.TOTP(secret).now()}).status_code == 409
    c.cookies.set(auth.COOKIE_NAME, old, domain="hushcast.example.com", path="/")
    assert c.get("/api/settings").status_code == 401


def test_pending_cancel_and_expiry(client):
    c, _, _ = client
    setup_account(c)
    response = c.post("/api/auth/2fa/setup", json={"current_password": "correct-password"})
    secret = response.json()["manual_key"]
    assert c.post("/api/auth/2fa/cancel").status_code == 200
    assert c.post("/api/auth/2fa/confirm", json={"code": pyotp.TOTP(secret).now()}).status_code == 409
    assert c.get("/api/auth/2fa/status").json()["enabled"] is False


def test_pre_auth_totp_replay_and_recovery(client):
    c, _, _ = client
    setup_account(c)
    secret, codes = enrol(c)
    c.post("/api/auth/logout")
    login = c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
    assert login.json() == {"two_factor_required": True}
    assert auth.CHALLENGE_COOKIE in c.cookies
    assert auth.COOKIE_NAME not in c.cookies
    for path in ("/api/settings", "/api/feeds", "/api/system/status"):
        assert c.get(path).status_code == 401
    assert c.get("/p/bad-token/test/feed.xml").status_code == 404
    assert c.head("/p/bad-token/audio/1.mp3").status_code == 404
    assert c.post("/api/auth/2fa/verify", json={"code": "bad"}).status_code == 401
    token = c.cookies[auth.CHALLENGE_COOKIE]
    result = c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(secret).at((int(time.time() // 30) + 1) * 30)})
    assert result.status_code == 200, result.text
    assert c.get("/api/settings").status_code == 200
    c.cookies.set(auth.CHALLENGE_COOKIE, token, domain="hushcast.example.com", path="/")
    assert c.post("/api/auth/2fa/verify", json={"code": codes[0]}).status_code == 401
    c.post("/api/auth/logout")
    assert c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"}).status_code == 200
    assert c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(secret).now()}).status_code == 401
    assert c.post("/api/auth/2fa/verify", json={"code": codes[0]}).status_code == 200
    c.post("/api/auth/logout")
    c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
    assert c.post("/api/auth/2fa/verify", json={"code": codes[0]}).status_code == 401
    assert c.post("/api/auth/2fa/verify", json={"code": codes[1]}).status_code == 200


def test_recovery_regeneration_disable_and_cookie_flags(client):
    c, _, _ = client
    setup_account(c)
    secret, codes = enrol(c)
    old = c.cookies[auth.COOKIE_NAME]
    # Use a future adjacent step to avoid replaying the enrolment step.
    future = pyotp.TOTP(secret).at((int(time.time() // 30) + 1) * 30)
    regenerated = c.post("/api/auth/2fa/recovery-codes", json={"current_password": "correct-password", "code": future})
    assert regenerated.status_code == 200, regenerated.text
    new_codes = regenerated.json()["recovery_codes"]
    assert len(new_codes) == 8
    c.cookies.set(auth.COOKIE_NAME, old, domain="hushcast.example.com", path="/")
    assert c.get("/api/settings").status_code == 401
    c.cookies.set(auth.COOKIE_NAME, regenerated.cookies[auth.COOKIE_NAME], domain="hushcast.example.com", path="/")
    assert c.post("/api/auth/2fa/disable", json={"current_password": "bad", "code": new_codes[0]}).status_code == 403
    disabled = c.post("/api/auth/2fa/disable", json={"current_password": "correct-password", "code": new_codes[0]})
    assert disabled.status_code == 200
    assert c.get("/api/auth/2fa/status").json()["enabled"] is False
    c.post("/api/auth/logout")
    assert c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"}).json()["authenticated"] is True
    cookie = c.cookies[auth.COOKIE_NAME]
    assert cookie
    assert "Secure" in c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"}).headers["set-cookie"]
    assert "HttpOnly" in c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"}).headers["set-cookie"]
    assert "SameSite=lax" in c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"}).headers["set-cookie"]
    assert codes[0] not in new_codes


def test_origin_rejection_and_auth_disabled(client, monkeypatch):
    c, _, _ = client
    setup_account(c)
    assert c.post("/api/auth/change", json={"current_password": "correct-password"},
                  headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.get("/api/settings", headers={"Origin": "https://evil.example"}).status_code == 200
    monkeypatch.setenv("HUSHCAST_AUTH", "disabled")
    get_config.cache_clear()
    assert c.post("/api/auth/2fa/setup", json={"current_password": "correct-password"}).status_code == 409


def test_expired_challenge_attempt_limit_and_cooldown(client):
    c, _, _ = client
    setup_account(c)
    _, codes = enrol(c)
    c.post("/api/auth/logout")
    c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})

    async def expire_challenge():
        async with session_factory()() as session:
            challenge = (await session.execute(select(AuthLoginChallenge))).scalars().first()
            challenge.expires_at = utcnow() - timedelta(seconds=1)
            await session.commit()

    c.portal.call(expire_challenge)
    assert c.post("/api/auth/2fa/verify", json={"code": codes[0]}).status_code == 401
    c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
    for _ in range(5):
        assert c.post("/api/auth/2fa/verify", json={"code": "not-a-code"}).status_code == 401
    assert c.post("/api/auth/2fa/verify", json={"code": codes[0]}).status_code == 401
    assert c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"}).status_code == 429

    async def clear_cooldown():
        async with session_factory()() as session:
            account = (await session.execute(select(AuthAccount))).scalar_one()
            account.cooldown_until = utcnow() - timedelta(seconds=1)
            await session.commit()

    c.portal.call(clear_cooldown)
    assert c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"}).status_code == 200
    assert c.post("/api/auth/2fa/verify", json={"code": codes[0]}).status_code == 200


def test_feed_and_audio_remain_token_only(client, tmp_path):
    c, _, _ = client
    setup_account(c)
    token = c.get("/api/settings").json()["feed_token"]
    audio_path = tmp_path / "audio.mp3"
    audio_path.write_bytes(b"abc123")

    async def seed():
        async with session_factory()() as session:
            feed = Feed(slug="test-show", source_url="https://example.invalid/feed.xml", title="Test")
            session.add(feed)
            await session.flush()
            episode = Episode(feed_id=feed.id, guid="episode-1", title="Episode",
                              source_enclosure_url="https://example.invalid/a.mp3",
                              status="processed", processed_path=str(audio_path))
            session.add(episode)
            await session.commit()
            return episode.id

    episode_id = c.portal.call(seed)
    _, _ = enrol(c)
    c.post("/api/auth/logout")
    c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
    assert c.get(f"/p/{token}/test-show/feed.xml").status_code == 200
    assert c.get(f"/p/{token}/audio/{episode_id}.mp3").content == b"abc123"
    assert c.head(f"/p/{token}/audio/{episode_id}.mp3").status_code == 200
    assert c.get("/p/wrong/test-show/feed.xml").status_code == 404
    assert c.get(f"/p/wrong/audio/{episode_id}.mp3").status_code == 404


def test_missing_key_and_invalid_ciphertext_fail_closed(client):
    c, _, key = client
    setup_account(c)
    secret, _ = enrol(c)
    assert secret
    key.unlink()
    with pytest.raises(RuntimeError, match="key"):
        auth._decrypt("ciphertext")
    key.write_bytes(Fernet.generate_key())
    with pytest.raises(RuntimeError, match="ciphertext"):
        auth._decrypt("ciphertext")


def test_concurrent_challenge_and_recovery_consumption(client):
    c, _, _ = client
    setup_account(c)
    _, codes = enrol(c)
    c.post("/api/auth/logout")
    c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
    token = c.cookies[auth.CHALLENGE_COOKIE]
    from hushcast.main import app

    def verify_once():
        worker = TestClient(app, base_url="https://hushcast.example.com",
                            headers={"Origin": "https://hushcast.example.com"})
        worker.cookies.set(auth.CHALLENGE_COOKIE, token, domain="hushcast.example.com", path="/")
        return worker.post("/api/auth/2fa/verify", json={"code": codes[0]}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: verify_once(), range(2)))
    assert sorted(results) == [200, 401]
    c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
    assert c.post("/api/auth/2fa/verify", json={"code": codes[0]}).status_code == 401


def test_totp_window_and_pending_expiry(client):
    c, _, _ = client
    setup_account(c)
    response = c.post("/api/auth/2fa/setup", json={"current_password": "correct-password"})
    secret = response.json()["manual_key"]
    current = int(time.time() // 30)
    totp = pyotp.TOTP(secret)
    assert auth._totp_step(secret, totp.at(current * 30)) == current
    assert auth._totp_step(secret, totp.at((current - 1) * 30)) == current - 1
    assert auth._totp_step(secret, totp.at((current + 1) * 30)) == current + 1
    assert auth._totp_step(secret, totp.at((current + 3) * 30)) is None

    async def expire_pending():
        async with session_factory()() as session:
            account = (await session.execute(select(AuthAccount))).scalar_one()
            account.pending_expires_at = utcnow() - timedelta(seconds=1)
            await session.commit()

    c.portal.call(expire_pending)
    assert c.post("/api/auth/2fa/confirm", json={"code": totp.now()}).status_code == 409
    assert c.get("/api/auth/2fa/status").json()["enabled"] is False


def test_totp_replay_across_concurrent_challenges(client):
    c, _, _ = client
    setup_account(c)
    secret, _ = enrol(c)
    c.post("/api/auth/logout")
    c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
    token_a = c.cookies[auth.CHALLENGE_COOKIE]
    c.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
    token_b = c.cookies[auth.CHALLENGE_COOKIE]
    code = pyotp.TOTP(secret).at((int(time.time() // 30) + 1) * 30)
    from hushcast.main import app

    def verify_with(token):
        worker = TestClient(app, base_url="https://hushcast.example.com",
                            headers={"Origin": "https://hushcast.example.com"})
        worker.cookies.set(auth.CHALLENGE_COOKIE, token, domain="hushcast.example.com", path="/")
        return worker.post("/api/auth/2fa/verify", json={"code": code}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(verify_with, (token_a, token_b)))
    assert sorted(results) == [200, 401]
