#!/usr/bin/env python3
"""Fast change detection for local (watch_state.json) and remote (Google Drive API changes)."""

from __future__ import annotations

import configparser
import datetime
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from update_status import parse_folders_conf  # noqa: E402

PARENT_CACHE_MAX = 10000
MAX_CHANGE_PAGES = 10
MAX_PARENT_LOOKUPS = 100
DRIVE_API_HOST = "www.googleapis.com"
DRIVE_API_PREFIX = "/drive/v3"
HTTP_TIMEOUT_SEC = 20
RCLONE_TIMEOUT_SEC = 25

_HTTPS_CONN: http.client.HTTPSConnection | None = None


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def compute_file_md5(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.md5()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json_dict(path: Path) -> dict[str, Any]:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, path)


def split_remote_path(remote_path: str) -> tuple[str, str]:
    remote_name, rel = remote_path.split(":", 1)
    return remote_name, rel.strip("/")


def parse_iso_timestamp(ts_str: str) -> datetime.datetime | None:
    if not ts_str or not isinstance(ts_str, str):
        return None
    normalized = ts_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    normalized = re.sub(r"\.(\d{6})\d+", r".\1", normalized)
    try:
        dt = datetime.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def bisync_session_prefix(local_path: str, remote_path: str) -> str:
    raw = f"{local_path}..{remote_path}"
    return re.sub(r"[:/\\]", "_", raw).lstrip("_")


def has_bisync_baseline(local_path: str, remote_path: str) -> bool:
    prefix = bisync_session_prefix(local_path, remote_path)
    home = Path(os.path.expanduser("~"))
    candidates = [
        home / "snap/rclone/current/.cache/rclone/bisync",
        home / ".cache/rclone/bisync",
    ]
    for cache_dir in candidates:
        p1 = cache_dir / f"{prefix}.path1.lst"
        p2 = cache_dir / f"{prefix}.path2.lst"
        if p1.is_file() and p2.is_file():
            return True
    return False


def is_pid_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def get_rclone_config_path() -> Path | None:
    try:
        proc = subprocess.run(
            ["rclone", "config", "file"],
            capture_output=True,
            text=True,
            timeout=RCLONE_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    cfg_path = Path(lines[-1])
    return cfg_path if cfg_path.is_file() else None


def read_rclone_remote_section(cfg_path: Path, remote_name: str) -> dict[str, str] | None:
    parser = configparser.RawConfigParser()
    try:
        parser.read(cfg_path, encoding="utf-8")
    except (OSError, configparser.Error):
        return None
    if not parser.has_section(remote_name):
        return None
    return {k: v for k, v in parser.items(remote_name)}


def refresh_rclone_token(remote_name: str) -> bool:
    try:
        proc = subprocess.run(
            ["rclone", "about", f"{remote_name}:", "--json"],
            capture_output=True,
            text=True,
            timeout=RCLONE_TIMEOUT_SEC,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def get_drive_access_token(remote_name: str, force_refresh: bool = False) -> tuple[str | None, str | None]:
    """Return (access_token, error_reason). Never prints or logs secrets."""
    cfg_path = get_rclone_config_path()
    if cfg_path is None:
        return None, "rclone_config_missing"

    section = read_rclone_remote_section(cfg_path, remote_name)
    if section is None:
        return None, "remote_not_configured"
    if section.get("type", "").strip().lower() != "drive":
        return None, "unsupported_remote"

    def _extract_token(sec: dict[str, str]) -> tuple[str | None, datetime.datetime | None]:
        raw_tok = sec.get("token", "")
        if not raw_tok:
            return None, None
        try:
            tok_obj = json.loads(raw_tok)
        except json.JSONDecodeError:
            return None, None
        access = tok_obj.get("access_token")
        expiry = parse_iso_timestamp(tok_obj.get("expiry", ""))
        return (str(access) if access else None), expiry

    access_token, expiry_dt = _extract_token(section)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    needs_refresh = (
        force_refresh
        or not access_token
        or expiry_dt is None
        or (expiry_dt - now_utc).total_seconds() <= 120
    )

    if needs_refresh:
        if not refresh_rclone_token(remote_name):
            return None, "token_refresh_failed"
        section = read_rclone_remote_section(cfg_path, remote_name)
        if section is None:
            return None, "remote_not_configured"
        access_token, _ = _extract_token(section)
        if not access_token:
            return None, "token_missing"

    return access_token, None


def _reset_https_conn() -> None:
    global _HTTPS_CONN
    if _HTTPS_CONN is not None:
        try:
            _HTTPS_CONN.close()
        except Exception:
            pass
        _HTTPS_CONN = None


def _get_https_conn() -> http.client.HTTPSConnection:
    global _HTTPS_CONN
    if _HTTPS_CONN is None:
        _HTTPS_CONN = http.client.HTTPSConnection(
            DRIVE_API_HOST, timeout=HTTP_TIMEOUT_SEC
        )
    return _HTTPS_CONN


def drive_api_get(
    remote_name: str, path_and_query: str, token_cache: dict[str, str]
) -> tuple[dict[str, Any] | None, str | None]:
    token = token_cache.get(remote_name)
    if not token:
        token, err = get_drive_access_token(remote_name)
        if not token:
            return None, err or "token_missing"
        token_cache[remote_name] = token

    req_path = f"{DRIVE_API_PREFIX}{path_and_query}"
    auth_retried = False
    for _ in range(3):
        conn = _get_https_conn()
        try:
            conn.request(
                "GET",
                req_path,
                headers={"Authorization": f"Bearer {token}"},
            )
            resp = conn.getresponse()
            raw_body = resp.read()
            status = resp.status
        except (http.client.HTTPException, OSError, TimeoutError):
            _reset_https_conn()
            if not auth_retried:
                auth_retried = True
                continue
            return None, "drive_api_error"

        if status == 401 and not auth_retried:
            auth_retried = True
            refreshed, err = get_drive_access_token(remote_name, force_refresh=True)
            if refreshed:
                token = refreshed
                token_cache[remote_name] = token
                continue
            return None, err or "drive_api_401"
        if status == 404:
            return None, "drive_api_404"
        if status < 200 or status >= 300:
            return None, f"drive_api_http_{status}"

        try:
            data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, "drive_api_invalid_response"
        if not isinstance(data, dict):
            return None, "drive_api_invalid_response"
        return data, None

    return None, "drive_api_error"


def resolve_remote_folder_id(
    remote_path: str, token_cache: dict[str, str]
) -> str | None:
    remote_name, rel_remote = split_remote_path(remote_path)

    # Fast path via rclone lsjson --stat (supports mocks or rclone builds returning ID)
    try:
        proc = subprocess.run(
            ["rclone", "lsjson", "--stat", remote_path],
            capture_output=True,
            text=True,
            timeout=RCLONE_TIMEOUT_SEC,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            obj = json.loads(proc.stdout)
            if isinstance(obj, dict) and obj.get("ID"):
                return str(obj["ID"])
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        pass

    if not rel_remote:
        data, err = drive_api_get(remote_name, "/files/root?fields=id", token_cache)
        if err is None and data and data.get("id"):
            return str(data["id"])
        return None

    parent_rel, _, leaf_name = rel_remote.rpartition("/")
    parent_remote = f"{remote_name}:{parent_rel}" if parent_rel else f"{remote_name}:"
    try:
        proc = subprocess.run(
            ["rclone", "lsjson", parent_remote, "--dirs-only"],
            capture_output=True,
            text=True,
            timeout=RCLONE_TIMEOUT_SEC,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        entries = json.loads(proc.stdout)
        if not isinstance(entries, list):
            return None
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("IsDir") and entry.get("Name") == leaf_name and entry.get("ID"):
                return str(entry["ID"])
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None
    return None


def resolve_remote_folder_ids_batch(
    remote_paths: list[str], token_cache: dict[str, str]
) -> dict[str, str | None]:
    """Resolve Drive folder IDs in batch grouped by parent directory."""
    resolved: dict[str, str | None] = {}
    by_parent: dict[str, list[tuple[str, str]]] = {}
    root_paths: list[str] = []

    for rpath in remote_paths:
        rname, rel_remote = split_remote_path(rpath)
        if not rel_remote:
            root_paths.append(rpath)
            continue
        parent_rel, _, leaf_name = rel_remote.rpartition("/")
        parent_remote = f"{rname}:{parent_rel}" if parent_rel else f"{rname}:"
        by_parent.setdefault(parent_remote, []).append((rpath, leaf_name))

    for parent_remote, children in by_parent.items():
        name_to_id: dict[str, str] = {}
        try:
            proc = subprocess.run(
                ["rclone", "lsjson", parent_remote, "--dirs-only"],
                capture_output=True,
                text=True,
                timeout=RCLONE_TIMEOUT_SEC,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                entries = json.loads(proc.stdout)
                if isinstance(entries, list):
                    for entry in entries:
                        if (
                            isinstance(entry, dict)
                            and entry.get("IsDir")
                            and entry.get("Name")
                            and entry.get("ID")
                        ):
                            name_to_id[str(entry["Name"])] = str(entry["ID"])
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

        for rpath, leaf_name in children:
            fid = name_to_id.get(leaf_name)
            if fid:
                resolved[rpath] = fid
            else:
                resolved[rpath] = resolve_remote_folder_id(rpath, token_cache)

    for rpath in root_paths:
        resolved[rpath] = resolve_remote_folder_id(rpath, token_cache)

    return resolved


def prune_parent_cache(
    parent_cache: dict[str, str], root_ids: dict[str, str]
) -> None:
    if len(parent_cache) > PARENT_CACHE_MAX:
        protected = set(root_ids.values())
        excess = len(parent_cache) - PARENT_CACHE_MAX
        for key in list(parent_cache.keys()):
            if excess <= 0:
                break
            if key in protected:
                continue
            parent_cache.pop(key, None)
            excess -= 1
    for rpath, fid in root_ids.items():
        if fid:
            parent_cache[fid] = rpath


def is_transient_remote_error(err: str | None) -> bool:
    if not err:
        return False
    if err in ("rclone_config_missing", "token_refresh_failed", "drive_api_error"):
        return True
    if err.startswith("drive_api_http_5") or err == "drive_api_http_429":
        return True
    return False


def mark_remote_folders_dirty(
    change_state: dict[str, Any],
    remote_folders: list[dict[str, str]],
    reason: str,
    exclude_key: str | None = None,
) -> None:
    folders_state = change_state.setdefault("folders", {})
    for item in remote_folders:
        key = item["key"]
        if exclude_key and key == exclude_key:
            continue
        entry = folders_state.setdefault(
            key,
            {
                "local_path": item["local_path"],
                "remote_path": item["remote_path"],
            },
        )
        entry["remote_dirty"] = True
        entry["remote_dirty_reason"] = reason


def mark_remote_path_dirty(
    change_state: dict[str, Any],
    remote_folders: list[dict[str, str]],
    target_remote_path: str,
    reason: str = "remote_change",
) -> None:
    folders_state = change_state.setdefault("folders", {})
    for item in remote_folders:
        if item["remote_path"] == target_remote_path:
            entry = folders_state.setdefault(
                item["key"],
                {
                    "local_path": item["local_path"],
                    "remote_path": item["remote_path"],
                },
            )
            entry["remote_dirty"] = True
            entry["remote_dirty_reason"] = reason


def poll_drive_changes(
    change_state: dict[str, Any],
    configured: list[dict[str, str]],
    *,
    refresh_roots: bool = False,
    from_mark_synced: bool = False,
    mark_synced_key: str | None = None,
) -> dict[str, str]:
    """Update root_ids, parent_cache, and page_tokens; return {remote_path: error_reason}."""
    root_ids: dict[str, str] = change_state.setdefault("root_ids", {})
    parent_cache: dict[str, str] = change_state.setdefault("parent_cache", {})
    page_tokens: dict[str, str] = change_state.setdefault("page_tokens", {})

    remote_errors: dict[str, str] = {}
    token_cache: dict[str, str] = {}

    by_remote: dict[str, list[dict[str, str]]] = {}
    for item in configured:
        rname, _ = split_remote_path(item["remote_path"])
        by_remote.setdefault(rname, []).append(item)

    for rname, rfolders in by_remote.items():
        # Verify remote type and OAuth token
        _, tok_err = get_drive_access_token(rname)
        if tok_err is not None:
            for item in rfolders:
                remote_errors[item["remote_path"]] = tok_err
            if not is_transient_remote_error(tok_err):
                mark_remote_folders_dirty(
                    change_state,
                    rfolders,
                    tok_err,
                    exclude_key=mark_synced_key if from_mark_synced else None,
                )
            continue

        # Resolve missing root_ids (or all on --refresh-roots) in batch by parent folder
        to_resolve = [
            item["remote_path"]
            for item in rfolders
            if refresh_roots
            or item["remote_path"] not in root_ids
            or not root_ids[item["remote_path"]]
        ]
        if to_resolve:
            batch_ids = resolve_remote_folder_ids_batch(to_resolve, token_cache)
            for rpath in to_resolve:
                fid = batch_ids.get(rpath)
                if fid:
                    root_ids[rpath] = fid
                else:
                    root_ids.pop(rpath, None)
                    remote_errors[rpath] = "remote_missing"

        prune_parent_cache(parent_cache, root_ids)

        tok = page_tokens.get(rname)
        if not tok:
            data, err = drive_api_get(
                rname,
                "/changes/startPageToken?supportsAllDrives=true",
                token_cache,
            )
            if err is not None or not data or not data.get("startPageToken"):
                err_reason = err or "drive_api_error"
                for item in rfolders:
                    remote_errors.setdefault(item["remote_path"], err_reason)
                if not is_transient_remote_error(err_reason):
                    mark_remote_folders_dirty(
                        change_state,
                        rfolders,
                        err_reason,
                        exclude_key=mark_synced_key if from_mark_synced else None,
                    )
                continue
            page_tokens[rname] = str(data["startPageToken"])
            if not from_mark_synced:
                mark_remote_folders_dirty(change_state, rfolders, "remote_change")
            continue

        # Helper to walk parent IDs up to root_ids or Drive root
        file_parent_memo: dict[str, list[str]] = {}
        parent_lookups = 0
        burst_hit = False

        def resolve_owner(start_fid: str | None, start_parents: list[str]) -> str | None:
            nonlocal parent_lookups, burst_hit
            if start_fid and start_fid in parent_cache:
                cached = parent_cache[start_fid]
                if cached:
                    return cached

            if not start_parents:
                if start_fid and start_fid in parent_cache:
                    return parent_cache[start_fid]
                return None

            for first_pid in start_parents:
                visited: list[str] = []
                cur_id: str | None = first_pid
                found_owner: str | None = None
                ambiguous = False

                for _depth in range(30):
                    if not cur_id:
                        found_owner = ""
                        break
                    if cur_id in parent_cache:
                        found_owner = parent_cache[cur_id]
                        break
                    visited.append(cur_id)
                    if cur_id in file_parent_memo:
                        p_list = file_parent_memo[cur_id]
                    else:
                        if parent_lookups >= MAX_PARENT_LOOKUPS:
                            burst_hit = True
                            ambiguous = True
                            break
                        parent_lookups += 1
                        q_fid = urllib.parse.quote(cur_id, safe="")
                        meta, meta_err = drive_api_get(
                            rname,
                            f"/files/{q_fid}?fields=id,parents&supportsAllDrives=true",
                            token_cache,
                        )
                        if meta_err is not None or meta is None:
                            ambiguous = True
                            break
                        p_list = [
                            str(p)
                            for p in (meta.get("parents") or [])
                            if isinstance(p, str)
                        ]
                        file_parent_memo[cur_id] = p_list

                    if not p_list:
                        found_owner = ""
                        break
                    cur_id = p_list[0]
                else:
                    ambiguous = True

                if not ambiguous and found_owner is not None:
                    for v_id in visited:
                        parent_cache[v_id] = found_owner
                    if found_owner:
                        return found_owner
                elif ambiguous:
                    return None

            return ""

        cur_token = tok
        new_start_token: str | None = None
        poll_failed: str | None = None
        pages_fetched = 0

        while cur_token:
            if pages_fetched >= MAX_CHANGE_PAGES:
                burst_hit = True
                break
            pages_fetched += 1
            q_tok = urllib.parse.quote(cur_token, safe="")
            fields = urllib.parse.quote(
                "newStartPageToken,nextPageToken,changes(fileId,removed,file(id,name,parents,trashed,mimeType))",
                safe="(),",
            )
            url_q = (
                f"/changes?pageToken={q_tok}&pageSize=1000&includeRemoved=true"
                f"&supportsAllDrives=true&includeItemsFromAllDrives=true&fields={fields}"
            )
            data, err = drive_api_get(rname, url_q, token_cache)
            if err is not None or data is None:
                poll_failed = err or "drive_api_error"
                break

            changes = data.get("changes") or []
            if isinstance(changes, list):
                for ch in changes:
                    if burst_hit:
                        break
                    if not isinstance(ch, dict):
                        continue
                    file_obj = ch.get("file") or {}
                    if not isinstance(file_obj, dict):
                        file_obj = {}
                    fid = ch.get("fileId") or file_obj.get("id")
                    fid_str = str(fid) if fid else None
                    removed = bool(ch.get("removed"))
                    trashed = bool(file_obj.get("trashed"))
                    parents = [
                        str(p)
                        for p in (file_obj.get("parents") or [])
                        if isinstance(p, str)
                    ]

                    if fid_str and fid_str in parent_cache:
                        cached_owner = parent_cache[fid_str]
                        if cached_owner:
                            mark_remote_path_dirty(
                                change_state, rfolders, cached_owner, "remote_change"
                            )
                            if removed or trashed:
                                for rp, rid in list(root_ids.items()):
                                    if rid == fid_str:
                                        root_ids.pop(rp, None)
                                        parent_cache.pop(fid_str, None)
                                        remote_errors[rp] = "remote_missing"
                        if parents and fid_str not in root_ids.values():
                            new_owner = resolve_owner(None, parents)
                            if burst_hit:
                                break
                            if new_owner is None:
                                mark_remote_folders_dirty(
                                    change_state,
                                    rfolders,
                                    "unknown_removed_remote_item",
                                )
                            else:
                                parent_cache[fid_str] = new_owner
                                if new_owner:
                                    mark_remote_path_dirty(
                                        change_state, rfolders, new_owner, "remote_change"
                                    )
                    elif parents:
                        owner = resolve_owner(None, parents)
                        if burst_hit:
                            break
                        if owner is None:
                            mark_remote_folders_dirty(
                                change_state,
                                rfolders,
                                "unknown_removed_remote_item",
                            )
                        else:
                            if (
                                fid_str
                                and file_obj.get("mimeType")
                                == "application/vnd.google-apps.folder"
                            ):
                                parent_cache[fid_str] = owner
                            if owner:
                                mark_remote_path_dirty(
                                    change_state, rfolders, owner, "remote_change"
                                )
                    else:
                        if removed or not parents:
                            mark_remote_folders_dirty(
                                change_state,
                                rfolders,
                                "unknown_removed_remote_item",
                            )

            if burst_hit:
                break

            next_tok = data.get("nextPageToken")
            new_tok = data.get("newStartPageToken")
            if next_tok:
                cur_token = str(next_tok)
            else:
                if new_tok:
                    new_start_token = str(new_tok)
                break

        if burst_hit:
            head_data, head_err = drive_api_get(
                rname,
                "/changes/startPageToken?supportsAllDrives=true",
                token_cache,
            )
            if head_err is None and head_data and head_data.get("startPageToken"):
                page_tokens[rname] = str(head_data["startPageToken"])
            mark_remote_folders_dirty(
                change_state,
                rfolders,
                "remote_change",
                exclude_key=mark_synced_key if from_mark_synced else None,
            )
        elif poll_failed is not None:
            for item in rfolders:
                remote_errors.setdefault(item["remote_path"], poll_failed)
            if not is_transient_remote_error(poll_failed):
                mark_remote_folders_dirty(
                    change_state,
                    rfolders,
                    poll_failed,
                    exclude_key=mark_synced_key if from_mark_synced else None,
                )
        elif new_start_token:
            page_tokens[rname] = new_start_token

        prune_parent_cache(parent_cache, root_ids)

    return remote_errors


def evaluate_folder_sync(
    item: dict[str, str],
    *,
    force_full: bool,
    current_filters_md5: str,
    status_data: dict[str, Any],
    watch_state: dict[str, Any],
    change_state: dict[str, Any],
    remote_errors: dict[str, str],
) -> tuple[bool, str]:
    key = item["key"]
    local_path = item["local_path"]
    remote_path = item["remote_path"]

    if force_full:
        return True, "forced"

    if not os.path.isdir(local_path):
        return True, "local_dir_missing"

    prev_status = status_data.get("folders", {}).get(key, {})
    if not isinstance(prev_status, dict) or prev_status.get("state") != "ok":
        return True, "previous_state_not_ok"

    if not has_bisync_baseline(local_path, remote_path):
        return True, "missing_bisync_baseline"

    entry = change_state.get("folders", {}).get(key)
    if not isinstance(entry, dict):
        return True, "no_prior_clean_sync_or_filters_changed"

    last_sync_start = entry.get("last_sync_start")
    if (
        isinstance(last_sync_start, bool)
        or not isinstance(last_sync_start, (int, float))
    ):
        return True, "no_prior_clean_sync_or_filters_changed"

    if (
        entry.get("filters_md5") != current_filters_md5
        or entry.get("local_path") != local_path
        or entry.get("remote_path") != remote_path
    ):
        return True, "no_prior_clean_sync_or_filters_changed"

    r_err = remote_errors.get(remote_path)
    if r_err in ("unsupported_remote", "remote_missing"):
        return True, r_err

    if entry.get("remote_dirty", True):
        return True, str(entry.get("remote_dirty_reason") or "remote_change")

    if r_err is not None:
        return True, r_err

    if (
        watch_state.get("running") is not True
        or not is_pid_alive(watch_state.get("pid"))
        or watch_state.get("filters_md5") != current_filters_md5
    ):
        return True, "watcher_inactive_or_stale"

    wf = watch_state.get("folders", {}).get(key)
    if (
        not isinstance(wf, dict)
        or wf.get("local_path") != local_path
        or wf.get("exists") is not True
        or wf.get("overflow") is not False
    ):
        return True, "watcher_not_covering_folder"

    watching_since = wf.get("watching_since")
    if (
        isinstance(watching_since, bool)
        or not isinstance(watching_since, (int, float))
        or float(watching_since) > float(last_sync_start)
    ):
        return True, "watcher_restarted_since_last_sync"

    raw_last_ev = wf.get("last_event_ts", 0.0)
    last_event_ts = (
        float(raw_last_ev)
        if not isinstance(raw_last_ev, bool) and isinstance(raw_last_ev, (int, float))
        else 0.0
    )
    if last_event_ts >= float(last_sync_start):
        return True, "local_change"

    return False, "inotify+drive_clean"


def cmd_check(args: list[str]) -> int:
    refresh_roots = False
    positional: list[str] = []
    for a in args:
        if a == "--refresh-roots":
            refresh_roots = True
        else:
            positional.append(a)

    if len(positional) < 4:
        print(
            "Usage: check <work_dir> <folders_json> <force_full:0|1> <dry_run:0|1> [--refresh-roots]",
            file=sys.stderr,
        )
        return 2

    work_dir = Path(positional[0])
    configured = json.loads(positional[1])
    force_full = positional[2] != "0"
    dry_run = positional[3] != "0"

    current_filters_md5 = compute_file_md5(work_dir / "filters.txt")
    status_data = load_json_dict(work_dir / "status.json")
    watch_state = load_json_dict(work_dir / "watch_state.json")
    change_state_path = work_dir / "change_state.json"
    change_state = load_json_dict(change_state_path)

    remote_errors = poll_drive_changes(
        change_state,
        configured,
        refresh_roots=refresh_roots,
        from_mark_synced=False,
    )

    if not dry_run:
        save_json_atomic(change_state_path, change_state)

    result: dict[str, dict[str, Any]] = {}
    for item in configured:
        needs_sync, reason = evaluate_folder_sync(
            item,
            force_full=force_full,
            current_filters_md5=current_filters_md5,
            status_data=status_data,
            watch_state=watch_state,
            change_state=change_state,
            remote_errors=remote_errors,
        )
        result[item["key"]] = {
            "needs_sync": needs_sync,
            "reason": reason,
        }

    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_mark_synced(args: list[str]) -> int:
    refresh_roots = False
    positional: list[str] = []
    for a in args:
        if a == "--refresh-roots":
            refresh_roots = True
        else:
            positional.append(a)

    if len(positional) < 5:
        print(
            "Usage: mark-synced <work_dir> <key> <local_path> <remote_path> <sync_start_ts> [--refresh-roots]",
            file=sys.stderr,
        )
        return 2

    work_dir = Path(positional[0])
    key = positional[1]
    local_path = positional[2]
    remote_path = positional[3]
    sync_start_ts = float(positional[4])

    current_filters_md5 = compute_file_md5(work_dir / "filters.txt")
    change_state_path = work_dir / "change_state.json"
    change_state = load_json_dict(change_state_path)

    item = {
        "key": key,
        "local_path": local_path,
        "remote_path": remote_path,
    }
    # Load all configured folders (preferring folders.conf) so concurrent
    # remote changes to sibling folders are preserved even on first --init
    known_items: list[dict[str, str]] = [item]
    seen_keys = {key}
    folders_conf = work_dir / "folders.conf"
    if folders_conf.is_file():
        try:
            for cfg_item in parse_folders_conf(folders_conf):
                if cfg_item["key"] not in seen_keys:
                    known_items.append(cfg_item)
                    seen_keys.add(cfg_item["key"])
        except (FileNotFoundError, ValueError):
            pass

    for other_key, other_entry in change_state.get("folders", {}).items():
        if other_key in seen_keys or not isinstance(other_entry, dict):
            continue
        o_local = other_entry.get("local_path")
        o_remote = other_entry.get("remote_path")
        if isinstance(o_local, str) and isinstance(o_remote, str) and ":" in o_remote:
            known_items.append(
                {
                    "key": other_key,
                    "local_path": o_local,
                    "remote_path": o_remote,
                }
            )
            seen_keys.add(other_key)

    remote_errors = poll_drive_changes(
        change_state,
        known_items,
        refresh_roots=refresh_roots,
        from_mark_synced=True,
        mark_synced_key=key,
    )

    folders_state = change_state.setdefault("folders", {})
    r_err = remote_errors.get(remote_path)
    folders_state[key] = {
        "local_path": local_path,
        "remote_path": remote_path,
        "last_sync_start": sync_start_ts,
        "filters_md5": current_filters_md5,
        "remote_dirty": r_err is not None,
        "remote_dirty_reason": r_err,
        "synced_at": now_iso(),
    }

    save_json_atomic(change_state_path, change_state)
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print("Subcommand required: check | mark-synced", file=sys.stderr)
        return 2

    sub = sys.argv[1]
    rest = sys.argv[2:]
    if sub == "check":
        return cmd_check(rest)
    if sub == "mark-synced":
        return cmd_mark_synced(rest)

    print(f"Unknown subcommand: {sub}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
