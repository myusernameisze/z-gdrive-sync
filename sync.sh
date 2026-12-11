#!/usr/bin/env bash
set -euo pipefail

# Ensure cron finds snap rclone and standard tools while preserving caller PATH
for _p in /usr/local/sbin /usr/local/bin /usr/sbin /usr/bin /sbin /bin /snap/bin; do
  case ":${PATH}:" in
    *":${_p}:"*) ;;
    *) PATH="${PATH:+${PATH}:}${_p}" ;;
  esac
done
export PATH

USER_UID="$(id -u)"
if [[ -z "${XDG_RUNTIME_DIR:-}" && -d "/run/user/${USER_UID}" ]]; then
  export XDG_RUNTIME_DIR="/run/user/${USER_UID}"
fi
if [[ -z "${DBUS_SESSION_BUS_ADDRESS:-}" && -n "${XDG_RUNTIME_DIR:-}" && -S "${XDG_RUNTIME_DIR}/bus" ]]; then
  export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"
fi

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
STATUS_HELPER="${PROJECT_DIR}/update_status.py"

WORK_DIR="${GDRIVE_SYNC_WORKDIR:-${HOME}/sysadmin/gdrive-sync}"
FOLDERS_FILE="${WORK_DIR}/folders.conf"
FILTERS_FILE="${WORK_DIR}/filters.txt"
STATUS_FILE="${WORK_DIR}/status.json"
LOG_FILE="${WORK_DIR}/sync.log"
LOCK_FILE="${WORK_DIR}/gdrive-bisync.lock"

INIT_MODE=0
DRY_RUN=0
FORCE_MODE=0
FULL_MODE=0
TARGET_FILTER=""

usage() {
  cat <<'EOF'
Usage: sync.sh [options] [folder]

Bidirectionally syncs (rclone bisync) the "local -> remote" pairs configured in
~/sysadmin/gdrive-sync/folders.conf (or $GDRIVE_SYNC_WORKDIR) and updates
status.json for the GNOME Shell indicator.

Options:
  --init       Initial sync (--resync); creates missing local/remote root folders
  --dry-run    Simulate operations without modifying files or status.json
  --force      Bypass the --max-delete safety limit (only after intentional mass deletes)
  --full       Force a full rclone bisync check, bypassing the inotify/Drive cache
  -h, --help   Show this help message

Examples:
  ./sync.sh --init --dry-run Archive
  ./sync.sh --init Archive
  ./sync.sh --dry-run
  ./sync.sh --full
  ./sync.sh
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --init)
      INIT_MODE=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --force)
      FORCE_MODE=1
      shift
      ;;
    --full)
      FULL_MODE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
    *)
      if [[ -n "$TARGET_FILTER" ]]; then
        echo "Specify at most one folder argument." >&2
        exit 1
      fi
      TARGET_FILTER="${1%/}"
      shift
      ;;
  esac
done

mkdir -p "$WORK_DIR"

if [[ ! -f "$FOLDERS_FILE" ]]; then
  echo "ERROR: configuration file not found: $FOLDERS_FILE" >&2
  exit 1
fi

if ! command -v rclone >/dev/null 2>&1; then
  echo "ERROR: rclone not found in PATH ($PATH)." >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 not found in PATH." >&2
  exit 1
fi

# Prevent concurrent runs
exec 9>"$LOCK_FILE"
if [[ "$INIT_MODE" -eq 1 || "$FORCE_MODE" -eq 1 || "$FULL_MODE" -eq 1 || -t 1 ]]; then
  if ! flock -n 9; then
    echo "Waiting for active sync to release lock ($LOCK_FILE)..." >&2
    if ! flock -w 600 9; then
      echo "ERROR: timed out waiting for lock ($LOCK_FILE) after 600s." >&2
      exit 1
    fi
  fi
else
  if ! flock -n 9; then
    exit 0
  fi
fi

# Pre-flight rclone readiness check (e.g. snap cgroup unavailable before user login)
if ! RCLONE_READY_OUT="$(rclone version 2>&1)"; then
  if [[ "$INIT_MODE" -eq 0 && "$FORCE_MODE" -eq 0 && "$FULL_MODE" -eq 0 && "$DRY_RUN" -eq 0 && ! -t 1 ]] \
    && { [[ ! -S "/run/user/${USER_UID}/bus" ]] || grep -qi 'snap cgroup' <<<"$RCLONE_READY_OUT"; }; then
    exit 0
  fi
  echo "ERROR: rclone runtime is not ready: ${RCLONE_READY_OUT}" >&2
  exit 1
fi

# Rotate log file when larger than 2 MB (after acquiring lock)
if [[ -f "$LOG_FILE" ]]; then
  log_size="$(stat -c%s "$LOG_FILE" 2>/dev/null || echo 0)"
  if [[ "$log_size" -gt 2097152 ]]; then
    mv -f "$LOG_FILE" "${LOG_FILE}.1"
  fi
fi

# Load and validate local/remote pairs from folders.conf
FOLDERS_JSON="$(python3 "$STATUS_HELPER" parse-config "$FOLDERS_FILE" "$TARGET_FILTER")"

KEYS=()
LOCAL_PATHS=()
REMOTE_PATHS=()
while IFS= read -r -d '' key && IFS= read -r -d '' local_path && IFS= read -r -d '' remote_path; do
  KEYS+=("$key")
  LOCAL_PATHS+=("$local_path")
  REMOTE_PATHS+=("$remote_path")
done < <(python3 -c '
import json, sys
for item in json.loads(sys.argv[1]):
    sys.stdout.write(item["key"] + "\0" + item["local_path"] + "\0" + item["remote_path"] + "\0")
' "$FOLDERS_JSON")

if [[ "${#KEYS[@]}" -eq 0 ]]; then
  if [[ -n "$TARGET_FILTER" ]]; then
    echo "ERROR: '${TARGET_FILTER}' not found in ${FOLDERS_FILE}." >&2
  else
    echo "No folders configured in ${FOLDERS_FILE}." >&2
  fi
  exit 1
fi

BASE_OPTS=(
  --compare size,modtime
  --create-empty-src-dirs
  --drive-skip-gdocs
  --drive-chunk-size=128M
  --transfers 6
  --conflict-resolve none
  --max-delete 50
  --resilient
  --recover
)

if [[ -f "$FILTERS_FILE" ]]; then
  BASE_OPTS+=(--filters-file "$FILTERS_FILE")
fi
if [[ "$INIT_MODE" -eq 1 ]]; then
  BASE_OPTS+=(--resync)
fi
if [[ "$FORCE_MODE" -eq 1 ]]; then
  BASE_OPTS+=(--force)
fi

RUN_STARTED=0
FAILED=0

cleanup_on_signal() {
  if [[ "$RUN_STARTED" -eq 1 && "$DRY_RUN" -eq 0 ]]; then
    python3 "$STATUS_HELPER" finish-run "$STATUS_FILE" 1 "Sync interrupted by signal"
  fi
  exit 130
}
trap cleanup_on_signal INT TERM

FORCE_CHECK=0
if [[ "$INIT_MODE" -eq 1 || "$FORCE_MODE" -eq 1 || "$FULL_MODE" -eq 1 ]]; then
  FORCE_CHECK=1
fi

if ! CHECK_JSON="$(python3 "${PROJECT_DIR}/change_detector.py" check "$WORK_DIR" "$FOLDERS_JSON" "$FORCE_CHECK" "$DRY_RUN")"; then
  echo "WARNING: change_detector.py failed; falling back to full sync check." >&2
  CHECK_JSON="{}"
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  PARTIAL_FLAG="full"
  [[ -n "$TARGET_FILTER" ]] && PARTIAL_FLAG="partial"
  python3 "$STATUS_HELPER" start-run "$STATUS_FILE" "$$" "$FOLDERS_JSON" "$PARTIAL_FLAG"
  RUN_STARTED=1
fi

for i in "${!KEYS[@]}"; do
  key="${KEYS[$i]}"
  local_path="${LOCAL_PATHS[$i]}"
  remote_path="${REMOTE_PATHS[$i]}"

  IFS=$'\t' read -r needs_sync skip_reason < <(python3 -c '
import json, sys
data = {}
try:
    data = json.loads(sys.argv[1])
except Exception:
    data = {}
entry = data.get(sys.argv[2]) if isinstance(data, dict) else None
if isinstance(entry, dict) and entry.get("needs_sync") is False:
    print("0\t" + str(entry.get("reason", "clean")))
else:
    reason = entry.get("reason", "fallback") if isinstance(entry, dict) else "fallback"
    print("1\t" + str(reason))
' "$CHECK_JSON" "$key")

  if [[ "$needs_sync" == "0" && -d "$local_path" ]]; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "[dry-run] SKIP ${key}: no local or Drive changes (${skip_reason})"
    else
      python3 "$STATUS_HELPER" skip-folder "$STATUS_FILE" "$LOG_FILE" "$key" "$local_path" "$remote_path" "$skip_reason"
    fi
    continue
  fi

  local_exists=0
  remote_exists=0
  [[ -d "$local_path" ]] && local_exists=1

  set +e
  remote_check_out="$(rclone lsf --dirs-only "$remote_path" 2>&1)"
  remote_check_rc=$?
  set -e

  if [[ "$remote_check_rc" -eq 0 ]]; then
    remote_exists=1
  elif [[ "$remote_check_rc" -eq 3 ]] || grep -qi 'directory not found' <<<"$remote_check_out"; then
    remote_exists=0
  else
    last_err_line="$(printf '%s\n' "$remote_check_out" | awk 'NF{line=$0} END{print line}')"
    msg="Remote unreachable (rclone rc=${remote_check_rc}): ${last_err_line:-unknown error}"
    echo "ERROR [${key}]: ${msg}" >&2
    if [[ "$DRY_RUN" -eq 0 ]]; then
      python3 "$STATUS_HELPER" folder-error "$STATUS_FILE" "$key" "$local_path" "$remote_path" "$msg"
    fi
    FAILED=1
    continue
  fi

  if [[ "$local_exists" -eq 0 && "$remote_exists" -eq 0 ]]; then
    msg="Folder missing both locally (${local_path}) and remotely (${remote_path})"
    echo "WARNING: ${msg}" >&2
    if [[ "$DRY_RUN" -eq 0 ]]; then
      python3 "$STATUS_HELPER" folder-error "$STATUS_FILE" "$key" "$local_path" "$remote_path" "$msg"
    fi
    FAILED=1
    continue
  fi

  if [[ "$INIT_MODE" -eq 1 ]]; then
    if [[ "$local_exists" -eq 0 ]]; then
      if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] Would create local folder: ${local_path}"
      else
        mkdir -p "$local_path"
      fi
    fi
    if [[ "$remote_exists" -eq 0 ]]; then
      if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] Would create remote folder: ${remote_path}"
      else
        rclone mkdir "$remote_path"
      fi
    fi
  else
    if [[ "$local_exists" -eq 0 || "$remote_exists" -eq 0 ]]; then
      msg="Missing folder (local=${local_exists}, remote=${remote_exists}). Run --init"
      echo "ERROR [${key}]: ${msg}" >&2
      if [[ "$DRY_RUN" -eq 0 ]]; then
        python3 "$STATUS_HELPER" folder-error "$STATUS_FILE" "$key" "$local_path" "$remote_path" "$msg"
      fi
      FAILED=1
      continue
    fi
  fi

  FOLDER_OPTS=("${BASE_OPTS[@]}")
  while IFS= read -r -d '' pat; do
    FOLDER_OPTS+=(--exclude "$pat")
  done < <(python3 -c '
import os, sys
local_real = os.path.realpath(sys.argv[1])
work_real = os.path.realpath(sys.argv[2])
try:
    common = os.path.commonpath([local_real, work_real])
except ValueError:
    common = ""
if common == local_real:
    rel = os.path.relpath(work_real, local_real).replace(os.sep, "/")
    rel_prefix = "" if rel == "." else f"{rel}/"
    for name in (
        "sync.log*",
        "status.json*",
        "watch_state.json*",
        "change_state.json*",
        "gdrive-bisync.lock",
        "filters.txt.md5",
    ):
        sys.stdout.write(f"/{rel_prefix}{name}\0")
' "$local_path" "$WORK_DIR")

  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "============================================================"
    echo "[dry-run] ${local_path} <-> ${remote_path}"
    echo "============================================================"
    if [[ "$INIT_MODE" -eq 1 && ( "$local_exists" -eq 0 || "$remote_exists" -eq 0 ) ]]; then
      echo "[dry-run] Initial sync: would create missing folder and sync files."
      if [[ "$local_exists" -eq 1 ]]; then
        rclone size "$local_path"
        rclone ls "$local_path" | sed -n '1,30p'
      else
        rclone size "$remote_path"
        rclone ls "$remote_path" | sed -n '1,30p'
      fi
    else
      if ! rclone bisync "$local_path" "$remote_path" "${FOLDER_OPTS[@]}" --dry-run --verbose; then
        FAILED=1
      fi
    fi
    continue
  fi

  SYNC_START_TS="$(python3 -c 'import time; print(f"{time.time():.6f}")')"
  if python3 "$STATUS_HELPER" run-folder \
    "$STATUS_FILE" "$LOG_FILE" "$key" "$local_path" "$remote_path" \
    -- rclone bisync "$local_path" "$remote_path" "${FOLDER_OPTS[@]}" \
       --use-json-log --stats 2s --stats-log-level NOTICE --verbose; then
    if ! python3 "${PROJECT_DIR}/change_detector.py" mark-synced "$WORK_DIR" "$key" "$local_path" "$remote_path" "$SYNC_START_TS"; then
      echo "WARNING [${key}]: failed to update change_state.json." >&2
    fi
  else
    FAILED=1
  fi
done

if [[ "$DRY_RUN" -eq 0 ]]; then
  python3 "$STATUS_HELPER" finish-run "$STATUS_FILE" "$FAILED"
fi

if [[ "$FAILED" -ne 0 ]]; then
  exit 1
fi
