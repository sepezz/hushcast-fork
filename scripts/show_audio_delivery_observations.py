#!/usr/bin/env python3
"""Inspect token-free processed-audio observations safely from Linux or an offline DB."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="Offline DB copy. Omit to read live DB inside Docker.")
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--episode-id", type=int)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    if args.after_id < 0 or args.limit < 1 or args.limit > 1000:
        parser.error("after-id must be nonnegative and limit must be 1..1000")

    if args.db is None:
        command = [
            "docker", "exec", "-i", "hushcast", "python", "-",
            "--db", "/config/hushcast.db",
            "--after-id", str(args.after_id), "--limit", str(args.limit),
        ]
        if args.episode_id is not None:
            command.extend(["--episode-id", str(args.episode_id)])
        subprocess.run(command, input=Path(__file__).read_bytes(), check=True)
        return

    if sys.platform == "darwin":
        config_dirs = [Path(__file__).resolve().parents[1] / "config", Path.home() / "hushcast" / "config"]
        if config_dir := os.environ.get("HUSHCAST_CONFIG_DIR"):
            config_dirs.append(Path(config_dir).expanduser())
        if any(args.db.resolve().is_relative_to(path.resolve()) for path in config_dirs):
            parser.error("Refusing host-side SQLite access to live Hushcast config. Omit --db to read inside Docker.")

    # Read-only, fixed-column selection. No path, token, or request headers exist
    # in the table and no URL is constructed by this script.
    db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    sql = """SELECT id, episode_id, request_id, method, range_start, range_end,
                    range_spans_json, file_size, response_status, bytes_sent,
                    response_completed, disconnect_observed, started_at, completed_at
             FROM audio_delivery_observations WHERE id > ?"""
    params: list[int] = [args.after_id]
    if args.episode_id is not None:
        sql += " AND episode_id = ?"
        params.append(args.episode_id)
    sql += " ORDER BY id LIMIT ?"
    params.append(args.limit)
    for row in db.execute(sql, params):
        (id_, episode_id, request_id, method, start, end, spans, size, status,
         sent, completed, disconnected, started_at, completed_at) = row
        print(json.dumps({
            "id": id_, "episode_id": episode_id, "request_id": request_id,
            "method": method, "range_start": start, "range_end": end,
            "range_spans": json.loads(spans) if spans else None,
            "file_size": size, "response_status": status, "bytes_sent": sent,
            "response_completed": bool(completed),
            "disconnect_observed": None if disconnected is None else bool(disconnected),
            "started_at": started_at, "completed_at": completed_at,
        }, separators=(",", ":")))


if __name__ == "__main__":
    main()
