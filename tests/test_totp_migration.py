"""Upgrade and downgrade only isolated test databases, never the live volume."""
import json
import sqlite3

import pytest
from alembic import command
from alembic.config import Config

from hushcast import auth
from hushcast.config import get_config


def test_credential_migration_and_safe_downgrade(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    monkeypatch.setenv("HUSHCAST_CONFIG_DIR", str(config_dir))
    get_config.cache_clear()
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "e2f7c90a4b61")
    db = config_dir / "hushcast.db"
    password_hash = auth.hash_password("test-password")
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO settings (key,value,is_secret) VALUES (?,?,1)",
                     ("auth_username", json.dumps("owner")))
        conn.execute("INSERT INTO settings (key,value,is_secret) VALUES (?,?,1)",
                     ("auth_password_hash", json.dumps(password_hash)))
    command.upgrade(cfg, "head")
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT username,password_hash,totp_secret_ciphertext FROM auth_accounts").fetchone()
        assert row == ("owner", password_hash, None)
        assert auth.verify_password("test-password", row[1])
        assert conn.execute("SELECT count(*) FROM settings WHERE key LIKE 'auth_%'").fetchone()[0] == 0
        conn.execute("UPDATE auth_accounts SET totp_secret_ciphertext='ciphertext'")
    with pytest.raises(RuntimeError, match="cannot downgrade enrolled"):
        command.downgrade(cfg, "e2f7c90a4b61")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE auth_accounts SET totp_secret_ciphertext=NULL")
    command.downgrade(cfg, "e2f7c90a4b61")
    with sqlite3.connect(db) as conn:
        restored = dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'auth_%'").fetchall())
    assert json.loads(restored["auth_username"]) == "owner"
    assert json.loads(restored["auth_password_hash"]) == password_hash
    get_config.cache_clear()
