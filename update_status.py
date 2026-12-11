#!/usr/bin/env python3
"""Helper to run rclone bisync and keep status.json atomically updated."""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

RE_DIR_UP = re.compile(r"\bPath1\b.*(?:\bto\b|->).*\bPath2\b", re.IGNORECASE)
RE_DIR_DOWN = re.compile(r"\bPath2\b.*(?:\bto\b|->).*\bPath1\b", re.IGNORECASE)


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def load_status(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("folders", {})
                data.setdefault("drive_free_bytes", None)
                data.setdefault("drive_total_bytes", None)
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "state": "idle",
        "pid": None,
        "started_at": None,
        "finished_at": None,
        "current_folder": None,
        "last_error": None,
        "drive_free_bytes": None,
        "drive_total_bytes": None,
        "folders": {},
    }


def save_status(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, path)


def trim_error(msg: str, limit: int = 160) -> str:
    clean = " ".join(msg.strip().split())
    if len(clean) > limit:
        return clean[: limit - 3] + "..."
    return clean


def parse_folders_conf(
    folders_path: Path, target_filter: str | None = None
) -> list[dict[str, str]]:
    if not folders_path.exists():
        raise FileNotFoundError(f"ERROR: configuration file not found: {folders_path}")

    raw_entries: list[tuple[str, str]] = []
    for lineno, raw_line in enumerate(
        folders_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if "<->" in line:
            parts = line.split("<->", 1)
        elif "->" in line:
            parts = line.split("->", 1)
        else:
            raise ValueError(
                f"ERROR in {folders_path}:{lineno}: invalid format '{line}'. "
                "Use: /local/path -> remote:remote/path"
            )

        local_raw = parts[0].strip()
        remote_raw = parts[1].strip()
        if not local_raw or not remote_raw or ":" not in remote_raw:
            raise ValueError(
                f"ERROR in {folders_path}:{lineno}: invalid source or destination '{line}'. "
                "Use: /local/path -> remote:remote/path"
            )

        local_path = os.path.expanduser(local_raw).rstrip("/") or "/"
        if not os.path.isabs(local_path):
            raise ValueError(
                f"ERROR in {folders_path}:{lineno}: local path must be absolute (or start with ~/): '{local_raw}'"
            )

        remote_path = remote_raw.rstrip("/")
        raw_entries.append((local_path, remote_path))

    # Human-readable key: basename if unique, otherwise full local path
    base_counts: dict[str, int] = {}
    for local_path, _ in raw_entries:
        base = os.path.basename(local_path) or local_path
        base_counts[base] = base_counts.get(base, 0) + 1

    items: list[dict[str, str]] = []
    for local_path, remote_path in raw_entries:
        base = os.path.basename(local_path) or local_path
        key = base if base_counts[base] == 1 else local_path

        if target_filter:
            if target_filter not in (key, base, local_path, remote_path):
                continue

        items.append(
            {
                "key": key,
                "local_path": local_path,
                "remote_path": remote_path,
            }
        )

    return items


def cmd_parse_config(args: list[str]) -> int:
    if len(args) < 1:
        print("Usage: parse-config <folders_file> [target_filter]", file=sys.stderr)
        return 2

    folders_path = Path(args[0])
    target_filter = args[1].rstrip("/") if len(args) >= 2 and args[1] else None

    try:
        items = parse_folders_conf(folders_path, target_filter)
    except (FileNotFoundError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(items, ensure_ascii=False))
    return 0


def cmd_start_run(args: list[str]) -> int:
    if len(args) < 3:
        print("Usage: start-run <status_file> <pid> <folders_json>", file=sys.stderr)
        return 2

    status_path = Path(args[0])
    pid = int(args[1])
    configured = json.loads(args[2])

    data = load_status(status_path)
    existing_folders = data.get("folders", {})
    new_folders: dict[str, Any] = {}

    for item in configured:
        key = item["key"]
        prev = existing_folders.get(key, {})
        new_folders[key] = {
            "local_path": item["local_path"],
            "remote_path": item["remote_path"],
            "state": "pending",
            "transfers": prev.get("transfers", 0),
            "total_transfers": prev.get("total_transfers", 0),
            "remaining": prev.get("remaining", 0),
            "checks": prev.get("checks", 0),
            "total_checks": prev.get("total_checks", 0),
            "bytes": prev.get("bytes", 0),
            "total_bytes": prev.get("total_bytes", 0),
            "speed": 0.0,
            "upload_speed": 0.0,
            "download_speed": 0.0,
            "direction": None,
            "eta": None,
            "errors": 0,
            "last_sync": prev.get("last_sync"),
            "last_error": prev.get("last_error"),
        }

    # Preserve other folders when executing a targeted partial run (--init <folder>)
    for key, prev in existing_folders.items():
        if key not in new_folders and item_filter_preserves(args):
            new_folders[key] = prev

    data["state"] = "running"
    data["pid"] = pid
    data["started_at"] = now_iso()
    data["finished_at"] = None
    data["current_folder"] = None
    data["last_error"] = None
    data["folders"] = new_folders

    save_status(status_path, data)
    return 0


def item_filter_preserves(args: list[str]) -> bool:
    return len(args) >= 4 and args[3] == "partial"


def cmd_folder_error(args: list[str]) -> int:
    if len(args) < 5:
        print(
            "Usage: folder-error <status_file> <key> <local_path> <remote_path> <message>",
            file=sys.stderr,
        )
        return 2

    status_path = Path(args[0])
    key, local_path, remote_path, message = args[1], args[2], args[3], args[4]

    data = load_status(status_path)
    prev = data["folders"].get(key, {})
    data["folders"][key] = {
        "local_path": local_path,
        "remote_path": remote_path,
        "state": "error",
        "transfers": prev.get("transfers", 0),
        "total_transfers": prev.get("total_transfers", 0),
        "remaining": prev.get("remaining", 0),
        "checks": prev.get("checks", 0),
        "total_checks": prev.get("total_checks", 0),
        "errors": 1,
        "last_sync": prev.get("last_sync"),
        "last_error": trim_error(message),
    }
    data["last_error"] = f"{key}: {trim_error(message)}"
    save_status(status_path, data)
    return 0


def cmd_run_folder(args: list[str]) -> int:
    if "--" not in args:
        print(
            "Usage: run-folder <status_file> <log_file> <key> <local_path> <remote_path> -- <cmd...>",
            file=sys.stderr,
        )
        return 2

    sep = args.index("--")
    meta = args[:sep]
    cmd = args[sep + 1 :]
    if len(meta) < 5 or not cmd:
        print("Insufficient arguments for run-folder.", file=sys.stderr)
        return 2

    status_path = Path(meta[0])
    log_path = Path(meta[1])
    key, local_path, remote_path = meta[2], meta[3], meta[4]

    data = load_status(status_path)
    prev = data["folders"].get(key, {})
    folder_entry: dict[str, Any] = {
        "local_path": local_path,
        "remote_path": remote_path,
        "state": "running",
        "transfers": 0,
        "total_transfers": 0,
        "remaining": 0,
        "checks": 0,
        "total_checks": 0,
        "bytes": 0,
        "total_bytes": 0,
        "errors": 0,
        "speed": 0.0,
        "upload_speed": 0.0,
        "download_speed": 0.0,
        "direction": None,
        "eta": None,
        "last_sync": prev.get("last_sync"),
        "last_error": None,
    }
    data["current_folder"] = key
    data["folders"][key] = folder_entry
    save_status(status_path, data)

    log_path.parent.mkdir(parents=True, exist_ok=True)
    is_tty = sys.stdout.isatty()
    captured_error: str | None = None
    current_dir: str | None = None
    prev_bytes = 0
    prev_ts = time.monotonic()

    with log_path.open("a", encoding="utf-8") as log_fp:
        log_fp.write(f"\n[{now_iso()}] === Sync {key}: {local_path} <-> {remote_path} ===\n")
        log_fp.flush()

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None

        for raw_line in proc.stdout:
            line = raw_line.rstrip("\n")
            if not line:
                continue

            parsed: dict[str, Any] | None = None
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        parsed = obj
                except json.JSONDecodeError:
                    parsed = None

            if parsed is not None:
                level = str(parsed.get("level", "")).lower()
                msg = str(parsed.get("msg", "")).strip()
                stats = parsed.get("stats")

                if isinstance(stats, dict):
                    transfers = int(stats.get("transfers", 0) or 0)
                    total_transfers = int(stats.get("totalTransfers", 0) or 0)
                    checks = int(stats.get("checks", 0) or 0)
                    total_checks = int(stats.get("totalChecks", 0) or 0)
                    errors = int(stats.get("errors", 0) or 0)
                    bytes_done = int(stats.get("bytes", 0) or 0)
                    total_bytes = int(stats.get("totalBytes", 0) or 0)
                    raw_eta = stats.get("eta")
                    eta = int(raw_eta) if isinstance(raw_eta, (int, float)) and raw_eta >= 0 else None
                    transferring = stats.get("transferring") or []
                    active_count = len(transferring) if isinstance(transferring, list) else 0
                    remaining = max(0, total_transfers - transfers, active_count)

                    now_ts = time.monotonic()
                    dt = now_ts - prev_ts
                    inst_speed = 0.0
                    if isinstance(transferring, list):
                        for tr in transferring:
                            if isinstance(tr, dict):
                                inst_speed += float(tr.get("speed", 0) or 0)
                    if inst_speed <= 0.0 and bytes_done > prev_bytes and dt > 0.1:
                        inst_speed = (bytes_done - prev_bytes) / dt
                    if inst_speed <= 0.0 and (active_count > 0 or bytes_done > prev_bytes):
                        inst_speed = float(stats.get("speed", 0) or 0)

                    prev_bytes = bytes_done
                    prev_ts = now_ts

                    live_speed = round(max(0.0, inst_speed), 1)
                    up_speed = live_speed if current_dir == "up" else 0.0
                    down_speed = live_speed if current_dir == "down" else 0.0

                    folder_entry["transfers"] = transfers
                    folder_entry["total_transfers"] = total_transfers
                    folder_entry["remaining"] = remaining
                    folder_entry["checks"] = checks
                    folder_entry["total_checks"] = total_checks
                    folder_entry["bytes"] = bytes_done
                    folder_entry["total_bytes"] = total_bytes
                    folder_entry["errors"] = errors
                    folder_entry["speed"] = live_speed
                    folder_entry["upload_speed"] = up_speed
                    folder_entry["download_speed"] = down_speed
                    folder_entry["direction"] = current_dir
                    folder_entry["eta"] = eta
                    data["folders"][key] = folder_entry
                    save_status(status_path, data)

                    summary = (
                        f"[{now_iso()}] STATS {key}: "
                        f"transferred={transfers}/{total_transfers} remaining={remaining} "
                        f"checked={checks}/{total_checks} speed={live_speed}B/s dir={current_dir or '-'} errors={errors}"
                    )
                    log_fp.write(summary + "\n")
                    log_fp.flush()
                    if is_tty:
                        print(summary, flush=True)
                else:
                    if msg:
                        if RE_DIR_UP.search(msg):
                            current_dir = "up"
                        elif RE_DIR_DOWN.search(msg):
                            current_dir = "down"
                        if level in ("error", "critical"):
                            captured_error = trim_error(msg)
                    formatted = f"[{now_iso()}] {level.upper() or 'INFO'}: {msg}"
                    log_fp.write(formatted + "\n")
                    log_fp.flush()
                    if is_tty:
                        print(formatted, flush=True)
            else:
                if RE_DIR_UP.search(line):
                    current_dir = "up"
                elif RE_DIR_DOWN.search(line):
                    current_dir = "down"
                log_fp.write(f"[{now_iso()}] {line}\n")
                log_fp.flush()
                if is_tty:
                    print(line, flush=True)

        rc = proc.wait()

    data = load_status(status_path)
    folder_entry["speed"] = 0.0
    folder_entry["upload_speed"] = 0.0
    folder_entry["download_speed"] = 0.0
    folder_entry["direction"] = None
    folder_entry["eta"] = None
    if rc == 0:
        folder_entry["state"] = "ok"
        folder_entry["remaining"] = 0
        folder_entry["last_sync"] = now_iso()
        folder_entry["last_error"] = None
    else:
        folder_entry["state"] = "error"
        folder_entry["errors"] = max(1, int(folder_entry.get("errors", 0)))
        folder_entry["last_error"] = captured_error or f"rclone exited with code {rc}"
        data["last_error"] = f"{key}: {folder_entry['last_error']}"

    data["folders"][key] = folder_entry
    save_status(status_path, data)
    return rc


def cmd_skip_folder(args: list[str]) -> int:
    if len(args) < 5:
        print(
            "Usage: skip-folder <status_file> <log_file> <key> <local_path> <remote_path> [reason]",
            file=sys.stderr,
        )
        return 2

    status_path = Path(args[0])
    log_path = Path(args[1])
    key, local_path, remote_path = args[2], args[3], args[4]
    reason = args[5] if len(args) >= 6 and args[5] else "clean"

    data = load_status(status_path)
    data["current_folder"] = key
    data["folders"][key] = {
        "local_path": local_path,
        "remote_path": remote_path,
        "state": "ok",
        "transfers": 0,
        "total_transfers": 0,
        "remaining": 0,
        "checks": 0,
        "total_checks": 0,
        "bytes": 0,
        "total_bytes": 0,
        "errors": 0,
        "speed": 0.0,
        "upload_speed": 0.0,
        "download_speed": 0.0,
        "direction": None,
        "eta": None,
        "last_sync": now_iso(),
        "last_error": None,
    }
    save_status(status_path, data)

    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = f"[{now_iso()}] SKIP {key}: no local or Drive changes ({reason})"
    with log_path.open("a", encoding="utf-8") as log_fp:
        log_fp.write(line + "\n")
    if sys.stdout.isatty():
        print(line, flush=True)
    return 0


def query_remote_quota(remote_name: str) -> tuple[int | None, int | None]:
    try:
        proc = subprocess.run(
            ["rclone", "about", f"{remote_name}:", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None

    if proc.returncode != 0 or not proc.stdout.strip():
        return None, None

    try:
        obj = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, None
    if not isinstance(obj, dict):
        return None, None

    raw_free = obj.get("free")
    raw_total = obj.get("total")
    free_b = (
        raw_free
        if not isinstance(raw_free, bool) and isinstance(raw_free, int) and raw_free >= 0
        else None
    )
    total_b = (
        raw_total
        if not isinstance(raw_total, bool) and isinstance(raw_total, int) and raw_total >= 0
        else None
    )
    return free_b, total_b


def cmd_finish_run(args: list[str]) -> int:
    if len(args) < 2:
        print("Usage: finish-run <status_file> <failed_flag> [global_error]", file=sys.stderr)
        return 2

    status_path = Path(args[0])
    failed = args[1] != "0"
    global_error = args[2] if len(args) >= 3 and args[2] else None

    data = load_status(status_path)
    data["pid"] = None
    data["current_folder"] = None
    data["finished_at"] = now_iso()

    remote_name: str | None = None
    for info in data.get("folders", {}).values():
        if isinstance(info, dict):
            rp = info.get("remote_path", "")
            if isinstance(rp, str) and ":" in rp:
                remote_name = rp.split(":", 1)[0]
                break

    if remote_name:
        free_b, total_b = query_remote_quota(remote_name)
        if free_b is not None:
            data["drive_free_bytes"] = free_b
        if total_b is not None:
            data["drive_total_bytes"] = total_b

    if failed:
        data["state"] = "error"
        if global_error:
            data["last_error"] = trim_error(global_error)
        elif not data.get("last_error"):
            for key, info in data.get("folders", {}).items():
                if info.get("state") == "error" and info.get("last_error"):
                    data["last_error"] = f"{key}: {info['last_error']}"
                    break
    else:
        any_folder_error = any(
            info.get("state") == "error" for info in data.get("folders", {}).values()
        )
        data["state"] = "error" if any_folder_error else "idle"
        if not any_folder_error:
            data["last_error"] = None

    save_status(status_path, data)
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(
            "Subcommand required: parse-config | start-run | run-folder | skip-folder | folder-error | finish-run",
            file=sys.stderr,
        )
        return 2

    sub = sys.argv[1]
    rest = sys.argv[2:]
    if sub == "parse-config":
        return cmd_parse_config(rest)
    if sub == "start-run":
        return cmd_start_run(rest)
    if sub == "run-folder":
        return cmd_run_folder(rest)
    if sub == "skip-folder":
        return cmd_skip_folder(rest)
    if sub == "folder-error":
        return cmd_folder_error(rest)
    if sub == "finish-run":
        return cmd_finish_run(rest)

    print(f"Unknown subcommand: {sub}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
