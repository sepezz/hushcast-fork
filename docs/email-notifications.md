# Operational email alerts

Settings → Notifications has a separate SMTP destination alongside existing Apprise destinations. Email is disabled until an operator enters the SMTP host, port, security mode, username if needed, From address, and To address, then enables it. A local relay may omit the username and password. Select `none` only for a trusted relay.

For authenticated SMTP, mount a password file read-only at `/run/secrets/hushcast_smtp_password` and set `HUSHCAST_SMTP_PASSWORD_FILE` to that path. Keep the host secret directory mode `700` and the file mode `600`. The password is never stored in SQLite or entered in the UI. Do not put the password in an Apprise URL.

The outbox retries failed sends with bounded backoff. Every message includes an incident reference. A crash after SMTP accepts a message but before the sent state is committed can result in a duplicate with the same reference. The UI masks existing Apprise URLs. A saved destination can be kept in place or removed, and new URLs can be added.

Gemini quota waits and provider 429 holds do not create failure email. Feed polling alerts after five consecutive failures. Whisper availability is tracked across requests and probed during an outage. Cleanup alerts after three failed eligible sweeps. Recovery notices can be disabled in the email event toggles.

An in-process sender cannot report a container that never starts, failed migrations, Docker or host failure, reverse proxy failure, or a complete network outage. Monitor `/healthz` from outside the Hushcast container in a separate deployment.
