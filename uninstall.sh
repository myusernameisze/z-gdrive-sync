#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORK_DIR="${GDRIVE_SYNC_WORKDIR:-${HOME}/sysadmin/gdrive-sync}"
EXT_UUID="z-gdrive-sync@gnome-shell.local"
EXT_DST="${HOME}/.local/share/gnome-shell/extensions/${EXT_UUID}"
SERVICE_NAME="gdrive-sync-watcher.service"
SERVICE_DST="${HOME}/.config/systemd/user/${SERVICE_NAME}"

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user disable --now "$SERVICE_NAME" 2>/dev/null || true
  rm -f "$SERVICE_DST"
  systemctl --user daemon-reload || true
  echo "Servizio '${SERVICE_NAME}' disabilitato e rimosso."
else
  rm -f "$SERVICE_DST"
fi

if command -v gnome-extensions >/dev/null 2>&1; then
  gnome-extensions disable "$EXT_UUID" 2>/dev/null || true
fi
if [[ -e "$EXT_DST" || -L "$EXT_DST" ]]; then
  rm -rf "$EXT_DST"
  echo "Estensione GNOME rimossa: ${EXT_DST}"
fi

current_cron="$(crontab -l 2>/dev/null || true)"
if [[ -n "$current_cron" ]] && grep -Fq "${PROJECT_DIR}/sync.sh" <<<"$current_cron"; then
  filtered_cron="$(grep -Fv "${PROJECT_DIR}/sync.sh" <<<"$current_cron" || true)"
  if [[ -n "$filtered_cron" ]]; then
    printf '%s\n' "$filtered_cron" | crontab -
  else
    crontab -r 2>/dev/null || true
  fi
  echo "Voce cron per ${PROJECT_DIR}/sync.sh rimossa."
fi

echo "I dati e le configurazioni in ${WORK_DIR} sono stati mantenuti."
