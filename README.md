# z-gdrive-sync

![Ubuntu / GNOME Shell 47–51](https://img.shields.io/badge/Ubuntu%20%2F%20GNOME%20Shell-47--51-E95420?style=flat-square&logo=ubuntu&logoColor=white)
![Python 3.10+ stdlib](https://img.shields.io/badge/Python-3.10%2B%20stdlib-3776AB?style=flat-square&logo=python&logoColor=white)
![rclone bisync](https://img.shields.io/badge/rclone-bisync-4285F4?style=flat-square)
![Zero-Scan](https://img.shields.io/badge/Sync-Zero--Scan%20inotify%20%2B%20Drive%20Changes-2EC27E?style=flat-square)

Sincronizzazione bidirezionale automatica con `rclone bisync` su Google Drive, accelerata da un daemon `inotify` + Google Drive Changes API e affiancata da un indicatore LED live per la barra superiore di GNOME Shell.

![z-gdrive-sync GNOME Shell widget](docs/images/hero-topbar-widget.png)

## Panoramica e architettura Zero-Scan

Su cartelle di sviluppo con decine di migliaia di file (`node_modules`, `.git`, `.venv`, build cache), un controllo `rclone bisync` periodico può richiedere molti minuti anche quando non è cambiato nulla. `z-gdrive-sync` elimina le scansioni superflue con una pipeline a tre livelli:

1. **Directory pruning (`filters.txt`):** regole `- <dir>/**` che escludono a monte VCS, dipendenze, bytecode e artefatti di build (`.git/**`, `node_modules/**`, `.venv/**`, `__pycache__/**`, `dist/**`, `target/**`, ecc.) sia lato `rclone` sia lato watcher.
2. **Daemon locale `inotify` (`watcher.py`):** servizio utente `systemd` in pura stdlib Python (`libc.so.6` via `ctypes`) che mantiene watch solo sulle directory non escluse e registra l'ultimo timestamp di modifica atomico in `watch_state.json`, ignorando file temporanei ed editor swap.
3. **Delta check remoto (`change_detector.py`):** prima di invocare `rclone bisync`, `sync.sh` confronta `watch_state.json` ed esegue una singola chiamata incrementale all'API Google Drive `changes` (`pageToken` persistito in `change_state.json`, con gestione automatica del refresh OAuth tramite `rclone` e protezione dai burst di cancellazioni).

Solo le cartelle con modifiche locali o remote effettive avviano `rclone bisync`; tutti i cicli cron inattivi saltano il lavoro in **`< 1s`** mantenendo aggiornati `status.json` e il log.

## Widget Ubuntu / GNOME Shell

![Stati del widget GNOME Shell](docs/images/widget-states.png)

L'estensione (`gnome-extension/z-gdrive-sync@gnome-shell.local`) legge `status.json` in tempo reale (via `Gio.FileMonitor` + fallback a 3s) e mostra:

- **LED spento (grigio):** inattivo, ultimo ciclo completato senza errori (nessuna etichetta nel pannello).
- **LED verde (`Check ...` / `Sync N/M ↑↓ velocita`):** sincronizzazione o scansione in corso con etichetta a larghezza fissa a sinistra del pallino, così il LED resta ancorato esattamente allo stesso pixel della barra superiore; il tooltip al passaggio del mouse mostra progresso file, byte trasferiti, velocità istantanea ed ETA per ogni cartella.
- **LED rosso (`Err`):** errore riportato da `rclone bisync`, processo interrotto inaspettatamente, oppure nessun aggiornamento dal cron da oltre 1 ora (con grace period di 1 ora al login e alla ripresa dalla sospensione per evitare falsi allarmi).

## Requisiti

- Ubuntu / Linux con **GNOME Shell 47–51** (opzionale se usi solo la parte CLI/daemon).
- **Python 3.10+** (solo libreria standard; nessuna dipendenza `pip` esterna).
- **rclone** già installato e configurato con un remote Google Drive (es. `gdrive:`).
- `systemd --user` (per il servizio `gdrive-sync-watcher.service`) e `cron` (opzionale per esecuzioni periodiche).

## Installazione

```bash
git clone https://github.com/myusernameisze/z-gdrive-sync.git
cd z-gdrive-sync

# Installa estensione GNOME + servizio systemd watcher + cron ogni 30 minuti
./install.sh --with-cron
```

Opzioni disponibili per `install.sh`:
- `./install.sh` — installa estensione GNOME, copia gli esempi in `~/sysadmin/gdrive-sync/` (solo se assenti) e abilita `gdrive-sync-watcher.service` senza modificare il crontab.
- `./install.sh --with-cron` — aggiunge anche la voce cron `*/30 * * * * .../sync.sh`.
- `./install.sh --pack-only` — genera solo `dist/z-gdrive-sync@gnome-shell.local.shell-extension.zip`.

> **Nota Wayland:** alla prima installazione dell'estensione su GNOME/Wayland è necessario effettuare **logout/login** affinché GNOME Shell rilevi la nuova directory, poi eseguire:
> ```bash
> gnome-extensions enable z-gdrive-sync@gnome-shell.local
> ```

Per rimuovere estensione, servizio utente e voce cron (preservando dati e configurazioni in `~/sysadmin/gdrive-sync/`):
```bash
./uninstall.sh
```

## Configurazione

Per impostazione predefinita configurazione, stati e log risiedono in `~/sysadmin/gdrive-sync` (personalizzabile esportando `GDRIVE_SYNC_WORKDIR`):

- `folders.conf` (modello in `examples/folders.conf.example`): una coppia per riga nel formato:
  ```text
  ~/Archive -> gdrive:Backup/Archive
  ~/Projects -> gdrive:Backup/Projects
  ```
- `filters.txt` (modello in `examples/filters.txt.example`): esclusioni file e directory `/**` condivise tra `rclone bisync` e `watcher.py`.
- `status.json` — stato live consumato dal widget GNOME Shell.
- `watch_state.json` — stato e conteggio watch `inotify` aggiornato da `watcher.py`.
- `change_state.json` — token incrementale Drive API `changes` e cache dei `root_ids`.
- `sync.log` — log dettagliato con rotazione automatica oltre 2 MB.

## Utilizzo CLI (`sync.sh`)

```bash
# 1. Anteprima prima inizializzazione per una cartella (non modifica nulla)
./sync.sh --init --dry-run Archive

# 2. Prima inizializzazione (obbligatoria una volta per ogni cartella nuova o dopo modifiche a filters.txt)
./sync.sh --init Archive

# 3. Ciclo di sync standard (usa inotify + Drive changes; < 1s se non ci sono modifiche)
./sync.sh

# 4. Controllo completo forzato ignorando la cache inotify/Drive
./sync.sh --full

# 5. Bypassa la protezione --max-delete (solo dopo eliminazioni massive intenzionali)
./sync.sh --force Archive
```

## Gestione servizio watcher (`systemd`)

```bash
systemctl --user status gdrive-sync-watcher.service
systemctl --user restart gdrive-sync-watcher.service
journalctl --user -u gdrive-sync-watcher.service -n 50 --no-pager
```

## Struttura del repository

```text
z-gdrive-sync/
├── sync.sh                                  # Orchestratore principale (flock + delta check + rclone bisync)
├── watcher.py                               # Daemon inotify Linux (ctypes libc) con pruning da filters.txt
├── change_detector.py                       # Analisi modifiche locali + Google Drive Changes API
├── update_status.py                         # Helper atomico per status.json e parsing folders.conf
├── gdrive-sync-watcher.service              # Template systemd user unit
├── install.sh                               # Installer estensione GNOME + systemd + cron (--pack-only)
├── uninstall.sh                             # Rimozione pulita estensione + systemd + cron
├── examples/
│   ├── folders.conf.example                 # Esempio coppie locale -> remoto
│   └── filters.txt.example                  # Esempio esclusioni OS/editor/VCS/build/dipendenze
├── gnome-extension/
│   └── z-gdrive-sync@gnome-shell.local/     # Estensione GNOME Shell 47-51
│       ├── extension.js
│       ├── metadata.json
│       └── stylesheet.css
├── scripts/
│   └── generate_renders.mjs                 # Generatore screenshot 2x Retina (gjs + Cairo/Pango)
└── docs/
    └── images/
        ├── hero-topbar-widget.png
        └── widget-states.png
```
