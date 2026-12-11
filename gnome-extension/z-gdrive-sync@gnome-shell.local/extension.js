import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Gio from 'gi://Gio';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const WORK_DIR = GLib.getenv('GDRIVE_SYNC_WORKDIR') || GLib.build_filenamev([GLib.get_home_dir(), 'sysadmin', 'gdrive-sync']);
const STATUS_PATH = GLib.build_filenamev([WORK_DIR, 'status.json']);
const FOLDERS_PATH = GLib.build_filenamev([WORK_DIR, 'folders.conf']);
const TOOLTIP_WIDTH = 360;
const STALE_TIMEOUT_SEC = 3600;
const SUSPEND_JUMP_SEC = 60;

const DECODER = new TextDecoder('utf-8');

function readTextFile(path) {
    if (!GLib.file_test(path, GLib.FileTest.EXISTS))
        return null;
    try {
        const [ok, bytes] = GLib.file_get_contents(path);
        if (!ok || !bytes)
            return null;
        return DECODER.decode(bytes);
    } catch {
        return null;
    }
}

function parseConfiguredFolders() {
    const content = readTextFile(FOLDERS_PATH);
    if (!content)
        return [];

    const homeDir = GLib.get_home_dir();
    const rawEntries = [];
    for (const rawLine of content.split(/\r?\n/)) {
        const line = rawLine.trim();
        if (!line || line.startsWith('#'))
            continue;

        let sepIdx = line.indexOf('<->');
        let sepLen = 3;
        if (sepIdx === -1) {
            sepIdx = line.indexOf('->');
            sepLen = 2;
        }
        if (sepIdx === -1)
            continue;

        let localRaw = line.slice(0, sepIdx).trim();
        const remoteRaw = line.slice(sepIdx + sepLen).trim();
        if (!localRaw || !remoteRaw || !remoteRaw.includes(':'))
            continue;

        if (localRaw === '~')
            localRaw = homeDir;
        else if (localRaw.startsWith('~/'))
            localRaw = GLib.build_filenamev([homeDir, localRaw.slice(2)]);

        const localPath = localRaw.replace(/\/+$/, '') || '/';
        rawEntries.push(localPath);
    }

    const baseCounts = new Map();
    for (const localPath of rawEntries) {
        const base = GLib.path_get_basename(localPath) || localPath;
        baseCounts.set(base, (baseCounts.get(base) || 0) + 1);
    }

    return rawEntries.map(localPath => {
        const base = GLib.path_get_basename(localPath) || localPath;
        return baseCounts.get(base) === 1 ? base : localPath;
    });
}

function formatTime(isoString) {
    if (!isoString)
        return null;
    const match = isoString.match(/T(\d{2}:\d{2})/);
    return match ? match[1] : isoString;
}

function formatSpeed(bytesPerSec) {
    const bps = Number(bytesPerSec || 0);
    if (bps <= 0)
        return null;
    if (bps >= 1073741824)
        return `${(bps / 1073741824).toFixed(1)} GB/s`;
    if (bps >= 1048576)
        return `${(bps / 1048576).toFixed(1)} MB/s`;
    if (bps >= 1024)
        return `${Math.round(bps / 1024)} KB/s`;
    return `${Math.round(bps)} B/s`;
}

function formatBytes(bytes) {
    const b = Number(bytes || 0);
    if (b <= 0)
        return '0 B';
    if (b >= 1099511627776) {
        const tb = b / 1099511627776;
        const s = (tb >= 10 ? tb.toFixed(1) : tb.toFixed(2)).replace(/\.0+$/, '');
        return `${s} TB`;
    }
    if (b >= 1073741824)
        return `${(b / 1073741824).toFixed(2).replace(/\.0+$/, '')} GB`;
    if (b >= 1048576)
        return `${(b / 1048576).toFixed(1)} MB`;
    if (b >= 1024)
        return `${Math.round(b / 1024)} KB`;
    return `${Math.round(b)} B`;
}

function formatQuotaSuffix(status) {
    const free = status?.drive_free_bytes;
    const total = status?.drive_total_bytes;
    const hasFree = typeof free === 'number' && Number.isFinite(free) && free >= 0;
    const hasTotal = typeof total === 'number' && Number.isFinite(total) && total > 0;
    if (hasFree && hasTotal)
        return ` · Free: ${formatBytes(free)} / ${formatBytes(total)}`;
    if (hasFree)
        return ` · Free: ${formatBytes(free)}`;
    return '';
}

function formatEta(seconds) {
    if (seconds === null || seconds === undefined)
        return null;
    const s = Math.round(Number(seconds));
    if (!Number.isFinite(s) || s < 0)
        return null;
    if (s < 60)
        return `${s}s`;
    const mins = Math.floor(s / 60);
    const remS = s % 60;
    if (mins < 60)
        return `${mins}m ${String(remS).padStart(2, '0')}s`;
    const hrs = Math.floor(mins / 60);
    const remM = mins % 60;
    return `${hrs}h ${String(remM).padStart(2, '0')}m`;
}

function formatSpeedWithArrow(info) {
    const up = Number(info?.upload_speed || 0);
    const down = Number(info?.download_speed || 0);
    const fallback = Number(info?.speed || 0);

    if (up > 0 || down > 0) {
        if (up >= down)
            return `↑ ${formatSpeed(up)}`;
        return `↓ ${formatSpeed(down)}`;
    }
    if (fallback > 0)
        return `↕ ${formatSpeed(fallback)}`;
    return null;
}

function isPidAlive(pid) {
    if (!pid || typeof pid !== 'number')
        return false;
    return GLib.file_test(`/proc/${pid}`, GLib.FileTest.EXISTS);
}

function parseIsoUnixSec(isoString) {
    if (!isoString || typeof isoString !== 'string')
        return null;
    try {
        const dt = GLib.DateTime.new_from_iso8601(isoString, null);
        return dt ? dt.to_unix() : null;
    } catch {
        return null;
    }
}

function getFileMtimeSec(path) {
    try {
        const info = Gio.File.new_for_path(path).query_info('time::modified', Gio.FileQueryInfoFlags.NONE, null);
        return info.get_modification_date_time()?.to_unix() ?? null;
    } catch {
        return null;
    }
}

const GDriveSyncLed = GObject.registerClass(
class GDriveSyncLed extends PanelMenu.Button {
    _init() {
        // dontCreateMenu = true -> display-only indicator
        super._init(0.0, 'GDrive Sync LED', true);

        this.track_hover = true;
        this.reactive = true;

        this._led = new St.Widget({
            style_class: 'gdrive-led-dot gdrive-led-off',
            y_align: Clutter.ActorAlign.CENTER,
        });

        this._panelLabel = new St.Label({
            text: '',
            style_class: 'gdrive-led-label',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });

        const box = new St.BoxLayout({
            orientation: Clutter.Orientation.HORIZONTAL,
            style_class: 'gdrive-led-box',
            y_align: Clutter.ActorAlign.CENTER,
        });
        // Fixed-width label to the left of the LED:
        // keeps the LED anchored to the exact same pixel in GNOME's right panel
        box.add_child(this._panelLabel);
        box.add_child(this._led);
        this.add_child(box);

        this._tooltip = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL,
            style_class: 'gdrive-tooltip',
            reactive: false,
            visible: false,
        });
        Main.layoutManager.uiGroup.add_child(this._tooltip);

        this._hoverSignalId = this.connect('notify::hover', () => {
            if (this.hover) {
                this._refresh();
                this._showTooltip();
            } else {
                this._tooltip.hide();
            }
        });

        this._dirMonitor = null;
        this._monitorSignalId = 0;
        this._setupMonitor();

        this._timerId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 3, () => {
            this._refresh();
            return GLib.SOURCE_CONTINUE;
        });

        this._lastMonoSec = GLib.get_monotonic_time() / 1_000_000;
        this._lastRealSec = GLib.get_real_time() / 1_000_000;
        this._graceUntilMonoSec = STALE_TIMEOUT_SEC;

        this._refresh();
    }

    _setupMonitor() {
        try {
            const dir = Gio.File.new_for_path(WORK_DIR);
            if (!dir.query_exists(null))
                return;
            this._dirMonitor = dir.monitor_directory(Gio.FileMonitorFlags.NONE, null);
            this._monitorSignalId = this._dirMonitor.connect('changed', (_m, file) => {
                const name = file?.get_basename();
                if (name === 'status.json' || name === 'folders.conf')
                    this._refresh();
            });
        } catch {
            // Periodic polling remains active as fallback
        }
    }

    _loadState() {
        const monoSec = GLib.get_monotonic_time() / 1_000_000;
        const realSec = GLib.get_real_time() / 1_000_000;
        if ((realSec - this._lastRealSec) - (monoSec - this._lastMonoSec) > SUSPEND_JUMP_SEC)
            this._graceUntilMonoSec = Math.max(this._graceUntilMonoSec, monoSec + STALE_TIMEOUT_SEC);
        this._lastMonoSec = monoSec;
        this._lastRealSec = realSec;

        const configured = parseConfiguredFolders();
        const raw = readTextFile(STATUS_PATH);
        let status = null;
        if (raw) {
            try {
                status = JSON.parse(raw);
            } catch {
                status = null;
            }
        }

        if (!status || typeof status !== 'object') {
            if (configured.length > 0 && monoSec >= this._graceUntilMonoSec) {
                return {
                    effectiveState: 'error',
                    status: null,
                    configured,
                    staleError: 'No update from cron for over 1 hour',
                };
            }
            return {
                effectiveState: 'idle',
                status: null,
                configured,
                staleError: null,
            };
        }

        let effectiveState = status.state || 'idle';
        let staleError = null;
        if (effectiveState === 'running' && status.pid && !isPidAlive(status.pid)) {
            effectiveState = 'error';
            staleError = 'Sync process terminated unexpectedly';
        }

        if (effectiveState === 'idle' && configured.length > 0 && monoSec >= this._graceUntilMonoSec) {
            const finishedSec = parseIsoUnixSec(status.finished_at);
            const startedSec = parseIsoUnixSec(status.started_at);
            let lastNewsSec = Math.max(finishedSec ?? 0, startedSec ?? 0);
            if (lastNewsSec <= 0)
                lastNewsSec = getFileMtimeSec(STATUS_PATH) ?? 0;

            if (lastNewsSec <= 0 || (realSec - lastNewsSec) > STALE_TIMEOUT_SEC) {
                effectiveState = 'error';
                staleError = 'No update from cron for over 1 hour';
            }
        }

        return {effectiveState, status, configured, staleError};
    }

    _formatPanelStatus(effectiveState, status) {
        if (effectiveState === 'error')
            return {text: 'Err', style: 'gdrive-led-label gdrive-led-label-error'};

        if (effectiveState !== 'running')
            return null;

        const folderMap = status?.folders && typeof status.folders === 'object' ? status.folders : {};
        let active = status?.current_folder ? folderMap[status.current_folder] : null;
        if (!active)
            active = Object.values(folderMap).find(info => info?.state === 'running') || null;

        let text = 'Sync...';
        if (active) {
            const done = Number(active.transfers || 0);
            const tot = Number(active.total_transfers || 0);
            const chk = Number(active.checks || 0);
            const totChk = Number(active.total_checks || 0);

            if (tot > 0)
                text = `Sync ${done}/${tot}`;
            else if (totChk > 0)
                text = `Check ${chk}/${totChk}`;
            else if (chk > 0)
                text = `Check ${chk}`;

            const speedStr = formatSpeedWithArrow(active);
            if (speedStr)
                text += ` ${speedStr}`;
        }

        return {text, style: 'gdrive-led-label gdrive-led-label-running'};
    }

    _refresh() {
        const {effectiveState, status, configured, staleError} = this._loadState();

        if (effectiveState === 'running')
            this._led.style_class = 'gdrive-led-dot gdrive-led-running';
        else if (effectiveState === 'error')
            this._led.style_class = 'gdrive-led-dot gdrive-led-error';
        else
            this._led.style_class = 'gdrive-led-dot gdrive-led-off';

        const panelStatus = this._formatPanelStatus(effectiveState, status);
        if (panelStatus) {
            this._panelLabel.text = panelStatus.text;
            this._panelLabel.style_class = panelStatus.style;
            this._panelLabel.show();
        } else {
            this._panelLabel.text = '';
            this._panelLabel.hide();
        }

        this._rebuildTooltip(effectiveState, status, configured, staleError);
    }

    _rebuildTooltip(effectiveState, status, configured, staleError) {
        this._tooltip.destroy_all_children();

        let titleText = 'GDrive Sync — Idle';
        if (effectiveState === 'running')
            titleText = 'GDrive Sync — Sync in progress';
        else if (effectiveState === 'error')
            titleText = 'GDrive Sync — Error';

        this._tooltip.add_child(new St.Label({
            text: titleText,
            style_class: 'gdrive-tooltip-title',
        }));

        const quotaSuffix = formatQuotaSuffix(status);
        const lastTime = formatTime(status?.finished_at || status?.started_at);
        if (effectiveState === 'running') {
            const started = formatTime(status?.started_at);
            this._tooltip.add_child(new St.Label({
                text: (started ? `Started at ${started}` : 'Running...') + quotaSuffix,
                style_class: 'gdrive-tooltip-sub',
            }));
        } else if (lastTime) {
            this._tooltip.add_child(new St.Label({
                text: `Last check: ${lastTime}${quotaSuffix}`,
                style_class: 'gdrive-tooltip-sub',
            }));
        } else {
            this._tooltip.add_child(new St.Label({
                text: `No sync run yet${quotaSuffix}`,
                style_class: 'gdrive-tooltip-sub',
            }));
        }

        const topError = staleError || (effectiveState === 'error' ? status?.last_error : null);
        if (topError) {
            const errLabel = new St.Label({
                text: topError,
                style_class: 'gdrive-tooltip-error',
            });
            errLabel.clutter_text.line_wrap = true;
            this._tooltip.add_child(errLabel);
        }

        this._tooltip.add_child(new St.Widget({
            style_class: 'gdrive-tooltip-sep',
            x_expand: true,
        }));

        const folderMap = status?.folders && typeof status.folders === 'object' ? status.folders : {};
        const orderedKeys = [...configured];
        for (const k of Object.keys(folderMap)) {
            if (!orderedKeys.includes(k))
                orderedKeys.push(k);
        }

        if (orderedKeys.length === 0) {
            this._tooltip.add_child(new St.Label({
                text: 'No folders configured in folders.conf',
                style_class: 'gdrive-tooltip-row gdrive-row-pending',
            }));
            return;
        }

        for (const key of orderedKeys) {
            const info = folderMap[key];
            let lineText = '';
            let detailText = null;
            let detailClass = 'gdrive-tooltip-detail';
            let rowClass = 'gdrive-tooltip-row gdrive-row-pending';

            if (!info) {
                lineText = `○ ${key} — awaiting initialization`;
            } else if (info.state === 'running') {
                const rem = Number(info.remaining || 0);
                const done = Number(info.transfers || 0);
                const tot = Number(info.total_transfers || 0);
                const chk = Number(info.checks || 0);
                const totChk = Number(info.total_checks || 0);
                const bytesDone = Number(info.bytes || 0);
                const totalBytes = Number(info.total_bytes || 0);

                if (tot > 0)
                    lineText = `● ${key} — ${done}/${tot} files (${rem} left)`;
                else if (totChk > 0)
                    lineText = `● ${key} — scanning ${chk}/${totChk} files`;
                else
                    lineText = `● ${key} — scanning (${chk} checked)`;

                const parts = [];
                const speedStr = formatSpeedWithArrow(info);
                if (speedStr)
                    parts.push(speedStr);
                if (totalBytes > 0)
                    parts.push(`${formatBytes(bytesDone)} / ${formatBytes(totalBytes)}`);
                else if (bytesDone > 0)
                    parts.push(formatBytes(bytesDone));
                const etaStr = formatEta(info.eta);
                if (etaStr)
                    parts.push(`ETA ${etaStr}`);
                detailText = parts.length > 0 ? parts.join(' · ') : 'Preparing...';

                rowClass = 'gdrive-tooltip-row gdrive-row-running';
            } else if (info.state === 'error') {
                const rem = Number(info.remaining || 0);
                const bytesDone = Number(info.bytes || 0);
                const totalBytes = Number(info.total_bytes || 0);
                const metaParts = [];
                if (rem > 0)
                    metaParts.push(`${rem} left`);
                if (totalBytes > 0)
                    metaParts.push(`${formatBytes(bytesDone)}/${formatBytes(totalBytes)}`);
                const metaStr = metaParts.length > 0 ? ` (${metaParts.join(', ')})` : '';
                lineText = `✗ ${key} — ERROR${metaStr}`;
                if (info.last_error) {
                    detailText = info.last_error;
                    detailClass = 'gdrive-tooltip-detail-error';
                }
                rowClass = 'gdrive-tooltip-row gdrive-row-error';
            } else if (info.state === 'pending') {
                lineText = `○ ${key} — queued`;
                rowClass = 'gdrive-tooltip-row gdrive-row-pending';
            } else if (info.state === 'ok') {
                const done = Number(info.transfers || 0);
                const chk = Number(info.checks || 0);
                const bytesDone = Number(info.bytes || 0);
                const t = formatTime(info.last_sync);
                const timePart = t ? ` · ${t}` : '';

                if (done > 0 || bytesDone > 0) {
                    const bytesPart = bytesDone > 0 ? ` (${formatBytes(bytesDone)})` : '';
                    lineText = `✓ ${key} — ${done} ${done === 1 ? 'file' : 'files'} transferred${bytesPart}${timePart}`;
                } else {
                    const chkPart = chk > 0 ? ` (${chk} checked)` : '';
                    lineText = `✓ ${key} — up to date${chkPart}${timePart}`;
                }
                rowClass = 'gdrive-tooltip-row gdrive-row-ok';
            } else {
                lineText = `○ ${key} — ${info.state}`;
            }

            const rowLabel = new St.Label({
                text: lineText,
                style_class: rowClass,
            });
            rowLabel.clutter_text.line_wrap = true;
            this._tooltip.add_child(rowLabel);

            if (detailText) {
                const detailLabel = new St.Label({
                    text: detailText,
                    style_class: detailClass,
                });
                detailLabel.clutter_text.line_wrap = true;
                this._tooltip.add_child(detailLabel);
            }
        }
    }

    _showTooltip() {
        this._positionTooltip();
        this._tooltip.show();
    }

    _positionTooltip() {
        const [ledX] = this._led.get_transformed_position();
        const [ledW] = this._led.get_transformed_size();
        const monitor = Main.layoutManager.findMonitorForActor(this);
        const panelHeight = Math.round(Main.panel.height || 32);

        let x = Math.round(ledX + ledW / 2 - TOOLTIP_WIDTH / 2);
        const y = Math.round((monitor ? monitor.y : 0) + panelHeight + 6);

        if (monitor) {
            const margin = 8;
            const minX = monitor.x + margin;
            const maxX = monitor.x + monitor.width - TOOLTIP_WIDTH - margin;
            x = Math.max(minX, Math.min(x, maxX));
        }

        this._tooltip.set_position(x, y);
    }

    destroy() {
        if (this._hoverSignalId) {
            this.disconnect(this._hoverSignalId);
            this._hoverSignalId = 0;
        }
        if (this._dirMonitor) {
            if (this._monitorSignalId)
                this._dirMonitor.disconnect(this._monitorSignalId);
            this._dirMonitor.cancel();
            this._dirMonitor = null;
            this._monitorSignalId = 0;
        }
        if (this._timerId) {
            GLib.Source.remove(this._timerId);
            this._timerId = 0;
        }
        if (this._tooltip) {
            this._tooltip.destroy();
            this._tooltip = null;
        }
        super.destroy();
    }
});

export default class GDriveSyncLedExtension extends Extension {
    enable() {
        this._indicator = new GDriveSyncLed();
        Main.panel.addToStatusArea(this.uuid, this._indicator);
    }

    disable() {
        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
    }
}
