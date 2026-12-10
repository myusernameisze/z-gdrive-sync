#!/usr/bin/env gjs -m
// Generate 2x Retina documentation renders for z-gdrive-sync GNOME Shell widget.
// Run from repo root: gjs -m scripts/generate_renders.mjs

import Cairo from 'cairo';
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import Pango from 'gi://Pango';
import PangoCairo from 'gi://PangoCairo';

const SCALE = 2;
const FONT_FAMILY = 'Ubuntu Sans';
const TOOLTIP_W = 360;

// ---------------------------------------------------------------------------
// Color & Geometry Helpers
// ---------------------------------------------------------------------------

function parseCssColor(css, alphaOverride = null) {
    const s = String(css).trim();
    if (s.startsWith('#')) {
        const hex = s.slice(1);
        const r = parseInt(hex.slice(0, 2), 16) / 255;
        const g = parseInt(hex.slice(2, 4), 16) / 255;
        const b = parseInt(hex.slice(4, 6), 16) / 255;
        const a = hex.length === 8 ? parseInt(hex.slice(6, 8), 16) / 255 : 1.0;
        return [r, g, b, alphaOverride !== null ? alphaOverride : a];
    }
    const m = s.match(/^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)$/i);
    if (m) {
        const r = Number(m[1]) / 255;
        const g = Number(m[2]) / 255;
        const b = Number(m[3]) / 255;
        const a = m[4] !== undefined ? Number(m[4]) : 1.0;
        return [r, g, b, alphaOverride !== null ? alphaOverride : a];
    }
    throw new Error(`Unsupported color: ${css}`);
}

function setColor(cr, css, alphaOverride = null) {
    const [r, g, b, a] = parseCssColor(css, alphaOverride);
    cr.setSourceRGBA(r, g, b, a);
}

function roundedRectPath(cr, x, y, w, h, radius) {
    const r = Math.max(0, Math.min(radius, w / 2, h / 2));
    cr.newSubPath();
    cr.arc(x + w - r, y + r, r, -Math.PI / 2, 0);
    cr.arc(x + w - r, y + h - r, r, 0, Math.PI / 2);
    cr.arc(x + r, y + h - r, r, Math.PI / 2, Math.PI);
    cr.arc(x + r, y + r, r, Math.PI, (3 * Math.PI) / 2);
    cr.closePath();
}

function fillStrokeRoundedRect(cr, x, y, w, h, radius, fillCss, borderCss = null, lineWidth = 1) {
    cr.save();
    if (fillCss) {
        roundedRectPath(cr, x, y, w, h, radius);
        setColor(cr, fillCss);
        cr.fill();
    }
    if (borderCss && lineWidth > 0) {
        const inset = lineWidth / 2;
        roundedRectPath(cr, x + inset, y + inset, w - lineWidth, h - lineWidth, Math.max(0, radius - inset));
        setColor(cr, borderCss);
        cr.setLineWidth(lineWidth);
        cr.stroke();
    }
    cr.restore();
}

function drawDropShadow(cr, x, y, w, h, radius) {
    const passes = [
        { dx: 0, dy: 12, spread: 14, alpha: 0.22 },
        { dx: 0, dy: 6, spread: 8, alpha: 0.24 },
        { dx: 0, dy: 2, spread: 3, alpha: 0.20 },
    ];
    for (const p of passes) {
        cr.save();
        roundedRectPath(
            cr,
            x - p.spread / 2 + p.dx,
            y - p.spread / 2 + p.dy,
            w + p.spread,
            h + p.spread,
            radius + p.spread / 2
        );
        cr.setSourceRGBA(0, 0, 0, p.alpha);
        cr.fill();
        cr.restore();
    }
}

function makeFontDesc(family, sizePx, weight = 400) {
    const desc = new Pango.FontDescription();
    desc.set_family(family);
    desc.set_absolute_size(sizePx * Pango.SCALE);
    if (weight >= 700)
        desc.set_weight(Pango.Weight.BOLD);
    else if (weight >= 600)
        desc.set_weight(Pango.Weight.SEMIBOLD);
    else if (weight >= 500)
        desc.set_weight(Pango.Weight.MEDIUM);
    else
        desc.set_weight(Pango.Weight.NORMAL);
    return desc;
}

function createTextLayout(cr, text, opts = {}) {
    const {
        fontFamily = FONT_FAMILY,
        sizePx = 12,
        weight = 400,
        tnum = false,
        maxWidth = -1,
        wrap = false,
        ellipsize = Pango.EllipsizeMode.NONE,
        align = Pango.Alignment.LEFT,
    } = opts;

    const layout = PangoCairo.create_layout(cr);
    layout.set_font_description(makeFontDesc(fontFamily, sizePx, weight));
    if (tnum) {
        const attrs = new Pango.AttrList();
        attrs.insert(Pango.attr_font_features_new('tnum'));
        layout.set_attributes(attrs);
    }
    if (maxWidth > 0) {
        layout.set_width(Math.round(maxWidth * Pango.SCALE));
        if (wrap)
            layout.set_wrap(Pango.WrapMode.WORD_CHAR);
        else
            layout.set_ellipsize(ellipsize);
    }
    layout.set_alignment(align);
    layout.set_text(String(text), -1);
    const [, log] = layout.get_extents();
    const width = log.width / Pango.SCALE;
    const height = log.height / Pango.SCALE;

    if (maxWidth > 0 && !wrap && ellipsize === Pango.EllipsizeMode.NONE && width > maxWidth + 0.5) {
        throw new Error(`Text overflow (${width.toFixed(1)}px > ${maxWidth}px): "${text}"`);
    }

    return { layout, width, height };
}

function measureText(cr, text, opts = {}) {
    const { width, height } = createTextLayout(cr, text, opts);
    return { width, height };
}

function drawText(cr, text, x, y, colorCss, opts = {}) {
    const { hAlign = 'left', vAlign = 'top', ...layoutOpts } = opts;
    const { layout, width, height } = createTextLayout(cr, text, layoutOpts);

    let dx = x;
    if (hAlign === 'center')
        dx = x - width / 2;
    else if (hAlign === 'right')
        dx = x - width;

    let dy = y;
    if (vAlign === 'middle')
        dy = y - height / 2;
    else if (vAlign === 'bottom')
        dy = y - height;

    cr.save();
    setColor(cr, colorCss);
    cr.moveTo(dx, dy);
    PangoCairo.show_layout(cr, layout);
    cr.restore();
    return { width, height };
}

function drawStudioBackdrop(cr, w, h) {
    const pat = new Cairo.LinearGradient(0, 0, w, h);
    pat.addColorStopRGB(0, 0x16 / 255, 0x13 / 255, 0x1d / 255);
    pat.addColorStopRGB(0.55, 0x1a / 255, 0x15 / 255, 0x23 / 255);
    pat.addColorStopRGB(1, 0x1f / 255, 0x19 / 255, 0x28 / 255);
    cr.save();
    cr.setSource(pat);
    cr.rectangle(0, 0, w, h);
    cr.fill();

    const rad = new Cairo.RadialGradient(w * 0.25, h * 0.2, 20, w * 0.25, h * 0.2, Math.max(w, h) * 0.75);
    rad.addColorStopRGBA(0, 0xe9 / 255, 0x54 / 255, 0x20 / 255, 0.06);
    rad.addColorStopRGBA(0.5, 0x77 / 255, 0x29 / 255, 0x53 / 255, 0.05);
    rad.addColorStopRGBA(1, 0, 0, 0, 0);
    cr.setSource(rad);
    cr.rectangle(0, 0, w, h);
    cr.fill();
    cr.restore();
}

function drawSystemTrayIcons(cr, trayX, trayY) {
    cr.save();
    setColor(cr, '#f7f7f7', 0.90);
    cr.setLineWidth(1.4);
    cr.setLineCap(Cairo.LineCap.ROUND);
    cr.setLineJoin(Cairo.LineJoin.ROUND);

    // Wi-Fi arcs
    const wx = trayX + 8;
    const wy = trayY + 4;
    cr.arc(wx, wy, 1.3, 0, Math.PI * 2);
    cr.fill();
    cr.newPath();
    cr.arc(wx, wy, 4.5, -Math.PI * 0.78, -Math.PI * 0.22);
    cr.stroke();
    cr.newPath();
    cr.arc(wx, wy, 8.2, -Math.PI * 0.78, -Math.PI * 0.22);
    cr.stroke();

    // Speaker + wave
    const sx = trayX + 27;
    cr.moveTo(sx, trayY - 2);
    cr.lineTo(sx + 3, trayY - 2);
    cr.lineTo(sx + 6.5, trayY - 5);
    cr.lineTo(sx + 6.5, trayY + 5);
    cr.lineTo(sx + 3, trayY + 2);
    cr.lineTo(sx, trayY + 2);
    cr.closePath();
    cr.fill();
    cr.newPath();
    cr.arc(sx + 7.5, trayY, 3.2, -Math.PI * 0.35, Math.PI * 0.35);
    cr.stroke();

    // Power icon
    const pwx = trayX + 52;
    cr.newPath();
    cr.arc(pwx, trayY + 0.5, 5.2, -Math.PI * 0.28, Math.PI * 1.28);
    cr.stroke();
    cr.moveTo(pwx, trayY - 5.5);
    cr.lineTo(pwx, trayY + 0.5);
    cr.stroke();
    cr.restore();
}

function drawLedDot(cr, cx, cy, state) {
    const r = 5;
    cr.save();
    if (state === 'running') {
        // Outer glow matching CSS box-shadow: 0 0 6px rgba(46, 194, 126, 0.9)
        const glow = new Cairo.RadialGradient(cx, cy, 3, cx, cy, 11);
        glow.addColorStopRGBA(0, 0x2e / 255, 0xc2 / 255, 0x7e / 255, 0.75);
        glow.addColorStopRGBA(1, 0x2e / 255, 0xc2 / 255, 0x7e / 255, 0.0);
        cr.setSource(glow);
        cr.arc(cx, cy, 11, 0, Math.PI * 2);
        cr.fill();

        cr.arc(cx, cy, r, 0, Math.PI * 2);
        setColor(cr, '#2ec27e');
        cr.fill();
        cr.arc(cx, cy, r - 0.5, 0, Math.PI * 2);
        setColor(cr, '#8ff0a4');
        cr.setLineWidth(1);
        cr.stroke();
    } else if (state === 'error') {
        const glow = new Cairo.RadialGradient(cx, cy, 3, cx, cy, 11);
        glow.addColorStopRGBA(0, 0xe0 / 255, 0x1b / 255, 0x24 / 255, 0.75);
        glow.addColorStopRGBA(1, 0xe0 / 255, 0x1b / 255, 0x24 / 255, 0.0);
        cr.setSource(glow);
        cr.arc(cx, cy, 11, 0, Math.PI * 2);
        cr.fill();

        cr.arc(cx, cy, r, 0, Math.PI * 2);
        setColor(cr, '#e01b24');
        cr.fill();
        cr.arc(cx, cy, r - 0.5, 0, Math.PI * 2);
        setColor(cr, '#ff7b63');
        cr.setLineWidth(1);
        cr.stroke();
    } else {
        cr.arc(cx, cy, r, 0, Math.PI * 2);
        setColor(cr, 'rgba(160, 160, 165, 0.32)');
        cr.fill();
        cr.arc(cx, cy, r - 0.5, 0, Math.PI * 2);
        setColor(cr, 'rgba(220, 220, 225, 0.5)');
        cr.setLineWidth(1);
        cr.stroke();
    }
    cr.restore();
}

function drawTopBarIndicator(cr, ledCx, barMidY, state, panelLabel) {
    drawLedDot(cr, ledCx, barMidY, state);
    if (panelLabel) {
        const color = state === 'error' ? '#ff7b63' : '#8ff0a4';
        drawText(cr, panelLabel, ledCx - 5 - 7, barMidY, color, {
            sizePx: 12,
            weight: 400,
            tnum: true,
            hAlign: 'right',
            vAlign: 'middle',
        });
    }
}

// ---------------------------------------------------------------------------
// Tooltip Renderer (exact match to stylesheet.css + extension.js)
// ---------------------------------------------------------------------------

function layoutTooltipSpec(cr, spec) {
    const padX = 14;
    const padY = 10;
    const innerW = TOOLTIP_W - padX * 2;
    const detailW = innerW - 14;

    const titleOpts = { sizePx: 13, weight: 700, maxWidth: innerW, wrap: true };
    const subOpts = { sizePx: 11, weight: 400, maxWidth: innerW, wrap: true };
    const errOpts = { sizePx: 11, weight: 400, maxWidth: innerW, wrap: true };
    const rowOpts = { sizePx: 12, weight: 400, tnum: true, maxWidth: innerW, wrap: true };
    const detailOpts = { sizePx: 11, weight: 400, tnum: true, maxWidth: detailW, wrap: true };

    const items = [];
    let y = padY;

    const titleM = measureText(cr, spec.title, titleOpts);
    items.push({ type: 'text', text: spec.title, x: padX, y, color: '#f6f5f4', opts: titleOpts });
    y += titleM.height + 3;

    const subM = measureText(cr, spec.subtitle, subOpts);
    items.push({ type: 'text', text: spec.subtitle, x: padX, y, color: '#b8b8c0', opts: subOpts });
    y += subM.height + 6;

    if (spec.topError) {
        const errM = measureText(cr, spec.topError, errOpts);
        items.push({ type: 'text', text: spec.topError, x: padX, y, color: '#ff7b63', opts: errOpts });
        y += errM.height + 6;
    }

    y += 6; // sep margin-top
    items.push({ type: 'sep', x: padX, y, w: innerW });
    y += 1 + 6; // sep height + margin-bottom

    const rowColorMap = {
        running: '#8ff0a4',
        error: '#ff7b63',
        ok: '#e8e8ec',
        pending: '#a8a8b2',
    };

    for (const row of spec.rows) {
        y += 2; // padding-top
        const rm = measureText(cr, row.text, rowOpts);
        items.push({
            type: 'text',
            text: row.text,
            x: padX,
            y,
            color: rowColorMap[row.state] || '#e8e8ec',
            opts: rowOpts,
        });
        y += rm.height + 2; // padding-bottom

        if (row.detail) {
            const dm = measureText(cr, row.detail, detailOpts);
            items.push({
                type: 'text',
                text: row.detail,
                x: padX + 14,
                y,
                color: row.detailError ? '#ff9a85' : '#b8b8c0',
                opts: detailOpts,
            });
            y += dm.height + 4; // padding-bottom
        }
    }

    const totalH = Math.ceil(y + padY);
    return { items, totalH };
}

function drawTooltip(cr, x, y, spec) {
    const { items, totalH } = layoutTooltipSpec(cr, spec);
    drawDropShadow(cr, x, y, TOOLTIP_W, totalH, 10);
    fillStrokeRoundedRect(cr, x, y, TOOLTIP_W, totalH, 10, 'rgba(28, 28, 32, 0.96)', 'rgba(255, 255, 255, 0.14)', 1);

    for (const it of items) {
        if (it.type === 'sep') {
            cr.save();
            setColor(cr, 'rgba(255, 255, 255, 0.12)');
            cr.rectangle(x + it.x, y + it.y, it.w, 1);
            cr.fill();
            cr.restore();
        } else {
            drawText(cr, it.text, x + it.x, y + it.y, it.color, it.opts);
        }
    }
    return totalH;
}

// ---------------------------------------------------------------------------
// Surface Creation & PNG Export
// ---------------------------------------------------------------------------

function createRetinaSurface(logicalW, logicalH) {
    const surf = new Cairo.ImageSurface(Cairo.Format.ARGB32, logicalW * SCALE, logicalH * SCALE);
    const cr = new Cairo.Context(surf);
    cr.scale(SCALE, SCALE);
    cr.setAntialias(Cairo.Antialias.BEST);
    return { surf, cr };
}

function savePng(surf, outPath) {
    const dir = GLib.path_get_dirname(outPath);
    GLib.mkdir_with_parents(dir, 0o755);
    surf.flush();
    surf.writeToPNG(outPath);
    const file = Gio.File.new_for_path(outPath);
    const info = file.query_info('standard::size', Gio.FileQueryInfoFlags.NONE, null);
    const bytes = info.get_size();
    print(`Wrote ${outPath} (${surf.getWidth()}x${surf.getHeight()}, ${(bytes / 1024).toFixed(1)} KiB)`);
}

// ---------------------------------------------------------------------------
// Render 1: Hero Top Bar + Floating Hover Tooltip
// ---------------------------------------------------------------------------

function renderHero(outDir) {
    const W = 760;
    const H = 390;
    const barH = 32;
    const { surf, cr } = createRetinaSurface(W, H);

    drawStudioBackdrop(cr, W, H);

    // Subtle simulated desktop window glow in background
    fillStrokeRoundedRect(cr, 28, 56, 460, 290, 12, 'rgba(255, 255, 255, 0.025)', 'rgba(255, 255, 255, 0.05)', 1);

    // GNOME Shell top bar
    cr.save();
    setColor(cr, '#131313');
    cr.rectangle(0, 0, W, barH);
    cr.fill();
    setColor(cr, 'rgba(255, 255, 255, 0.08)');
    cr.rectangle(0, barH - 1, W, 1);
    cr.fill();
    cr.restore();

    // Left: Activities pill
    fillStrokeRoundedRect(cr, 14, 13, 22, 6, 3, '#f7f7f7', null, 0);
    fillStrokeRoundedRect(cr, 42, 13, 6, 6, 3, 'rgba(247, 247, 247, 0.40)', null, 0);

    // Center: Date & time
    drawText(cr, 'Thu Dec 10   14:30', W / 2 - 40, barH / 2, '#f7f7f7', {
        sizePx: 13,
        weight: 500,
        hAlign: 'center',
        vAlign: 'middle',
    });

    // Right: System tray & z-gdrive-sync LED indicator
    const trayX = W - 76;
    drawSystemTrayIcons(cr, trayX, barH / 2);

    const ledCx = trayX - 18;
    const panelText = 'Sync 3/8 ↑ 18.4 MB/s';
    const textW = measureText(cr, panelText, { sizePx: 12, tnum: true }).width;
    const boxW = Math.ceil(textW) + 32;
    const boxX = ledCx + 11 - boxW;
    // Hover pill highlight around panel indicator
    fillStrokeRoundedRect(cr, boxX, 3, boxW, 26, 13, 'rgba(255, 255, 255, 0.11)', 'rgba(255, 255, 255, 0.08)', 1);

    drawTopBarIndicator(cr, ledCx, barH / 2, 'running', panelText);

    // Tooltip aligned under LED dot, clamped inside canvas with 12px margin
    const tooltipX = Math.min(W - TOOLTIP_W - 14, Math.max(14, Math.round(ledCx - TOOLTIP_W / 2)));
    const tooltipY = barH + 8;

    drawTooltip(cr, tooltipX, tooltipY, {
        title: 'GDrive Sync — Sincronizzazione in corso',
        subtitle: 'Avviato alle 14:30',
        rows: [
            { state: 'ok', text: '✓ Archive — 0 da sincronizzare · 14:30' },
            { state: 'ok', text: '✓ Documents — 2 file trasferiti (1.4 MB) · 14:30' },
            { state: 'ok', text: '✓ Pictures — 0 da sincronizzare · 14:30' },
            {
                state: 'running',
                text: '● Projects — 3/8 file (5 rimanenti)',
                detail: '↑ 18.4 MB/s · 42.6 MB / 118.0 MB · ETA 4s',
            },
            { state: 'pending', text: '○ Videos — in coda' },
        ],
    });

    savePng(surf, `${outDir}/hero-topbar-widget.png`);
}

// ---------------------------------------------------------------------------
// Render 2: 3 States Comparison (Idle / Scanning / Error)
// ---------------------------------------------------------------------------

function renderStates(outDir) {
    const W = 1200;
    const H = 410;
    const { surf, cr } = createRetinaSurface(W, H);

    drawStudioBackdrop(cr, W, H);

    const colW = TOOLTIP_W; // 360
    const gap = 36;
    const totalColsW = colW * 3 + gap * 2; // 1152
    const startX = (W - totalColsW) / 2; // 24

    const columns = [
        {
            caption: '1. Inattivo / Skip < 1s (LED spento)',
            state: 'idle',
            panelLabel: null,
            tooltip: {
                title: 'GDrive Sync — Inattivo',
                subtitle: 'Ultimo giro: 14:30',
                rows: [
                    { state: 'ok', text: '✓ Archive — 0 da sincronizzare · 14:30' },
                    { state: 'ok', text: '✓ Documents — 0 da sincronizzare · 14:30' },
                    { state: 'ok', text: '✓ Pictures — 0 da sincronizzare · 14:30' },
                    { state: 'ok', text: '✓ Projects — 0 da sincronizzare · 14:30' },
                    { state: 'ok', text: '✓ Videos — 0 da sincronizzare · 14:30' },
                ],
            },
        },
        {
            caption: '2. Scansione in corso (LED verde)',
            state: 'running',
            panelLabel: 'Check 284/712',
            tooltip: {
                title: 'GDrive Sync — Sincronizzazione in corso',
                subtitle: 'Avviato alle 14:30',
                rows: [
                    { state: 'ok', text: '✓ Archive — 0 da sincronizzare · 14:30' },
                    { state: 'ok', text: '✓ Documents — 0 da sincronizzare · 14:30' },
                    {
                        state: 'running',
                        text: '● Projects — scansione 284/712 file',
                        detail: 'In preparazione...',
                    },
                    { state: 'pending', text: '○ Videos — in coda' },
                ],
            },
        },
        {
            caption: '3. Errore / Protezione (LED rosso)',
            state: 'error',
            panelLabel: 'Err',
            tooltip: {
                title: 'GDrive Sync — Errore',
                subtitle: 'Ultimo giro: 14:00',
                topError: 'Projects: Bisync aborted (max-delete threshold exceeded)',
                rows: [
                    { state: 'ok', text: '✓ Archive — 0 da sincronizzare · 14:00' },
                    {
                        state: 'error',
                        text: '✗ Projects — ERRORE',
                        detail: 'Bisync aborted (max-delete threshold exceeded)',
                        detailError: true,
                    },
                ],
            },
        },
    ];

    const captionY = 20;
    const barY = 48;
    const barH = 34;
    const tooltipY = barY + barH + 10;

    for (let i = 0; i < columns.length; i++) {
        const col = columns[i];
        const cx = startX + i * (colW + gap);

        drawText(cr, col.caption, cx, captionY, 'rgba(247, 247, 247, 0.72)', {
            sizePx: 12,
            weight: 600,
        });

        // Cropped right-hand GNOME Shell top bar segment
        fillStrokeRoundedRect(cr, cx, barY, colW, barH, 10, '#131313', 'rgba(255, 255, 255, 0.10)', 1);
        const trayX = cx + colW - 72;
        drawSystemTrayIcons(cr, trayX, barY + barH / 2);

        const ledCx = trayX - 18;
        if (col.panelLabel) {
            const tw = measureText(cr, col.panelLabel, { sizePx: 12, tnum: true }).width;
            const bx = ledCx + 11 - (Math.ceil(tw) + 32);
            fillStrokeRoundedRect(cr, bx, barY + 4, Math.ceil(tw) + 32, 26, 13, 'rgba(255, 255, 255, 0.09)', 'rgba(255, 255, 255, 0.07)', 1);
        } else {
            fillStrokeRoundedRect(cr, ledCx - 13, barY + 4, 26, 26, 13, 'rgba(255, 255, 255, 0.09)', 'rgba(255, 255, 255, 0.07)', 1);
        }
        drawTopBarIndicator(cr, ledCx, barY + barH / 2, col.state, col.panelLabel);

        const th = drawTooltip(cr, cx, tooltipY, col.tooltip);
        if (tooltipY + th > H - 12) {
            throw new Error(`Tooltip in column ${i + 1} overflows canvas bottom (${tooltipY + th} > ${H - 12})`);
        }
    }

    savePng(surf, `${outDir}/widget-states.png`);
}

function main() {
    const outDir = 'docs/images';
    renderHero(outDir);
    renderStates(outDir);
}

main();
