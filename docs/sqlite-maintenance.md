# Live SQLite maintenance

Hushcast uses SQLite in WAL mode. When Hushcast is running in Docker, access the live database only from the container's Linux environment. Do not open its bind-mounted database with macOS SQLite, even for a read or backup. Do not copy, remove, replace, or checkpoint live WAL or SHM files.

For a consistent live backup, run SQLite's backup API inside Linux, verify the completed copy, and then copy that standalone backup out of the container. Alternatively, stop Hushcast completely before operating on the database files from the host. Preserve the database, WAL, and SHM together when taking a raw stopped-state backup.

The audio observation helper in `scripts/show_audio_delivery_observations.py` defaults to `docker exec` for live reads. Use `--db` with an offline database copy. On macOS, the script guards the checkout’s `config` directory, `~/hushcast/config`, and the directory in `HUSHCAST_CONFIG_DIR` when set.
