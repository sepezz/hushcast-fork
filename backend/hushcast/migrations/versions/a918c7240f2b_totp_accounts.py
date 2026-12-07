"""Move built-in credentials to an account and add TOTP state.

Downgrade refuses to discard an enabled factor. Restore a matching database
backup when rolling back an installation that has enrolled in 2FA.
"""
import json
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "a918c7240f2b"
down_revision = "e2f7c90a4b61"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_accounts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("username", sa.String(200), nullable=False, unique=True),
        sa.Column("password_hash", sa.Text, nullable=False),
        sa.Column("session_version", sa.Integer, nullable=False),
        sa.Column("totp_secret_ciphertext", sa.Text),
        sa.Column("totp_confirmed_at", sa.DateTime),
        sa.Column("pending_totp_ciphertext", sa.Text),
        sa.Column("pending_expires_at", sa.DateTime),
        sa.Column("pending_session_binding", sa.String(64)),
        sa.Column("pending_attempts", sa.Integer, nullable=False),
        sa.Column("last_accepted_totp_step", sa.Integer),
        sa.Column("password_failures", sa.Integer, nullable=False),
        sa.Column("password_window_at", sa.DateTime),
        sa.Column("factor_failures", sa.Integer, nullable=False),
        sa.Column("factor_window_at", sa.DateTime),
        sa.Column("cooldown_until", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )
    op.create_table(
        "auth_recovery_codes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("account_id", sa.Integer, sa.ForeignKey("auth_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("used_at", sa.DateTime),
    )
    op.create_index("ix_auth_recovery_codes_account_id", "auth_recovery_codes", ["account_id"])
    op.create_table(
        "auth_login_challenges",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("account_id", sa.Integer, sa.ForeignKey("auth_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime, nullable=False),
        sa.Column("attempt_count", sa.Integer, nullable=False),
        sa.Column("consumed_at", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_auth_login_challenges_account_id", "auth_login_challenges", ["account_id"])

    connection = op.get_bind()
    rows = dict(connection.execute(sa.text(
        "SELECT key, value FROM settings WHERE key IN ('auth_username', 'auth_password_hash')"
    )).all())
    if len(rows) == 2:
        now = datetime.now(UTC)
        connection.execute(sa.text(
            "INSERT INTO auth_accounts (username, password_hash, session_version, pending_attempts, "
            "password_failures, factor_failures, created_at, updated_at) "
            "VALUES (:username, :password_hash, 1, 0, 0, 0, :now, :now)"
        ), {"username": json.loads(rows["auth_username"]),
            "password_hash": json.loads(rows["auth_password_hash"]), "now": now})
        connection.execute(sa.text(
            "DELETE FROM settings WHERE key IN ('auth_username', 'auth_password_hash')"
        ))
    elif rows:
        raise RuntimeError("incomplete built-in credentials; refusing auth migration")


def downgrade() -> None:
    connection = op.get_bind()
    accounts = connection.execute(sa.text(
        "SELECT username, password_hash, totp_secret_ciphertext, pending_totp_ciphertext, totp_confirmed_at "
        "FROM auth_accounts"
    )).all()
    recovery_count = connection.execute(sa.text("SELECT count(*) FROM auth_recovery_codes")).scalar_one()
    if len(accounts) > 1 or recovery_count or any(row[2] or row[3] or row[4] for row in accounts):
        raise RuntimeError("cannot downgrade enrolled or pending 2FA; restore a matching pre-2FA backup")
    if accounts:
        for key, value in (("auth_username", accounts[0][0]), ("auth_password_hash", accounts[0][1])):
            connection.execute(sa.text(
                "INSERT INTO settings (key, value, is_secret) VALUES (:key, :value, 1)"
            ), {"key": key, "value": json.dumps(value)})
    op.drop_index("ix_auth_login_challenges_account_id", table_name="auth_login_challenges")
    op.drop_table("auth_login_challenges")
    op.drop_index("ix_auth_recovery_codes_account_id", table_name="auth_recovery_codes")
    op.drop_table("auth_recovery_codes")
    op.drop_table("auth_accounts")
