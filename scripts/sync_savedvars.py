#!/usr/bin/env python3
"""Optional gaming-PC watcher that uploads HaWowAhCompanion.lua whenever WoW saves it.

Usage (local dev):
    python sync_savedvars.py \\
        --file "<WoW>/_retail_/WTF/Account/YOURACCT/SavedVariables/HaWowAhCompanion.lua" \\
        --url "http://127.0.0.1:8109/characters/import" --watch
"""

from __future__ import annotations

import argparse
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def upload_once(file_path: Path, url: str) -> None:
    payload = file_path.read_bytes()
    boundary = f"----HaWowAh{secrets.token_hex(12)}"
    body = (
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="lua_file"; filename="{file_path.name}"\r\n'
            "Content-Type: text/plain; charset=utf-8\r\n\r\n"
        ).encode()
        + payload
        + f"\r\n--{boundary}--\r\n".encode()
    )

    parsed = urllib.parse.urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Origin": origin,
    }
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
        print(f"[sync_savedvars] Uploaded {file_path.name} -> HTTP {resp.status} ({resp.geturl()})")


def main() -> int:
    parser = argparse.ArgumentParser(description="Upload HaWowAhCompanion.lua to ha-wow-ah")
    parser.add_argument("--file", type=Path, required=True, help="Path to HaWowAhCompanion.lua")
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8109/characters/import",
        help="ha-wow-ah /characters/import URL",
    )
    parser.add_argument("--watch", action="store_true", help="Keep watching for file changes")
    parser.add_argument("--interval", type=float, default=10.0, help="Watch poll interval (sec)")
    args = parser.parse_args()

    if not args.file.is_file():
        print(f"File not found: {args.file}", file=sys.stderr)
        return 1

    last_mtime = 0.0
    while True:
        st = args.file.stat()
        if st.st_mtime != last_mtime:
            try:
                upload_once(args.file, args.url)
                last_mtime = st.st_mtime
            except urllib.error.URLError as exc:
                print(f"[sync_savedvars] Upload failed: {exc}", file=sys.stderr)
        if not args.watch:
            return 0
        time.sleep(max(2.0, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
