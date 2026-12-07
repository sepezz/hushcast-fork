# Two-factor authentication operations

Hushcast's built-in account can optionally require an RFC 6238 authenticator code after the password. The private `/p/*` feed and audio URLs continue to use the existing feed token and do not ask for an interactive code. `HUSHCAST_AUTH=disabled` bypasses the built-in login and therefore cannot use this protection.

## Key and deployment settings

Create one Fernet key per installation with a cryptographically secure generator. Store it outside `/config`, outside Git, and outside the image. On the host, keep the key in a directory with mode `700` and give the key file mode `600`. Mount that file read-only at `/run/secrets/hushcast_totp_key`. Set `HUSHCAST_TOTP_KEY_FILE` to the container path. Keep a protected backup of the key separately from SQLite backups. Losing the key makes an enabled authenticator secret undecryptable; Hushcast refuses to start with an enabled factor it cannot decrypt.

Set `HUSHCAST_SECURE_COOKIES=true` for the HTTPS production origin. Set `HUSHCAST_ALLOWED_ORIGIN=https://hushcast.example.com`. State-changing API requests must carry that exact browser Origin. A local HTTP development setup may deliberately use `HUSHCAST_SECURE_COOKIES=false` and the exact Vite or backend browser origin, for example `http://localhost:5173`. These settings do not affect `/p/*`.

## Enrolment and recovery

In Settings → Account → Security, choose **Enable two-factor authentication**, enter the current password, scan the local QR code, and confirm one six-digit code. Save the eight recovery codes shown after confirmation. They are displayed only once. Each code can complete one login. The Account page can replace the authenticator or regenerate codes after password and second-factor verification. Replacing the authenticator keeps the old factor active until the new one is confirmed.

If both authenticator access and every recovery code are lost, there is no email or web reset. An owner must use the offline procedure below. Store the key, database backup, and recovery codes with separate access controls.

## Offline owner recovery

1. Verify physical or administrative ownership of the host. Stop the Hushcast container.
2. Make a consistent copy of the stopped `/config/hushcast.db` and retain its WAL/SHM state if present. Work inside a Linux container with the `/config` volume mounted. Never open the running database with macOS SQLite.
3. Prefer restoring a matching known-good database and encryption-key backup. If preserving current media and settings is necessary, use a controlled offline SQL transaction against the stopped database: clear `auth_accounts.totp_secret_ciphertext`, `totp_confirmed_at`, pending TOTP fields, and `last_accepted_totp_step`; delete that account's `auth_recovery_codes` and `auth_login_challenges`; and increment its `session_version`. Do not alter the password hash or feed token. Check `PRAGMA integrity_check` and `PRAGMA foreign_key_check` before restarting.
4. Restart only Hushcast. Log in with the existing password, then enrol a new authenticator and save new recovery codes. Review access to old backups and key material.

This is an offline administrative action, not an HTTP recovery endpoint. The old image does not enforce 2FA. If rolling back the image after enrolment, restore its matching pre-migration database backup as well; an image-only rollback is unsafe.
