#!/usr/bin/env python3
"""Gaming-PC watcher that uploads HaWowAhCompanion.lua whenever WoW saves it.

Pure Python 3.9+ standard library (zero third-party dependencies).

Usage (Home Assistant add-on — auto-discovers ALL WoW accounts in one or more _retail_ dirs):
    python sync_savedvars.py \\
        --wow-retail-dir "<WoW>/_retail_" \\
        --url "http://<home-assistant-ip>:8180/api/v1/companion/import" \\
        --token-file "~/.config/ha-wow-ah/sync-token" \\
        --watch

Usage (explicit file path(s), repeatable for multiple people/accounts/shares):
    python sync_savedvars.py \\
        --file "<WoW>/_retail_/WTF/Account/YOURACCT/SavedVariables/HaWowAhCompanion.lua" \\
        --url "http://<home-assistant-ip>:8180/api/v1/companion/import" \\
        --token-file "~/.config/ha-wow-ah/sync-token" \\
        --watch

Usage (connectivity check before WoW has generated HaWowAhCompanion.lua):
    python sync_savedvars.py \\
        --url "http://<home-assistant-ip>:8180/api/v1/companion/import" \\
        --check-health

Usage (local dev without HA Ingress proxy on :8109):
    python sync_savedvars.py \\
        --file "<WoW>/_retail_/WTF/Account/YOURACCT/SavedVariables/HaWowAhCompanion.lua" \\
        --url "http://127.0.0.1:8109/characters/import" --watch
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def _make_logger(log_file: Path | None):
    def _log(message: str, *, error: bool = False) -> None:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")  # noqa: UP017
        line = f"[{ts}] [sync_savedvars] {message}"
        if log_file is not None:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        stream = sys.stderr if error else sys.stdout
        if stream is not None:
            print(line, file=stream, flush=True)

    return _log


def resolve_token(*, token: str = "", token_file: Path | None = None) -> str:
    """Resolve upload token with precedence: explicit --token > --token-file > env var."""
    if token.strip():
        return token.strip()
    if token_file is not None:
        expanded = token_file.expanduser()
        if not expanded.is_file():
            raise FileNotFoundError(f"Token file not found: {expanded}")
        content = expanded.read_text(encoding="utf-8").strip()
        if not content:
            raise ValueError(f"Token file is empty: {expanded}")
        return content
    return os.environ.get("HA_WOW_AH_SYNC_TOKEN", "").strip()


def check_server_health(url: str, *, timeout: float = 10.0) -> tuple[int, str]:
    """Verify the target ha-wow-ah server is reachable via its unauthenticated /health probe."""
    parsed = urllib.parse.urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid URL: {url}")
    health_url = f"{parsed.scheme}://{parsed.netloc}/health"
    req = urllib.request.Request(health_url, method="GET")  # noqa: S310
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        body = resp.read().decode("utf-8", errors="replace").strip()
        return resp.status, body


def upload_once(file_path: Path, url: str, token: str = "") -> str:
    """Upload a single HaWowAhCompanion.lua file and return a human-readable summary."""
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

    headers: dict[str, str] = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    clean_token = token.strip()
    if clean_token:
        headers["Authorization"] = f"Bearer {clean_token}"
    else:
        parsed = urllib.parse.urlparse(url)
        headers["Origin"] = f"{parsed.scheme}://{parsed.netloc}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
        content_type = resp.headers.get("Content-Type", "")
        if "application/json" in content_type:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return (
                f"Uploaded {file_path} -> HTTP {resp.status}: "
                f"{data.get('characters_imported', 0)} char(s), "
                f"{data.get('professions_imported', 0)} prof(s), "
                f"{data.get('recipes_imported', 0)} recipe(s), "
                f"{data.get('spec_nodes_imported', 0)} KP node(s), "
                f"{data.get('schematics_upgraded', 0)} schematic(s)"
            )
        return f"Uploaded {file_path} -> HTTP {resp.status} ({resp.geturl()})"


def _stable_file_signature(file_path: Path, settle_seconds: float = 0.5) -> tuple[int, int] | None:
    """Return (mtime_ns, size) once file size/mtime stabilizes, or None if missing."""
    try:
        st1 = file_path.stat()
    except FileNotFoundError:
        return None
    if settle_seconds > 0:
        time.sleep(settle_seconds)
        try:
            st2 = file_path.stat()
        except FileNotFoundError:
            return None
        if (st1.st_mtime_ns, st1.st_size) != (st2.st_mtime_ns, st2.st_size):
            return None
        st1 = st2
    return (st1.st_mtime_ns, st1.st_size)


def discover_savedvars_files(
    *,
    explicit_files: list[Path] | None = None,
    wow_retail_dirs: list[Path] | None = None,
) -> list[Path]:
    """Return deduplicated SavedVariables paths from explicit --file flags and --wow-retail-dir
    scans (auto-discovering every WTF/Account/<ACCOUNT>/SavedVariables/HaWowAhCompanion.lua).
    """
    seen: set[Path] = set()
    result: list[Path] = []

    def _add(p: Path) -> None:
        resolved = p.expanduser()
        if resolved not in seen:
            seen.add(resolved)
            result.append(resolved)

    for fp in explicit_files or []:
        _add(fp)

    for root in wow_retail_dirs or []:
        base = root.expanduser()
        # Accept either <WoW>/_retail_ or <WoW>/_retail_/WTF/Account directly
        account_root = base / "WTF" / "Account" if (base / "WTF" / "Account").is_dir() else base
        if not account_root.is_dir():
            continue
        for child in sorted(account_root.iterdir()):
            if not child.is_dir() or child.name.lower() == "savedvariables":
                continue
            _add(child / "SavedVariables" / "HaWowAhCompanion.lua")

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upload HaWowAhCompanion.lua to ha-wow-ah")
    parser.add_argument(
        "--file",
        dest="files",
        action="append",
        type=Path,
        help="Explicit path to HaWowAhCompanion.lua (repeatable for multiple people/accounts)",
    )
    parser.add_argument(
        "--wow-retail-dir",
        dest="wow_retail_dirs",
        action="append",
        type=Path,
        help=(
            "Path to a WoW _retail_ (or WTF/Account) directory; auto-discovers ALL "
            "WTF/Account/*/SavedVariables/HaWowAhCompanion.lua files (repeatable)"
        ),
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8180/api/v1/companion/import",
        help="Upload URL (e.g. http://<HA-IP>:8180/api/v1/companion/import)",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Dedicated write-only COMPANION_UPLOAD_TOKEN (prefer --token-file or env var)",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="Path to a restricted (0600) file containing COMPANION_UPLOAD_TOKEN",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Keep watching for file creation/changes (waits cleanly if file does not exist yet)",
    )
    parser.add_argument("--interval", type=float, default=10.0, help="Watch poll interval (sec)")
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="Optional log file path (recommended for background services / Windows pythonw)",
    )
    parser.add_argument(
        "--check-health",
        action="store_true",
        help="Check server /health reachability and exit (0 = reachable)",
    )
    args = parser.parse_args(argv)
    log = _make_logger(args.log_file.expanduser() if args.log_file else None)

    if args.check_health:
        try:
            code, body = check_server_health(args.url)
        except Exception as exc:
            log(f"Health check failed for {args.url}: {exc}", error=True)
            return 1
        log(f"Server reachable -> HTTP {code}: {body}")
        return 0

    if not args.files and not args.wow_retail_dirs:
        parser.error("at least one of --file or --wow-retail-dir is required")

    explicit_files = [p.expanduser() for p in (args.files or [])]
    wow_retail_dirs = [p.expanduser() for p in (args.wow_retail_dirs or [])]
    try:
        token = resolve_token(token=args.token, token_file=args.token_file)
    except Exception as exc:
        log(f"Failed to load upload token: {exc}", error=True)
        return 1

    if not args.watch:
        file_paths = discover_savedvars_files(
            explicit_files=explicit_files,
            wow_retail_dirs=wow_retail_dirs,
        )
        existing = [p for p in file_paths if p.is_file()]
        if not existing:
            log("No HaWowAhCompanion.lua files found to upload.", error=True)
            return 1
        exit_code = 0
        for file_path in existing:
            try:
                summary = upload_once(file_path, args.url, token=token)
                log(summary)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace").strip()
                log(f"Upload failed (HTTP {exc.code}): {detail or exc.reason}", error=True)
                exit_code = 1
            except urllib.error.URLError as exc:
                log(f"Upload failed: {exc}", error=True)
                exit_code = 1
        return exit_code

    last_sig: dict[Path, tuple[int, int]] = {}
    waiting_logged: set[Path] = set()
    no_dirs_logged = False
    poll_interval = max(2.0, args.interval)
    log(
        f"Watching {len(wow_retail_dirs)} WoW dir(s) + {len(explicit_files)} explicit file(s) "
        f"every {poll_interval:.0f}s -> {args.url}"
    )

    try:
        while True:
            file_paths = discover_savedvars_files(
                explicit_files=explicit_files,
                wow_retail_dirs=wow_retail_dirs,
            )
            if not file_paths and not no_dirs_logged:
                log("Waiting for WoW WTF/Account directories to appear...")
                no_dirs_logged = True
            elif file_paths:
                no_dirs_logged = False

            for file_path in file_paths:
                if not file_path.is_file():
                    if file_path not in waiting_logged:
                        log(
                            f"Waiting for WoW to create {file_path} "
                            "(open professions in-game and /reload or log out)"
                        )
                        waiting_logged.add(file_path)
                    continue

                waiting_logged.discard(file_path)
                sig = _stable_file_signature(file_path)
                if sig is None or last_sig.get(file_path) == sig:
                    continue

                try:
                    summary = upload_once(file_path, args.url, token=token)
                    log(summary)
                    last_sig[file_path] = sig
                except urllib.error.HTTPError as exc:
                    detail = exc.read().decode("utf-8", errors="replace").strip()
                    log(f"Upload failed (HTTP {exc.code}): {detail or exc.reason}", error=True)
                except urllib.error.URLError as exc:
                    log(f"Upload failed: {exc}", error=True)
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        log("Stopped watcher.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
