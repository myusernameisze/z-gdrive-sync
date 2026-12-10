#!/usr/bin/env python3
"""inotify daemon to detect local changes in configured gdrive-sync folders."""

from __future__ import annotations

import ctypes
import datetime
import errno
import hashlib
import json
import os
import re
import selectors
import signal
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from update_status import parse_folders_conf  # noqa: E402

# Linux inotify constants (<sys/inotify.h>)
IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ISDIR = 0x40000000

FOLDER_WATCH_MASK = (
    IN_MODIFY
    | IN_ATTRIB
    | IN_CLOSE_WRITE
    | IN_MOVED_FROM
    | IN_MOVED_TO
    | IN_CREATE
    | IN_DELETE
    | IN_DELETE_SELF
    | IN_MOVE_SELF
)
WORKDIR_WATCH_MASK = (
    IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE | IN_DELETE | IN_ATTRIB
)

EVENT_HEADER = struct.Struct("iIII")
FLUSH_INTERVAL_SEC = 0.35
COALESCE_DELAY_SEC = 0.05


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


def _split_braces(expr: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    i = 0
    while i < len(expr):
        ch = expr[i]
        if ch == "\\" and i + 1 < len(expr):
            buf.append(expr[i : i + 2])
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def _glob_to_regex(pat: str) -> str:
    out: list[str] = []
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if ch == "\\" and i + 1 < n:
            out.append(re.escape(pat[i + 1]))
            i += 2
        elif ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                out.append(".*")
                i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(r"\[")
                i += 1
            else:
                body = pat[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = j + 1
        elif ch == "{":
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if pat[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if pat[j] == "{":
                    depth += 1
                elif pat[j] == "}":
                    depth -= 1
                j += 1
            if depth != 0:
                out.append(r"\{")
                i += 1
            else:
                inner = pat[i + 1 : j - 1]
                alts = [_glob_to_regex(part) for part in _split_braces(inner)]
                out.append("(?:" + "|".join(alts) + ")")
                i = j
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


@dataclass(frozen=True)
class FilterRule:
    is_include: bool
    raw_pattern: str
    anchored: bool
    is_dir_rule: bool
    regex: re.Pattern[str]
    literal_prefix: str


def _extract_literal_prefix(pat: str) -> str:
    prefix: list[str] = []
    for ch in pat:
        if ch in ("*", "?", "[", "{", "\\"):
            break
        prefix.append(ch)
    return "".join(prefix)


class FilterEngine:
    """Evaluator compatible with rclone filters.txt rules."""

    def __init__(self, rules: list[FilterRule]) -> None:
        self.rules = rules

    @classmethod
    def from_file(cls, filters_path: Path) -> "FilterEngine":
        if not filters_path.is_file():
            return cls([])
        rules: list[FilterRule] = []
        for raw_line in filters_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if len(line) < 2 or line[0] not in ("+", "-") or not line[1].isspace():
                continue
            is_include = line[0] == "+"
            raw_pattern = line[1:].strip()
            if not raw_pattern:
                continue

            anchored = raw_pattern.startswith("/")
            pat = raw_pattern[1:] if anchored else raw_pattern
            is_dir_rule = pat.endswith("/**") or pat == "**"
            if pat.endswith("/**"):
                base_pat = pat[:-3]
                body = (_glob_to_regex(base_pat) + "/.*") if base_pat else ".*"
            else:
                body = _glob_to_regex(pat)

            prefix = "^" if anchored else "(?:^|/)"
            compiled = re.compile(f"{prefix}{body}$")
            rules.append(
                FilterRule(
                    is_include=is_include,
                    raw_pattern=raw_pattern,
                    anchored=anchored,
                    is_dir_rule=is_dir_rule,
                    regex=compiled,
                    literal_prefix=_extract_literal_prefix(pat),
                )
            )
        return cls(rules)

    def is_excluded(self, rel_path: str, is_dir: bool) -> bool:
        norm = rel_path.strip("/")
        if not norm:
            return False
        target = f"{norm}/" if is_dir else norm
        for rule in self.rules:
            if is_dir and not rule.is_dir_rule:
                continue
            if rule.regex.search(target):
                return not rule.is_include
        return False

    def _include_could_match_inside_dir(self, rule: FilterRule, rel_dir: str) -> bool:
        if not rule.anchored:
            return True
        if rule.regex.search(f"{rel_dir}/"):
            return True
        pref = rule.literal_prefix.rstrip("/")
        if not pref:
            return True
        return pref.startswith(f"{rel_dir}/") or rel_dir.startswith(pref)

    def should_prune_dir(self, rel_dir: str) -> bool:
        norm = rel_dir.strip("/")
        if not norm:
            return False
        target = f"{norm}/"
        for rule in self.rules:
            if rule.is_include:
                if self._include_could_match_inside_dir(rule, norm):
                    return False
                continue
            if rule.is_dir_rule and rule.regex.search(target):
                return True
        return False


class InotifyClient:
    """Minimal ctypes wrapper around libc inotify."""

    def __init__(self) -> None:
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)
        self._libc.inotify_init1.argtypes = [ctypes.c_int]
        self._libc.inotify_init1.restype = ctypes.c_int
        self._libc.inotify_add_watch.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        self._libc.inotify_add_watch.restype = ctypes.c_int
        self._libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        self._libc.inotify_rm_watch.restype = ctypes.c_int

        flags = os.O_NONBLOCK | os.O_CLOEXEC
        fd = self._libc.inotify_init1(flags)
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), "inotify_init1")
        self.fd = fd

    def add_watch(self, path: str, mask: int) -> int:
        raw_path = os.fsencode(path)
        wd = self._libc.inotify_add_watch(self.fd, raw_path, ctypes.c_uint32(mask))
        if wd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), path)
        return wd

    def rm_watch(self, wd: int) -> None:
        self._libc.inotify_rm_watch(self.fd, wd)

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            finally:
                self.fd = -1


@dataclass
class FolderState:
    key: str
    local_path: str
    exists: bool
    watching_since: float | None
    last_event_ts: float
    overflow: bool
    wds: dict[str, int]  # dir_path -> wd

    def to_json(self) -> dict[str, Any]:
        return {
            "local_path": self.local_path,
            "exists": self.exists,
            "watching_since": self.watching_since,
            "last_event_ts": self.last_event_ts,
            "watches": len(self.wds),
            "overflow": self.overflow,
        }


class SyncWatcher:
    def __init__(self, work_dir: Path) -> None:
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir_real = os.path.realpath(str(self.work_dir))
        self.folders_file = self.work_dir / "folders.conf"
        self.filters_file = self.work_dir / "filters.txt"
        self.state_file = self.work_dir / "watch_state.json"

        self.inotify = InotifyClient()
        self._sig_r, self._sig_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self._prev_wakeup_fd = signal.set_wakeup_fd(self._sig_w, warn_on_full_buffer=False)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.inotify.fd, selectors.EVENT_READ, data="inotify")
        self.selector.register(self._sig_r, selectors.EVENT_READ, data="signal")

        self.started_at = now_iso()
        self.filters_md5 = ""
        self.filter_engine = FilterEngine([])
        self.folders: dict[str, FolderState] = {}
        self.wd_refs: dict[int, set[tuple[str, str]]] = {}
        self.workdir_wd: int | None = None

        self._stop_requested = False
        self._dirty = False
        self._dirty_since = 0.0
        self._last_flush_ts = 0.0

        self._attach_workdir_watch()
        self.reload_all(force_rewatch=True)
        self.flush_state(running=True)

    def _attach_workdir_watch(self) -> None:
        try:
            self.workdir_wd = self.inotify.add_watch(
                str(self.work_dir), WORKDIR_WATCH_MASK
            )
        except OSError as exc:
            print(
                f"[watcher] WARNING: unable to watch {self.work_dir}: {exc}",
                file=sys.stderr,
            )

    def _add_dir_watch(self, folder: FolderState, dir_path: str) -> None:
        if dir_path in folder.wds:
            return
        try:
            wd = self.inotify.add_watch(dir_path, FOLDER_WATCH_MASK)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                if not folder.overflow:
                    print(
                        f"[watcher] WARNING: inotify ENOSPC watch limit reached for {folder.key} ({dir_path})",
                        file=sys.stderr,
                    )
                folder.overflow = True
            elif exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EACCES):
                print(
                    f"[watcher] Watch error for {dir_path}: {exc}",
                    file=sys.stderr,
                )
            return

        folder.wds[dir_path] = wd
        self.wd_refs.setdefault(wd, set()).add((folder.key, dir_path))
        if os.path.realpath(dir_path) == self.work_dir_real:
            self.workdir_wd = wd

    def _remove_dir_watch(self, folder: FolderState, dir_path: str) -> None:
        wd = folder.wds.pop(dir_path, None)
        if wd is None:
            return
        refs = self.wd_refs.get(wd)
        if refs is not None:
            refs.discard((folder.key, dir_path))
            if not refs:
                self.wd_refs.pop(wd, None)
                if wd == self.workdir_wd:
                    try:
                        self.workdir_wd = self.inotify.add_watch(
                            str(self.work_dir), WORKDIR_WATCH_MASK
                        )
                    except OSError:
                        pass
                else:
                    self.inotify.rm_watch(wd)

    def is_workdir_runtime_file(self, full_path: str) -> bool:
        if os.path.realpath(os.path.dirname(full_path)) != self.work_dir_real:
            return False
        base = os.path.basename(full_path)
        if base in ("gdrive-bisync.lock", "filters.txt.md5"):
            return True
        return base.startswith(
            ("sync.log", "status.json", "watch_state.json", "change_state.json")
        )

    def _remove_folder_watches(self, folder: FolderState) -> None:
        for dir_path in list(folder.wds.keys()):
            self._remove_dir_watch(folder, dir_path)

    def _walk_and_watch(self, folder: FolderState, start_dir: str) -> None:
        root_norm = folder.local_path.rstrip("/") or "/"
        stack = [start_dir]
        while stack:
            current = stack.pop()
            if current != root_norm:
                rel = os.path.relpath(current, root_norm)
                if rel != "." and self.filter_engine.should_prune_dir(rel):
                    continue
            self._add_dir_watch(folder, current)
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        sub_path = entry.path
                        rel_sub = os.path.relpath(sub_path, root_norm)
                        if self.filter_engine.should_prune_dir(rel_sub):
                            continue
                        stack.append(sub_path)
            except OSError:
                continue

    def _setup_folder(self, key: str, local_path: str) -> FolderState:
        exists = os.path.isdir(local_path)
        folder = FolderState(
            key=key,
            local_path=local_path,
            exists=exists,
            watching_since=None,
            last_event_ts=0.0,
            overflow=False,
            wds={},
        )
        if exists:
            self._walk_and_watch(folder, local_path)
            folder.watching_since = time.time()
        return folder

    def reload_all(self, force_rewatch: bool = False) -> None:
        new_md5 = compute_file_md5(self.filters_file)
        filters_changed = force_rewatch or (new_md5 != self.filters_md5)
        if filters_changed:
            self.filter_engine = FilterEngine.from_file(self.filters_file)
            self.filters_md5 = new_md5

        try:
            configured = parse_folders_conf(self.folders_file)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[watcher] Error reading folders.conf: {exc}", file=sys.stderr)
            return

        new_folders: dict[str, FolderState] = {}
        configured_keys = {item["key"]: item["local_path"] for item in configured}

        # Remove watches for deleted or changed folders
        for old_key, old_folder in list(self.folders.items()):
            new_path = configured_keys.get(old_key)
            exists_now = os.path.isdir(old_folder.local_path)
            if (
                filters_changed
                or new_path != old_folder.local_path
                or old_folder.exists != exists_now
            ):
                self._remove_folder_watches(old_folder)

        for item in configured:
            key = item["key"]
            local_path = item["local_path"]
            prev = self.folders.get(key)
            exists_now = os.path.isdir(local_path)
            if (
                not filters_changed
                and prev is not None
                and prev.local_path == local_path
                and prev.exists == exists_now
            ):
                new_folders[key] = prev
            else:
                created = self._setup_folder(key, local_path)
                if prev is not None and prev.local_path == local_path and exists_now:
                    created.last_event_ts = prev.last_event_ts
                new_folders[key] = created

        self.folders = new_folders

    def _mark_dirty(self) -> None:
        now = time.monotonic()
        if not self._dirty:
            self._dirty = True
            self._dirty_since = now

    def flush_state(self, running: bool = True) -> None:
        payload = {
            "running": running,
            "pid": os.getpid() if running else None,
            "started_at": self.started_at,
            "updated_at": now_iso(),
            "filters_md5": self.filters_md5,
            "folders": {
                key: folder.to_json() for key, folder in self.folders.items()
            },
        }
        tmp_path = self.state_file.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, self.state_file)
        self._dirty = False
        self._last_flush_ts = time.monotonic()

    def _handle_ignored(self, wd: int) -> None:
        if wd == self.workdir_wd:
            self.workdir_wd = None
            return
        refs = self.wd_refs.pop(wd, None)
        if not refs:
            return
        for key, dir_path in refs:
            folder = self.folders.get(key)
            if folder is not None:
                folder.wds.pop(dir_path, None)

    def _handle_folder_event(
        self, wd: int, mask: int, name: str, moved_self_candidates: list[tuple[str, str, int]]
    ) -> None:
        refs = list(self.wd_refs.get(wd, ()))
        if not refs:
            return

        is_dir = bool(mask & IN_ISDIR)
        now_ts = time.time()

        for key, dir_path in refs:
            folder = self.folders.get(key)
            if folder is None:
                continue

            if mask & (IN_DELETE_SELF | IN_MOVE_SELF):
                if dir_path == folder.local_path:
                    folder.exists = os.path.isdir(folder.local_path)
                    folder.last_event_ts = now_ts
                    if not folder.exists:
                        self._remove_folder_watches(folder)
                    self._mark_dirty()
                elif mask & IN_MOVE_SELF:
                    moved_self_candidates.append((key, dir_path, wd))
                continue

            if name:
                full_path = os.path.join(dir_path, name)
                if self.is_workdir_runtime_file(full_path):
                    continue
                rel_path = os.path.relpath(full_path, folder.local_path)
                if is_dir and (mask & (IN_CREATE | IN_MOVED_TO)):
                    if self.filter_engine.should_prune_dir(rel_path):
                        continue
                    self._walk_and_watch(folder, full_path)
                    if self.filter_engine.is_excluded(rel_path, is_dir=True):
                        self._mark_dirty()
                        continue
                elif self.filter_engine.is_excluded(rel_path, is_dir=is_dir):
                    continue
            elif os.path.realpath(dir_path) == self.work_dir_real:
                continue

            folder.last_event_ts = now_ts
            self._mark_dirty()

    def _process_inotify_buffer(self, data: bytes) -> None:
        offset = 0
        length = len(data)
        need_reload = False
        moved_self_candidates: list[tuple[str, str, int]] = []

        while offset + EVENT_HEADER.size <= length:
            wd, mask, _cookie, name_len = EVENT_HEADER.unpack_from(data, offset)
            offset += EVENT_HEADER.size
            raw_name = data[offset : offset + name_len]
            offset += name_len
            name = raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")

            if mask & IN_Q_OVERFLOW:
                print(
                    "[watcher] WARNING: IN_Q_OVERFLOW detected on inotify queue",
                    file=sys.stderr,
                )
                for folder in self.folders.values():
                    folder.overflow = True
                self._mark_dirty()
                continue

            if mask & IN_IGNORED:
                self._handle_ignored(wd)
                self._mark_dirty()
                continue

            if wd == self.workdir_wd:
                if (mask & WORKDIR_WATCH_MASK) and name in ("folders.conf", "filters.txt"):
                    need_reload = True
                if wd not in self.wd_refs:
                    continue

            self._handle_folder_event(wd, mask, name, moved_self_candidates)

        # Clean up subdirectories moved outside the watched tree
        for key, dir_path, wd in moved_self_candidates:
            folder = self.folders.get(key)
            if folder is None:
                continue
            # Directory is no longer at dir_path (nor remapped under a new name)
            if folder.wds.get(dir_path) == wd and not os.path.isdir(dir_path):
                self._remove_dir_watch(folder, dir_path)
                self._mark_dirty()

        if need_reload:
            self.reload_all(force_rewatch=False)
            self.flush_state(running=True)

    def _read_events(self) -> None:
        while True:
            try:
                chunk = os.read(self.inotify.fd, 65536)
            except BlockingIOError:
                break
            except InterruptedError:
                continue
            if not chunk:
                break
            self._process_inotify_buffer(chunk)

    def request_stop(self, _signum: int, _frame: Any) -> None:
        self._stop_requested = True

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)

        try:
            while not self._stop_requested:
                timeout: float | None = None
                if self._dirty:
                    now = time.monotonic()
                    earliest = max(
                        self._dirty_since + COALESCE_DELAY_SEC,
                        self._last_flush_ts + FLUSH_INTERVAL_SEC,
                    )
                    timeout = max(0.0, earliest - now)

                try:
                    events = self.selector.select(timeout=timeout)
                except InterruptedError:
                    events = []

                for key, _mask in events:
                    if key.data == "signal":
                        try:
                            os.read(self._sig_r, 64)
                        except BlockingIOError:
                            pass
                    elif key.data == "inotify":
                        self._read_events()

                if self._dirty and not self._stop_requested:
                    now = time.monotonic()
                    if (now - self._dirty_since >= COALESCE_DELAY_SEC) and (
                        now - self._last_flush_ts >= FLUSH_INTERVAL_SEC
                        or now - self._dirty_since >= 0.45
                    ):
                        self.flush_state(running=True)
        finally:
            try:
                self.flush_state(running=False)
            except OSError as exc:
                print(
                    f"[watcher] Error saving final state: {exc}",
                    file=sys.stderr,
                )
            self.selector.close()
            self.inotify.close()
            try:
                signal.set_wakeup_fd(self._prev_wakeup_fd)
            except (ValueError, OSError):
                pass
            for fd in (self._sig_r, self._sig_w):
                try:
                    os.close(fd)
                except OSError:
                    pass

        return 0


def main() -> int:
    work_dir = Path(
        os.environ.get("GDRIVE_SYNC_WORKDIR")
        or os.path.join(os.path.expanduser("~"), "sysadmin", "gdrive-sync")
    ).expanduser()
    watcher = SyncWatcher(work_dir)
    return watcher.run()


if __name__ == "__main__":
    raise SystemExit(main())
