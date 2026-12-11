# z-gdrive-sync

[![Ubuntu / GNOME Shell 47–51](https://img.shields.io/badge/Ubuntu%20%2F%20GNOME%20Shell-47--51-E95420?style=flat-square&logo=ubuntu&logoColor=white)](https://extensions.gnome.org/)
[![Python 3.10+ stdlib](https://img.shields.io/badge/Python-3.10%2B%20stdlib-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![rclone bisync](https://img.shields.io/badge/rclone-bisync-4285F4?style=flat-square)](https://rclone.org/bisync/)
[![Zero-Scan inotify + Drive Changes](https://img.shields.io/badge/Sync-Zero--Scan%20inotify%20%2B%20Drive%20Changes-2EC27E?style=flat-square)](https://developers.google.com/drive/api/guides/manage-changes)

Automated bidirectional Google Drive synchronization built on `rclone bisync`, accelerated by a Linux `inotify` daemon and Google Drive Changes API delta check, paired with a live GNOME Shell top-bar LED indicator.

![z-gdrive-sync GNOME Shell top-bar widget](docs/images/hero-topbar-widget.png)

## Overview & 3-Tier Zero-Scan Architecture

On developer workstations containing tens of thousands of files (`node_modules`, `.git`, `.venv`, build caches), a periodic `rclone bisync` sweep can take minutes per run even when zero files changed. `z-gdrive-sync` eliminates redundant disk and API scans through a three-tier pipeline:

1. **Directory Pruning (`filters.txt`):** `- <dir>/**` exclusion rules prune VCS metadata, dependency trees, bytecode, and build artifacts (`.git/**`, `node_modules/**`, `.venv/**`, `__pycache__/**`, `dist/**`, `target/**`, etc.) at both the `rclone` traversal level and the local `inotify` watcher.
2. **Local `inotify` Daemon (`watcher.py`):** A pure-stdlib Python `systemd --user` service (`libc.so.6` via `ctypes`) attaches watches only to non-excluded directories, ignores editor/OS swap and log files (`*.log`, `*.log.*`), hot-reloads on config edits, and atomically persists `last_event_ts` per folder to `watch_state.json`.
3. **Remote Delta Check (`change_detector.py`):** Before invoking `rclone bisync`, `sync.sh` compares `watch_state.json` against a single incremental Google Drive `changes` API poll (`pageToken` persisted in `change_state.json`, with automatic OAuth token refresh via `rclone` and bulk-deletion burst protection).

Only folders with actual local or remote changes invoke `rclone bisync`; idle cron cycles skip every clean folder in **`< 1s`** while keeping `status.json` and `sync.log` current.

## Ubuntu / GNOME Shell Widget

![z-gdrive-sync GNOME Shell widget states](docs/images/widget-states.png)

The GNOME Shell extension (`gnome-extension/z-gdrive-sync@gnome-shell.local`, supporting **GNOME Shell 47–51**) monitors `status.json` via `Gio.FileMonitor` (with a 3-second polling fallback) and exposes three status states (plus live `Free / Total` Google Drive storage fetched via `rclone about` at the end of each sync run right beside `Last check`):

- **Off (grey LED):** Idle, last cycle completed with no errors (no text label shown on the panel).
- **Green LED (`Check ...` / `Sync N/M ↑↓ speed`):** Active scan or transfer. Uses a fixed-width label to the left of the dot so the LED stays anchored to the exact same pixel in GNOME's top-right panel. Hovering reveals per-folder transfer progress, byte counters, live throughput, and ETA.
- **Red LED (`Err`):** Triggered when `rclone bisync` reports an error, a sync PID exits unexpectedly, or cron stops updating for over 1 hour (with a 1-hour grace period at login and after suspend/resume to avoid false alerts).

## Requirements

- **Ubuntu** (or any Linux distribution running **GNOME Shell 47–51** if using the top-bar widget; CLI/daemon works standalone).
- **Python 3.10+** (standard library only — zero external `pip` dependencies).
- **rclone** installed and authenticated with a Google Drive remote (e.g. `gdrive:`).
- `systemd --user` (for `gdrive-sync-watcher.service`) and `cron` (optional, for periodic execution).

## Quick Start & Installation

```bash
git clone https://github.com/myusernameisze/z-gdrive-sync.git
cd z-gdrive-sync

# Install GNOME extension, systemd watcher service, and 30-minute cron job
./install.sh --with-cron
```

`install.sh` options:
- `./install.sh` — installs the GNOME Shell extension, seeds missing configs in `~/sysadmin/gdrive-sync/` from `examples/`, and enables `gdrive-sync-watcher.service` without modifying your crontab.
- `./install.sh --with-cron` — also adds `*/30 * * * * .../sync.sh >>.../sync.log 2>&1` to your user crontab.
- `./install.sh --pack-only` — builds `dist/z-gdrive-sync@gnome-shell.local.shell-extension.zip` without installing.

> [!NOTE]
> On a first-time Wayland install, GNOME Shell only scans `~/.local/share/gnome-shell/extensions/` at session startup. Log out and back in once if prompted, then run:
> ```bash
> gnome-extensions enable z-gdrive-sync@gnome-shell.local
> ```

To cleanly remove the GNOME extension, systemd user unit, and cron entry (while preserving your configuration and state files in `~/sysadmin/gdrive-sync/`):

```bash
./uninstall.sh
```

## Configuration

By default, configuration, state, and logs live in `~/sysadmin/gdrive-sync` (override via `GDRIVE_SYNC_WORKDIR`):

- `folders.conf` (template: `examples/folders.conf.example`) — one `local -> remote` pair per line:
  ```text
  ~/Archive -> gdrive:Backup/Archive
  ~/Projects -> gdrive:Backup/Projects
  ```
- `filters.txt` (template: `examples/filters.txt.example`) — file and directory `/**` exclusion rules shared by `rclone bisync` and `watcher.py`.
- `status.json` — live telemetry consumed by the GNOME Shell extension.
- `watch_state.json` — `inotify` watch coverage and per-folder `last_event_ts` maintained by `watcher.py`.
- `change_state.json` — Google Drive `changes` API `pageToken`, `root_ids`, and `parent_cache`.
- `sync.log` — detailed sync log (automatically rotated above 2 MB).

> [!TIP]
> If `GDRIVE_SYNC_WORKDIR` (e.g. `~/sysadmin/gdrive-sync`) resides inside one of your synced folders (e.g. `~/sysadmin`), `sync.sh` and `watcher.py` automatically exclude volatile runtime files (`sync.log*`, `status.json*`, `watch_state.json*`, `change_state.json*`, `gdrive-bisync.lock`, `filters.txt.md5`) from transfers and dirty-state tracking while still backing up `folders.conf` and `filters.txt`.

## CLI Usage (`sync.sh`)

```bash
# 1. Preview initial sync for a folder without modifying files
./sync.sh --init --dry-run Archive

# 2. Initialize bisync baseline (required once per new folder or after editing filters.txt)
./sync.sh --init Archive

# 3. Standard sync pass (uses inotify + Drive changes; < 1s when clean)
./sync.sh

# 4. Force a full rclone bisync check bypassing the inotify/Drive cache
./sync.sh --full

# 5. Bypass the --max-delete safety threshold after intentional mass deletions
./sync.sh --force Archive
```

## Managing the `systemd` Watcher Service

```bash
systemctl --user status gdrive-sync-watcher.service
systemctl --user restart gdrive-sync-watcher.service
journalctl --user -u gdrive-sync-watcher.service -n 50 --no-pager
```

## Repository Structure

```text
z-gdrive-sync/
├── sync.sh                                  # Main orchestrator (flock + delta check + rclone bisync)
├── watcher.py                               # Linux inotify daemon (ctypes libc) with filters.txt pruning
├── change_detector.py                       # Local watch_state + Google Drive Changes API detector
├── update_status.py                         # Atomic status.json helper and folders.conf parser
├── gdrive-sync-watcher.service              # systemd user unit template
├── install.sh                               # Installer for GNOME extension, systemd service, and cron
├── uninstall.sh                             # Clean uninstaller preserving workdir configs/data
├── examples/
│   ├── folders.conf.example                 # Example local -> remote folder pairs
│   └── filters.txt.example                  # Example OS/editor/VCS/build/dependency exclusions
├── gnome-extension/
│   └── z-gdrive-sync@gnome-shell.local/     # GNOME Shell 47-51 extension
│       ├── extension.js
│       ├── metadata.json
│       └── stylesheet.css
├── scripts/
│   └── generate_renders.mjs                 # 2x Retina screenshot generator (gjs + Cairo/Pango)
└── docs/
    └── images/
        ├── hero-topbar-widget.png
        └── widget-states.png
```
