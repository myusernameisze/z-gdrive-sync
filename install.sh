#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORK_DIR="${GDRIVE_SYNC_WORKDIR:-${HOME}/sysadmin/gdrive-sync}"
EXT_UUID="z-gdrive-sync@gnome-shell.local"
EXT_SRC="${PROJECT_DIR}/gnome-extension/${EXT_UUID}"
EXT_DST_DIR="${HOME}/.local/share/gnome-shell/extensions"
EXT_DST="${EXT_DST_DIR}/${EXT_UUID}"
SERVICE_NAME="gdrive-sync-watcher.service"
SERVICE_TMPL="${PROJECT_DIR}/${SERVICE_NAME}"
SERVICE_DST_DIR="${HOME}/.config/systemd/user"
SERVICE_DST="${SERVICE_DST_DIR}/${SERVICE_NAME}"
CRON_LINE="*/30 * * * * ${PROJECT_DIR}/sync.sh >>${WORK_DIR}/sync.log 2>&1"

WITH_CRON=0
PACK_ONLY=0

usage() {
  cat <<'EOF'
Usage: install.sh [options]

Installs the z-gdrive-sync GNOME Shell extension, the gdrive-sync-watcher.service
systemd user unit, and initializes missing configuration files.

Options:
  --with-cron   Also add a 30-minute cron job for sync.sh
  --pack-only   Only build dist/z-gdrive-sync@gnome-shell.local.shell-extension.zip
  -h, --help    Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-cron)
      WITH_CRON=1
      shift
      ;;
    --pack-only)
      PACK_ONLY=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

pack_extension() {
  local dist_dir="${PROJECT_DIR}/dist"
  local zip_path="${dist_dir}/${EXT_UUID}.shell-extension.zip"
  mkdir -p "$dist_dir"
  rm -f "$zip_path"

  if command -v gnome-extensions >/dev/null 2>&1; then
    if gnome-extensions pack "$EXT_SRC" --force --out-dir="$dist_dir" >/dev/null 2>&1; then
      echo "Extension package created: ${zip_path}"
      return 0
    fi
  fi

  python3 - "$EXT_SRC" "$zip_path" <<'PY'
import sys, zipfile
from pathlib import Path

src = Path(sys.argv[1])
dst = Path(sys.argv[2])
with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(src.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(src).as_posix())
PY
  echo "Extension package created: ${zip_path}"
}

if [[ "$PACK_ONLY" -eq 1 ]]; then
  pack_extension
  exit 0
fi

mkdir -p "$WORK_DIR"
if [[ ! -f "${WORK_DIR}/folders.conf" && -f "${PROJECT_DIR}/examples/folders.conf.example" ]]; then
  cp "${PROJECT_DIR}/examples/folders.conf.example" "${WORK_DIR}/folders.conf"
  echo "Created initial configuration file: ${WORK_DIR}/folders.conf"
fi
if [[ ! -f "${WORK_DIR}/filters.txt" && -f "${PROJECT_DIR}/examples/filters.txt.example" ]]; then
  cp "${PROJECT_DIR}/examples/filters.txt.example" "${WORK_DIR}/filters.txt"
  echo "Created initial exclusion filters file: ${WORK_DIR}/filters.txt"
fi

mkdir -p "$EXT_DST_DIR"
rm -rf "$EXT_DST"
mkdir -p "$EXT_DST"
cp -r "${EXT_SRC}/." "$EXT_DST/"
echo "GNOME extension installed to: ${EXT_DST}"

mkdir -p "$SERVICE_DST_DIR"
rm -f "$SERVICE_DST"
python3 - "$SERVICE_TMPL" "$SERVICE_DST" "$PROJECT_DIR" "$WORK_DIR" <<'PY'
import sys
from pathlib import Path

tmpl, dst, project_dir, work_dir = sys.argv[1:5]
rendered = (
    Path(tmpl)
    .read_text(encoding="utf-8")
    .replace("@PROJECT_DIR@", project_dir)
    .replace("@WORK_DIR@", work_dir)
)
Path(dst).write_text(rendered, encoding="utf-8")
PY
echo "Rendered systemd user unit: ${SERVICE_DST}"

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload
  systemctl --user enable --now "$SERVICE_NAME"
  echo "Service '${SERVICE_NAME}' enabled and started."
fi

if command -v gnome-extensions >/dev/null 2>&1; then
  if gnome-extensions enable "$EXT_UUID" 2>/dev/null; then
    echo "Extension '${EXT_UUID}' enabled."
  else
    echo "Note: on Wayland first install, log out and back in, then run:"
    echo "  gnome-extensions enable ${EXT_UUID}"
  fi
fi

if [[ "$WITH_CRON" -eq 1 ]]; then
  current_cron="$(crontab -l 2>/dev/null || true)"
  if grep -Fq "${PROJECT_DIR}/sync.sh" <<<"$current_cron"; then
    echo "Cron entry already present in crontab."
  else
    {
      [[ -n "$current_cron" ]] && printf '%s\n' "$current_cron"
      printf '%s\n' "$CRON_LINE"
    } | crontab -
    echo "Added 30-minute cron entry: ${CRON_LINE}"
  fi
else
  echo ""
  echo "To enable the 30-minute cron job, run:"
  echo "  ${PROJECT_DIR}/install.sh --with-cron"
  echo "or add manually via 'crontab -e':"
  echo "  ${CRON_LINE}"
fi
