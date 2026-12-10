#!/usr/bin/env bash
set -euo pipefail

# Garantisce che cron trovi rclone (snap) e gli strumenti standard
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"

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
Uso: sync.sh [opzioni] [cartella]

Sincronizza bidirezionalmente (rclone bisync) le coppie "sorgente -> destinazione"
configurate in ~/sysadmin/gdrive-sync/folders.conf (o $GDRIVE_SYNC_WORKDIR) e aggiorna
status.json per l'indicatore GNOME.

Opzioni:
  --init       Prima sincronizzazione (--resync); crea la cartella mancante se serve
  --dry-run    Simula le operazioni senza modificare file ne status.json
  --force      Bypassa il blocco --max-delete (solo se hai cancellato molti file volutamente)
  --full       Forza il controllo completo rclone bisync ignorando la cache inotify/Drive
  -h, --help   Mostra questo aiuto

Esempi:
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
      echo "Opzione non riconosciuta: $1" >&2
      usage >&2
      exit 1
      ;;
    *)
      if [[ -n "$TARGET_FILTER" ]]; then
        echo "Specifica al massimo una cartella come argomento." >&2
        exit 1
      fi
      TARGET_FILTER="${1%/}"
      shift
      ;;
  esac
done

mkdir -p "$WORK_DIR"

if [[ ! -f "$FOLDERS_FILE" ]]; then
  echo "ERRORE: file di configurazione non trovato: $FOLDERS_FILE" >&2
  exit 1
fi

if ! command -v rclone >/dev/null 2>&1; then
  echo "ERRORE: rclone non trovato nel PATH ($PATH)." >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERRORE: python3 non trovato nel PATH." >&2
  exit 1
fi

# Rotazione semplice del log se supera 2 MB
if [[ -f "$LOG_FILE" ]]; then
  log_size="$(stat -c%s "$LOG_FILE" 2>/dev/null || echo 0)"
  if [[ "$log_size" -gt 2097152 ]]; then
    mv -f "$LOG_FILE" "${LOG_FILE}.1"
  fi
fi

# Impedisce esecuzioni simultanee
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "Un'altra sincronizzazione e gia in corso (lock: $LOCK_FILE)." >&2
  exit 0
fi

# Carica e valida sorgenti e destinazioni direttamente da folders.conf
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
    echo "ERRORE: '${TARGET_FILTER}' non trovata in ${FOLDERS_FILE}." >&2
  else
    echo "Nessuna cartella configurata in ${FOLDERS_FILE}." >&2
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
    python3 "$STATUS_HELPER" finish-run "$STATUS_FILE" 1 "Sincronizzazione interrotta da segnale"
  fi
  exit 130
}
trap cleanup_on_signal INT TERM

FORCE_CHECK=0
if [[ "$INIT_MODE" -eq 1 || "$FORCE_MODE" -eq 1 || "$FULL_MODE" -eq 1 ]]; then
  FORCE_CHECK=1
fi

if ! CHECK_JSON="$(python3 "${PROJECT_DIR}/change_detector.py" check "$WORK_DIR" "$FOLDERS_JSON" "$FORCE_CHECK" "$DRY_RUN")"; then
  echo "ATTENZIONE: change_detector.py ha restituito un errore; eseguo sync completo di sicurezza." >&2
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
      echo "[dry-run] SKIP ${key}: nessuna modifica locale o su Drive (${skip_reason})"
    else
      python3 "$STATUS_HELPER" skip-folder "$STATUS_FILE" "$LOG_FILE" "$key" "$local_path" "$remote_path" "$skip_reason"
    fi
    continue
  fi

  local_exists=0
  remote_exists=0
  [[ -d "$local_path" ]] && local_exists=1
  if rclone lsf --dirs-only "$remote_path" >/dev/null 2>&1; then
    remote_exists=1
  fi

  if [[ "$local_exists" -eq 0 && "$remote_exists" -eq 0 ]]; then
    msg="Cartella assente sia in locale (${local_path}) sia su remoto (${remote_path})"
    echo "ATTENZIONE: ${msg}" >&2
    if [[ "$DRY_RUN" -eq 0 ]]; then
      python3 "$STATUS_HELPER" folder-error "$STATUS_FILE" "$key" "$local_path" "$remote_path" "$msg"
    fi
    FAILED=1
    continue
  fi

  if [[ "$INIT_MODE" -eq 1 ]]; then
    if [[ "$local_exists" -eq 0 ]]; then
      if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] Creerei cartella locale: ${local_path}"
      else
        mkdir -p "$local_path"
      fi
    fi
    if [[ "$remote_exists" -eq 0 ]]; then
      if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] Creerei cartella remota: ${remote_path}"
      else
        rclone mkdir "$remote_path"
      fi
    fi
  else
    if [[ "$local_exists" -eq 0 || "$remote_exists" -eq 0 ]]; then
      msg="Manca una cartella (locale=${local_exists}, remoto=${remote_exists}). Esegui --init"
      echo "ERRORE [${key}]: ${msg}" >&2
      if [[ "$DRY_RUN" -eq 0 ]]; then
        python3 "$STATUS_HELPER" folder-error "$STATUS_FILE" "$key" "$local_path" "$remote_path" "$msg"
      fi
      FAILED=1
      continue
    fi
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "============================================================"
    echo "[dry-run] ${local_path} <-> ${remote_path}"
    echo "============================================================"
    if [[ "$INIT_MODE" -eq 1 && ( "$local_exists" -eq 0 || "$remote_exists" -eq 0 ) ]]; then
      echo "[dry-run] Prima inizializzazione: verrebbe creata la cartella mancante e sincronizzati i file."
      if [[ "$local_exists" -eq 1 ]]; then
        rclone size "$local_path"
        rclone ls "$local_path" | sed -n '1,30p'
      else
        rclone size "$remote_path"
        rclone ls "$remote_path" | sed -n '1,30p'
      fi
    else
      if ! rclone bisync "$local_path" "$remote_path" "${BASE_OPTS[@]}" --dry-run --verbose; then
        FAILED=1
      fi
    fi
    continue
  fi

  SYNC_START_TS="$(python3 -c 'import time; print(f"{time.time():.6f}")')"
  if python3 "$STATUS_HELPER" run-folder \
    "$STATUS_FILE" "$LOG_FILE" "$key" "$local_path" "$remote_path" \
    -- rclone bisync "$local_path" "$remote_path" "${BASE_OPTS[@]}" \
       --use-json-log --stats 2s --stats-log-level NOTICE --verbose; then
    if ! python3 "${PROJECT_DIR}/change_detector.py" mark-synced "$WORK_DIR" "$key" "$local_path" "$remote_path" "$SYNC_START_TS"; then
      echo "ATTENZIONE [${key}]: aggiornamento change_state.json non riuscito." >&2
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
