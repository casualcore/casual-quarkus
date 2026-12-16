#!/usr/bin/env python3
# Copyright (c) 2026, The casual project. All rights reserved.
#
# This software is licensed under the MIT license, https://opensource.org/licenses/MIT
"""Generates a self-contained HTML report with inline SVG charts from a chaos soak metrics.json file."""

from __future__ import annotations

import html
import json
import sys
from pathlib import Path
from typing import Any

APP_ORDER = ("front", "node1", "node2", "db1", "db2")
APP_COLORS = {
    "front": "#38bdf8",
    "node1": "#34d399",
    "node2": "#fbbf24",
    "db1": "#a78bfa",
    "db2": "#fb7185",
}
NMT_CATEGORY_COLORS = [
    ("Java Heap", "#38bdf8"),
    ("GC", "#a78bfa"),
    ("Code", "#34d399"),
    ("Class", "#fbbf24"),
    ("Thread", "#fb7185"),
    ("Other", "#94a3b8"),
]


REPORT_CSS = """
  :root {
    --bg: #0b1120;
    --panel: #131c31;
    --border: #253352;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --pass: #22c55e;
    --fail: #ef4444;
    --warn: #f59e0b;
    --accent: #38bdf8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 24px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }
  .container { max-width: 1320px; margin: 0 auto; }
  header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 16px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 20px 24px;
    margin-bottom: 20px;
  }
  h1 { margin: 0 0 6px 0; font-size: 1.45rem; }
  h2 { margin: 28px 0 12px 0; font-size: 1.1rem; color: #f8fafc; }
  .meta { color: var(--muted); font-size: 0.9rem; }
  .pill {
    display: inline-block;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 700;
    letter-spacing: 0.04em;
  }
  .pill.big { font-size: 1rem; padding: 8px 18px; }
  .pill.pass { background: rgba(34, 197, 94, 0.18); color: #4ade80; border: 1px solid rgba(34, 197, 94, 0.45); }
  .pill.fail { background: rgba(239, 68, 68, 0.18); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.45); }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 12px;
    margin-bottom: 20px;
  }
  .kpi {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }
  .kpi-label { font-size: 0.78rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
  .kpi-value { font-size: 1.35rem; font-weight: 700; margin-top: 4px; }
  .gates-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(290px, 1fr));
    gap: 12px;
    margin-bottom: 20px;
  }
  .gate-card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-left: 4px solid var(--pass);
    border-radius: 10px;
    padding: 12px 14px;
  }
  .gate-card.fail { border-left-color: var(--fail); }
  .gate-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .gate-name { font-weight: 600; font-size: 0.92rem; }
  .gate-detail { color: var(--muted); font-size: 0.83rem; margin-top: 6px; word-break: break-word; }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px 18px;
    margin-bottom: 18px;
    overflow-x: auto;
  }
  .charts-two-col {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(520px, 1fr));
    gap: 16px;
  }
  .chart-svg { width: 100%; height: auto; display: block; }
  .chart-title { fill: #f1f5f9; font-size: 13px; font-weight: 600; }
  .chart-subtitle { fill: #94a3b8; font-size: 11px; }
  .axis-label { fill: #94a3b8; font-size: 11px; }
  .mono-label { fill: #cbd5e1; font-size: 11px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .bar-value { fill: #e2e8f0; font-size: 10.5px; }
  .legend-label { fill: #cbd5e1; font-size: 11px; }
  .gridline { stroke: #253352; stroke-width: 1; }
  .gridline-v { stroke: #1d2942; stroke-width: 1; }
  .restart-marker { stroke: #f59e0b; stroke-width: 1.5; stroke-dasharray: 4 3; opacity: 0.8; }
  table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.04em; }
  tr:last-child td { border-bottom: none; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.82rem; }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 7px; }
  .tag-restart {
    margin-left: 6px;
    font-size: 0.72rem;
    padding: 1px 6px;
    border-radius: 6px;
    background: rgba(245, 158, 11, 0.2);
    color: #fbbf24;
  }
  .muted { color: var(--muted); font-size: 0.8rem; }
  .text-fail { color: #f87171; font-weight: 700; }
  .text-warn { color: #fbbf24; font-weight: 700; }
  .tab-bar { display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; }
  .tab-btn {
    background: #1e293b;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 6px 14px;
    cursor: pointer;
    font-weight: 600;
    font-size: 0.85rem;
  }
  .tab-btn.active { background: var(--accent); color: #0b1120; border-color: var(--accent); }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }
  pre {
    margin: 0;
    padding: 12px;
    background: #0b1120;
    border: 1px solid var(--border);
    border-radius: 8px;
    font-size: 0.82rem;
    overflow-x: auto;
    color: #cbd5e1;
  }
  .empty-chart { color: var(--muted); padding: 20px; text-align: center; }
"""


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _fmt_mib(num_bytes: int | float | None) -> str:
    if num_bytes is None:
        return "n/a"
    return f"{num_bytes / (1024 * 1024):.1f} MiB"


def _short_class_name(cls_name: str) -> str:
    if cls_name.startswith("["):
        return cls_name
    parts = cls_name.split(".")
    if len(parts) <= 2:
        return cls_name
    return ".".join(p[0] for p in parts[:-2]) + "." + ".".join(parts[-2:])


def _svg_line_chart(
    title: str,
    y_label: str,
    series: dict[str, list[tuple[float, float]]],
    restart_times_s: list[tuple[float, str]],
    unit: str = "",
    width: int = 860,
    height: int = 280,
) -> str:
    pad_l, pad_r, pad_t, pad_b = 64, 24, 34, 42
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    all_points = [pt for pts in series.values() for pt in pts]
    if not all_points:
        return f'<div class="empty-chart">No samples recorded for {_esc(title)}.</div>'

    max_x = max(max(pt[0] for pt in all_points), 1.0)
    max_y = max(max(pt[1] for pt in all_points), 1.0) * 1.12

    def sx(x: float) -> float:
        return pad_l + (x / max_x) * plot_w

    def sy(y: float) -> float:
        return pad_t + plot_h - (y / max_y) * plot_h

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="{_esc(title)}">',
        f'<text x="{pad_l}" y="20" class="chart-title">{_esc(title)}</text>',
        f'<text x="{pad_l + plot_w}" y="20" text-anchor="end" class="chart-subtitle">{_esc(y_label)}</text>',
    ]

    # Horizontal gridlines
    for i in range(5):
        val = (max_y * i) / 4.0
        y = sy(val)
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + plot_w}" y2="{y:.1f}" class="gridline"/>')
        lbl = f"{val:.0f}" if max_y >= 20 else f"{val:.1f}"
        parts.append(f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" class="axis-label">{lbl}</text>')

    # X axis ticks
    for i in range(5):
        xv = (max_x * i) / 4.0
        x = sx(xv)
        parts.append(f'<line x1="{x:.1f}" y1="{pad_t}" x2="{x:.1f}" y2="{pad_t + plot_h}" class="gridline-v"/>')
        parts.append(
            f'<text x="{x:.1f}" y="{pad_t + plot_h + 16}" text-anchor="middle" class="axis-label">{xv:.0f}s</text>'
        )

    # Chaos restart vertical markers
    for rx, label in restart_times_s:
        if 0 <= rx <= max_x:
            x = sx(rx)
            parts.append(
                f'<line x1="{x:.1f}" y1="{pad_t}" x2="{x:.1f}" y2="{pad_t + plot_h}" '
                f'class="restart-marker"><title>Chaos restart @ {rx:.0f}s: {_esc(label)}</title></line>'
            )

    # Series lines and point tooltips
    for app in APP_ORDER:
        pts = series.get(app, [])
        if not pts:
            continue
        color = APP_COLORS.get(app, "#cbd5e1")
        coords = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in pts)
        parts.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2.2" points="{coords}"/>'
        )
        for x, y in pts:
            parts.append(
                f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="3.2" fill="{color}">'
                f"<title>{_esc(app)} @ {x:.1f}s: {y:.1f}{_esc(unit)}</title></circle>"
            )

    # Legend
    lx = pad_l
    ly = height - 8
    for app in APP_ORDER:
        if not series.get(app):
            continue
        color = APP_COLORS.get(app, "#cbd5e1")
        parts.append(f'<rect x="{lx}" y="{ly - 9}" width="10" height="10" rx="2" fill="{color}"/>')
        parts.append(f'<text x="{lx + 14}" y="{ly}" class="legend-label">{_esc(app)}</text>')
        lx += 74
    if restart_times_s:
        parts.append(
            f'<line x1="{lx}" y1="{ly - 4}" x2="{lx + 14}" y2="{ly - 4}" class="restart-marker"/>'
        )
        parts.append(f'<text x="{lx + 18}" y="{ly}" class="legend-label">chaos restart</text>')

    parts.append("</svg>")
    return "\n".join(parts)


def _svg_grouped_bars(
    title: str,
    y_label: str,
    groups: list[str],
    series: list[tuple[str, str, list[float]]],
    unit: str = "",
    width: int = 860,
    height: int = 270,
) -> str:
    pad_l, pad_r, pad_t, pad_b = 64, 24, 36, 48
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    all_vals = [v for _, _, vals in series for v in vals]
    if not groups or not all_vals:
        return f'<div class="empty-chart">No data recorded for {_esc(title)}.</div>'

    max_y = max(max(all_vals), 1.0) * 1.15
    n_groups = len(groups)
    n_series = len(series)
    group_w = plot_w / n_groups
    bar_w = min(36.0, (group_w * 0.72) / max(n_series, 1))
    group_inner_w = bar_w * n_series

    def sy(val: float) -> float:
        return pad_t + plot_h - (val / max_y) * plot_h

    parts = [
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="{_esc(title)}">',
        f'<text x="{pad_l}" y="20" class="chart-title">{_esc(title)}</text>',
        f'<text x="{pad_l + plot_w}" y="20" text-anchor="end" class="chart-subtitle">{_esc(y_label)}</text>',
    ]

    for i in range(5):
        val = (max_y * i) / 4.0
        y = sy(val)
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + plot_w}" y2="{y:.1f}" class="gridline"/>')
        lbl = f"{val:.0f}" if max_y >= 20 else f"{val:.1f}"
        parts.append(f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" class="axis-label">{lbl}</text>')

    for g_idx, g_name in enumerate(groups):
        g_center = pad_l + (g_idx + 0.5) * group_w
        start_x = g_center - group_inner_w / 2.0
        for s_idx, (s_name, color, vals) in enumerate(series):
            val = vals[g_idx] if g_idx < len(vals) else 0.0
            bx = start_x + s_idx * bar_w
            by = sy(val)
            bh = max(0.0, pad_t + plot_h - by)
            parts.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w - 2:.1f}" height="{bh:.1f}" rx="2" fill="{color}">'
                f"<title>{_esc(g_name)} ({_esc(s_name)}): {val:.1f}{_esc(unit)}</title></rect>"
            )
            if bar_w >= 20:
                val_lbl = f"{val:.1f}" if val < 100 else f"{val:.0f}"
                parts.append(
                    f'<text x="{bx + (bar_w - 2) / 2:.1f}" y="{by - 4:.1f}" '
                    f'text-anchor="middle" class="bar-value">{val_lbl}</text>'
                )
        parts.append(
            f'<text x="{g_center:.1f}" y="{pad_t + plot_h + 16}" text-anchor="middle" class="axis-label">{_esc(g_name)}</text>'
        )

    lx = pad_l
    ly = height - 8
    for s_name, color, _ in series:
        parts.append(f'<rect x="{lx}" y="{ly - 9}" width="10" height="10" rx="2" fill="{color}"/>')
        parts.append(f'<text x="{lx + 14}" y="{ly}" class="legend-label">{_esc(s_name)}</text>')
        lx += 110

    parts.append("</svg>")
    return "\n".join(parts)


def _svg_nmt_stacked_bars(nmt_by_app: dict[str, dict[str, Any]], width: int = 860) -> str:
    apps = [a for a in APP_ORDER if a in nmt_by_app and nmt_by_app[a]]
    if not apps:
        return '<div class="empty-chart">Native Memory Tracking data unavailable.</div>'

    row_h = 34
    pad_l, pad_r, pad_t, pad_b = 76, 96, 36, 36
    height = pad_t + len(apps) * row_h + pad_b
    plot_w = width - pad_l - pad_r

    bucketed: dict[str, dict[str, float]] = {}
    max_total = 1.0
    named_keys = {k for k, _ in NMT_CATEGORY_COLORS if k != "Other"}
    for app in apps:
        cats = nmt_by_app[app].get("categories_committed_bytes", {})
        row: dict[str, float] = {k: 0.0 for k, _ in NMT_CATEGORY_COLORS}
        for cname, cbytes in cats.items():
            mib = cbytes / (1024 * 1024)
            if cname in named_keys:
                row[cname] += mib
            else:
                row["Other"] += mib
        bucketed[app] = row
        max_total = max(max_total, sum(row.values()))

    parts = [
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="Native Memory Committed">',
        f'<text x="{pad_l}" y="20" class="chart-title">Native Memory Tracking (Committed MiB)</text>',
        f'<text x="{pad_l + plot_w}" y="20" text-anchor="end" class="chart-subtitle">jcmd VM.native_memory summary</text>',
    ]

    for idx, app in enumerate(apps):
        y = pad_t + idx * row_h
        parts.append(f'<text x="{pad_l - 10}" y="{y + 18}" text-anchor="end" class="axis-label">{_esc(app)}</text>')
        x = float(pad_l)
        total = sum(bucketed[app].values())
        for cname, color in NMT_CATEGORY_COLORS:
            val = bucketed[app][cname]
            if val <= 0.0:
                continue
            seg_w = (val / max_total) * plot_w
            parts.append(
                f'<rect x="{x:.1f}" y="{y + 4}" width="{max(seg_w, 1.0):.1f}" height="20" fill="{color}">'
                f"<title>{_esc(app)} - {_esc(cname)}: {val:.1f} MiB</title></rect>"
            )
            x += seg_w
        parts.append(
            f'<text x="{x + 8:.1f}" y="{y + 18}" class="bar-value">{total:.1f} MiB</text>'
        )

    lx = pad_l
    ly = height - 8
    for cname, color in NMT_CATEGORY_COLORS:
        parts.append(f'<rect x="{lx}" y="{ly - 9}" width="10" height="10" rx="2" fill="{color}"/>')
        parts.append(f'<text x="{lx + 14}" y="{ly}" class="legend-label">{_esc(cname)}</text>')
        lx += 96

    parts.append("</svg>")
    return "\n".join(parts)


def _svg_class_histogram(app: str, top_classes: list[dict[str, Any]], width: int = 860) -> str:
    if not top_classes:
        return f'<div class="empty-chart">No class histogram captured for {_esc(app)}.</div>'

    row_h = 24
    pad_l, pad_r, pad_t, pad_b = 270, 120, 32, 16
    height = pad_t + len(top_classes) * row_h + pad_b
    plot_w = width - pad_l - pad_r
    max_bytes = max(max(c["bytes_used"] for c in top_classes), 1)
    color = APP_COLORS.get(app, "#38bdf8")

    parts = [
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="Top live classes for {_esc(app)}">',
        f'<text x="12" y="20" class="chart-title">Top {len(top_classes)} Live Classes by Heap Bytes ({_esc(app)})</text>',
    ]
    for idx, entry in enumerate(top_classes):
        y = pad_t + idx * row_h
        cls_full = entry["class_name"]
        cls_short = _short_class_name(cls_full)
        if len(cls_short) > 36:
            cls_short = "..." + cls_short[-33:]
        b = entry["bytes_used"]
        inst = entry["instances"]
        bw = (b / max_bytes) * plot_w
        mib = b / (1024 * 1024)
        parts.append(
            f'<text x="{pad_l - 8}" y="{y + 15}" text-anchor="end" class="mono-label">'
            f"<title>{_esc(cls_full)}</title>{_esc(cls_short)}</text>"
        )
        parts.append(
            f'<rect x="{pad_l}" y="{y + 4}" width="{max(bw, 1.5):.1f}" height="15" rx="2" fill="{color}" opacity="0.88">'
            f"<title>{_esc(cls_full)}: {inst:,} instances, {mib:.2f} MiB ({b:,} bytes)</title></rect>"
        )
        parts.append(
            f'<text x="{pad_l + bw + 6:.1f}" y="{y + 15}" class="bar-value">{mib:.2f} MiB ({inst:,})</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def generate_html_report(metrics: dict[str, Any], output_path: Path) -> Path:
    """Renders metrics dict into a self-contained HTML report with inline SVG charts."""
    run = metrics["run"]
    gates: list[dict[str, Any]] = metrics["gates"]
    overall_passed = bool(metrics["overall_passed"])
    wrk = metrics["wrk"]
    timeseries: list[dict[str, Any]] = metrics.get("timeseries", [])
    restarts: list[dict[str, Any]] = metrics.get("restarts", [])
    apps_summary: dict[str, dict[str, Any]] = metrics.get("apps", {})

    # Build time-series dicts
    rss_series: dict[str, list[tuple[float, float]]] = {a: [] for a in APP_ORDER}
    fd_series: dict[str, list[tuple[float, float]]] = {a: [] for a in APP_ORDER}
    thread_series: dict[str, list[tuple[float, float]]] = {a: [] for a in APP_ORDER}
    for row in timeseries:
        app = row["application"]
        t = float(row["elapsed_s"])
        if row.get("rss_bytes") is not None:
            rss_series[app].append((t, row["rss_bytes"] / (1024 * 1024)))
        if row.get("fd_count") is not None:
            fd_series[app].append((t, float(row["fd_count"])))
        if row.get("os_threads") is not None:
            thread_series[app].append((t, float(row["os_threads"])))

    restart_markers = [(float(r["elapsed_s"]), r["application"]) for r in restarts if "elapsed_s" in r]

    # Grouped live heap bars
    heap_groups = list(APP_ORDER)
    heap_base = [apps_summary[a]["baseline"]["total_live_bytes"] / (1024 * 1024) for a in heap_groups]
    heap_post = [apps_summary[a]["post_load"]["total_live_bytes"] / (1024 * 1024) for a in heap_groups]
    heap_final = [apps_summary[a]["final"]["total_live_bytes"] / (1024 * 1024) for a in heap_groups]

    # Restart latency bars
    restart_labels = [f"#{i + 1} {r['application']}" for i, r in enumerate(restarts)]
    restart_http = [float(r["http_ready_ms"]) for r in restarts]
    restart_tx = [float(r["transactional_ready_ms"]) for r in restarts]

    nmt_final = {a: apps_summary[a].get("nmt_final") for a in APP_ORDER}

    # Gate cards
    gate_cards = []
    for g in gates:
        cls = "pass" if g["passed"] else "fail"
        badge = "PASS" if g["passed"] else "FAIL"
        gate_cards.append(
            f'<div class="gate-card {cls}">'
            f'<div class="gate-head"><span class="gate-name">{_esc(g["name"])}</span>'
            f'<span class="pill {cls}">{badge}</span></div>'
            f'<div class="gate-detail">{_esc(g["detail"])}</div>'
            f"</div>"
        )

    # Memory / OS summary table rows
    mem_rows = []
    for app in APP_ORDER:
        info = apps_summary[app]
        base = info["baseline"]
        fin = info["final"]
        delta_mb = (fin["total_live_bytes"] - base["total_live_bytes"]) / (1024 * 1024)
        restarted_badge = ' <span class="tag-restart">restarted</span>' if info.get("restarted") else ""
        idle_cpu = info.get("idle_cpu_pct")
        idle_cpu_str = f"{idle_cpu:.2f}%" if idle_cpu is not None else "n/a"
        mem_rows.append(
            f"<tr>"
            f'<td><span class="dot" style="background:{APP_COLORS[app]}"></span><strong>{_esc(app)}</strong>{restarted_badge}</td>'
            f"<td>{_fmt_mib(base['total_live_bytes'])} &rarr; {_fmt_mib(fin['total_live_bytes'])} "
            f"({delta_mb:+.1f} MiB)</td>"
            f"<td>{_fmt_mib(base['rss_bytes'])} &rarr; {_fmt_mib(fin['rss_bytes'])} "
            f"(peak {_fmt_mib(info.get('peak_rss_bytes'))})</td>"
            f"<td>{base.get('fd_count', 'n/a')} &rarr; {fin.get('fd_count', 'n/a')} "
            f"(peak {info.get('peak_fd_count', 'n/a')})</td>"
            f"<td>{base.get('os_threads', 'n/a')} &rarr; {fin.get('os_threads', 'n/a')} "
            f"(peak {info.get('peak_os_threads', 'n/a')})</td>"
            f"<td>{idle_cpu_str}</td>"
            f"</tr>"
        )

    # GC / Safepoints / Thread states rows
    gc_rows = []
    for app in APP_ORDER:
        info = apps_summary[app]
        pc = info.get("perf_final") or {}
        td = info.get("threads_final") or {}
        states = td.get("state_counts", {})
        blocked = states.get("BLOCKED", 0)
        deadlocks = td.get("deadlock_count", 0)
        state_summary = ", ".join(f"{k}:{v}" for k, v in sorted(states.items())) or "n/a"
        gc_rows.append(
            f"<tr>"
            f'<td><span class="dot" style="background:{APP_COLORS[app]}"></span><strong>{_esc(app)}</strong></td>'
            f"<td>{pc.get('young_gc_count', 0)} ({pc.get('young_gc_ms', 0.0):.1f} ms)</td>"
            f"<td>{pc.get('full_gc_count', 0)} ({pc.get('full_gc_ms', 0.0):.1f} ms)</td>"
            f"<td>{pc.get('safepoint_count', 0)} ({pc.get('safepoint_ms', 0.0):.1f} ms)</td>"
            f"<td>{pc.get('loaded_classes', 0):,}</td>"
            f'<td class="{"text-fail" if deadlocks else ""}">{deadlocks}</td>'
            f'<td class="{"text-warn" if blocked else ""}">{blocked} <span class="muted">({_esc(state_summary)})</span></td>'
            f"</tr>"
        )

    # Tracked Casual/Netty/Narayana object counts table
    tracked_classes = metrics.get("tracked_classes", [])
    tracked_rows = []
    for cls in tracked_classes:
        cells = []
        for app in APP_ORDER:
            info = apps_summary[app]
            b_cnt = info["baseline"].get("tracked_classes", {}).get(cls, {}).get("instances", 0)
            p_cnt = info["post_load"].get("tracked_classes", {}).get(cls, {}).get("instances", 0)
            f_cnt = info["final"].get("tracked_classes", {}).get(cls, {}).get("instances", 0)
            cells.append(f"<td>{b_cnt} &rarr; {p_cnt} &rarr; <strong>{f_cnt}</strong></td>")
        tracked_rows.append(
            f'<tr><td class="mono" title="{_esc(cls)}">{_esc(_short_class_name(cls))}</td>{"".join(cells)}</tr>'
        )

    # Per-app top class histogram panels
    hist_tabs_buttons = []
    hist_tabs_panels = []
    for idx, app in enumerate(APP_ORDER):
        active = " active" if idx == 0 else ""
        hist_tabs_buttons.append(
            f'<button class="tab-btn{active}" data-tab="hist-{app}" onclick="showTab(\'hist-{app}\')">{_esc(app)}</button>'
        )
        top_classes = apps_summary[app]["final"].get("top_classes", [])
        svg = _svg_class_histogram(app, top_classes)
        hist_tabs_panels.append(f'<div id="hist-{app}" class="tab-panel{active}">{svg}</div>')

    banner_cls = "pass" if overall_passed else "fail"
    banner_text = "PASS" if overall_passed else "FAIL"

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Casual Quarkus Chaos Report — {_esc(run["run_id"])}</title>
<style>{REPORT_CSS}</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>Casual Quarkus Chaos Soak Report</h1>
      <div class="meta">
        Run ID: <strong class="mono">{_esc(run["run_id"])}</strong> &middot;
        Mode: <strong>{_esc(run["mode"])}</strong> &middot;
        Duration: <strong>{_esc(run["duration"])}</strong> &middot;
        Concurrency: <strong>{_esc(run["concurrency"])}</strong> &middot;
        Chaos Interval: <strong>{_esc(run["chaos_interval"])}s</strong> &middot;
        Pool Churn: <strong>{_esc(run["pool_churn"])}</strong>
      </div>
    </div>
    <span class="pill big {banner_cls}">{banner_text}</span>
  </header>

  <section class="kpi-grid">
    <div class="kpi"><div class="kpi-label">Total Requests</div><div class="kpi-value">{wrk["total"]:,}</div></div>
    <div class="kpi"><div class="kpi-label">Throughput</div><div class="kpi-value">{wrk["rps"]:,.1f} req/s</div></div>
    <div class="kpi"><div class="kpi-label">Non-2xx Rate</div><div class="kpi-value">{wrk["error_rate_pct"]:.4f}%</div></div>
    <div class="kpi"><div class="kpi-label">2PC Committed</div><div class="kpi-value">{metrics["counters"]["post_front"]:,}</div></div>
    <div class="kpi"><div class="kpi-label">Chaos Events</div><div class="kpi-value">{run["chaos_events"]}</div></div>
    <div class="kpi"><div class="kpi-label">DB Balance</div><div class="kpi-value">{metrics["counters"]["db1_pct"]}% / {metrics["counters"]["db2_pct"]}%</div></div>
  </section>

  <h2>Verification gates</h2>
  <section class="gates-grid">
    {"".join(gate_cards)}
  </section>

  <h2>Runtime telemetry charts</h2>
  <div class="card">
    {_svg_line_chart("Process RSS Over Time", "MiB (/proc VmRSS)", rss_series, restart_markers, unit=" MiB")}
  </div>
  <div class="charts-two-col">
    <div class="card">
      {_svg_line_chart("Open File Descriptors Over Time", "FD count (/proc/fd)", fd_series, restart_markers, width=620, height=260)}
    </div>
    <div class="card">
      {_svg_line_chart("OS Platform Threads Over Time", "Threads (/proc/status)", thread_series, restart_markers, width=620, height=260)}
    </div>
  </div>
  <div class="charts-two-col">
    <div class="card">
      {_svg_grouped_bars("Post-GC Live Heap (Baseline vs Post-Load vs Final)", "MiB (jcmd GC.class_histogram)", heap_groups, [("Baseline", "#38bdf8", heap_base), ("Post-Load", "#fbbf24", heap_post), ("Final", "#34d399", heap_final)], unit=" MiB", width=620, height=270)}
    </div>
    <div class="card">
      {_svg_grouped_bars("Chaos Restart Readiness Latencies", "Milliseconds", restart_labels, [("HTTP Ready", "#38bdf8", restart_http), ("Transactional Ready", "#a78bfa", restart_tx)], unit=" ms", width=620, height=270)}
    </div>
  </div>
  <div class="card">
    {_svg_nmt_stacked_bars(nmt_final)}
  </div>

  <h2>Top live classes histogram (post-GC)</h2>
  <div class="card">
    <div class="tab-bar">{"".join(hist_tabs_buttons)}</div>
    {"".join(hist_tabs_panels)}
  </div>

  <h2>Memory, file descriptors, threads, and idle CPU</h2>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>Application</th>
          <th>Live Heap (base &rarr; final)</th>
          <th>Process RSS (base &rarr; final)</th>
          <th>Open FDs (base &rarr; final)</th>
          <th>OS Threads (base &rarr; final)</th>
          <th>Idle CPU</th>
        </tr>
      </thead>
      <tbody>{"".join(mem_rows)}</tbody>
    </table>
  </div>

  <h2>GC pauses, safepoints, classloading, and thread states</h2>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>Application</th>
          <th>Young GC</th>
          <th>Full GC</th>
          <th>Safepoints</th>
          <th>Loaded Classes</th>
          <th>Deadlocks</th>
          <th>BLOCKED (All States)</th>
        </tr>
      </thead>
      <tbody>{"".join(gc_rows)}</tbody>
    </table>
  </div>

  <h2>Tracked Casual / Netty / Narayana live instances (baseline &rarr; post-load &rarr; final)</h2>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>Class</th>
          <th>front</th>
          <th>node1</th>
          <th>node2</th>
          <th>db1</th>
          <th>db2</th>
        </tr>
      </thead>
      <tbody>{"".join(tracked_rows)}</tbody>
    </table>
  </div>

  <h2>Load generator output (wrk)</h2>
  <div class="card">
    <pre>{_esc(wrk["raw_output"].rstrip())}</pre>
  </div>
</div>
<script>
function showTab(id) {{
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.getElementById(id).classList.add('active');
  document.querySelector('.tab-btn[data-tab="' + id + '"]').classList.add('active');
}}
</script>
</body>
</html>
"""
    output_path.write_text(html_doc, encoding="utf-8")
    return output_path


def generate_load_html_report(metrics: dict[str, Any], output_path: Path) -> Path:
    """Renders load-test metrics dict into a self-contained HTML report with inline SVG charts."""
    run = metrics["run"]
    steps: list[dict[str, Any]] = metrics.get("steps", [])
    gates: list[dict[str, Any]] = metrics.get("gates", [])
    overall_passed = bool(metrics.get("overall_passed", False))
    counters: dict[str, Any] | None = metrics.get("counters")
    timeseries: list[dict[str, Any]] = metrics.get("timeseries", [])
    step_markers: list[tuple[float, str]] = [
        (float(m["elapsed_s"]), str(m["label"])) for m in metrics.get("step_markers", [])
    ]
    apps_summary: dict[str, dict[str, Any]] = metrics.get("apps", {})

    total_reqs = sum(int(s.get("total_req", 0)) for s in steps)
    total_errors = sum(int(s.get("non_2xx", 0)) + int(s.get("sock_err", 0)) for s in steps)
    peak_step = max(steps, key=lambda s: float(s.get("rps", 0.0)), default=None)
    peak_rps_str = (
        f"{float(peak_step['rps']):,.1f} req/s (c={peak_step['concurrency']})" if peak_step else "n/a"
    )
    valid_lat_steps = [s for s in steps if s.get("avg_latency_ms") is not None]
    best_lat_step = min(valid_lat_steps, key=lambda s: float(s["avg_latency_ms"]), default=None)
    best_lat_str = (
        f"{best_lat_step['avg_latency']} (c={best_lat_step['concurrency']})" if best_lat_step else "n/a"
    )

    # Gate cards
    gate_cards = []
    for g in gates:
        cls = "pass" if g["passed"] else "fail"
        badge = "PASS" if g["passed"] else "FAIL"
        gate_cards.append(
            f'<div class="gate-card {cls}">'
            f'<div class="gate-head"><span class="gate-name">{_esc(g["name"])}</span>'
            f'<span class="pill {cls}">{badge}</span></div>'
            f'<div class="gate-detail">{_esc(g["detail"])}</div>'
            f"</div>"
        )

    # Ramp scaling bar charts
    step_labels = [f"c={s['concurrency']}" for s in steps]
    step_rps = [float(s.get("rps", 0.0)) for s in steps]
    step_avg_ms = [float(s.get("avg_latency_ms") or 0.0) for s in steps]
    step_max_ms = [float(s.get("max_latency_ms") or 0.0) for s in steps]

    # Step summary table rows
    step_rows = []
    for s in steps:
        ok = bool(s.get("passed", False))
        cls = "pass" if ok else "fail"
        badge = "PASS" if ok else "FAIL"
        non_2xx = int(s.get("non_2xx", 0))
        sock_err = int(s.get("sock_err", 0))
        step_rows.append(
            f"<tr>"
            f"<td><strong>c={_esc(s['concurrency'])}</strong></td>"
            f"<td>{_esc(s['threads'])}</td>"
            f'<td><span class="pill {cls}">{badge}</span></td>'
            f"<td><strong>{float(s.get('rps', 0.0)):,.2f}</strong> req/s</td>"
            f"<td>{_esc(s.get('avg_latency', 'n/a'))}</td>"
            f"<td>{_esc(s.get('stdev_latency', 'n/a'))}</td>"
            f"<td>{_esc(s.get('max_latency', 'n/a'))}</td>"
            f"<td>{int(s.get('total_req', 0)):,}</td>"
            f'<td class="{"text-fail" if non_2xx else ""}">{non_2xx}</td>'
            f'<td class="{"text-fail" if sock_err else ""}">{sock_err}</td>'
            f"</tr>"
        )

    # Raw wrk output tabs per concurrency level
    wrk_tab_buttons = []
    wrk_tab_panels = []
    for idx, s in enumerate(steps):
        active = " active" if idx == 0 else ""
        tab_id = f"wrk-c{s['concurrency']}"
        wrk_tab_buttons.append(
            f'<button class="tab-btn{active}" data-group="wrk" data-tab="{tab_id}" '
            f'onclick="showTabGroup(\'wrk\', \'{tab_id}\')">c={_esc(s["concurrency"])}</button>'
        )
        wrk_tab_panels.append(
            f'<div id="{tab_id}" class="tab-panel{active}" data-group="wrk">'
            f'<pre>{_esc(str(s.get("raw_output", "")).rstrip())}</pre></div>'
        )

    # Optional managed-topology JVM/OS telemetry section
    telemetry_html = ""
    if apps_summary:
        rss_series: dict[str, list[tuple[float, float]]] = {a: [] for a in APP_ORDER}
        fd_series: dict[str, list[tuple[float, float]]] = {a: [] for a in APP_ORDER}
        thread_series: dict[str, list[tuple[float, float]]] = {a: [] for a in APP_ORDER}
        for row in timeseries:
            app = row["application"]
            t = float(row["elapsed_s"])
            if row.get("rss_bytes") is not None:
                rss_series[app].append((t, row["rss_bytes"] / (1024 * 1024)))
            if row.get("fd_count") is not None:
                fd_series[app].append((t, float(row["fd_count"])))
            if row.get("os_threads") is not None:
                thread_series[app].append((t, float(row["os_threads"])))

        heap_groups = [a for a in APP_ORDER if a in apps_summary]
        heap_base = [apps_summary[a]["baseline"]["total_live_bytes"] / (1024 * 1024) for a in heap_groups]
        heap_final = [apps_summary[a]["final"]["total_live_bytes"] / (1024 * 1024) for a in heap_groups]

        mem_rows = []
        gc_rows = []
        for app in heap_groups:
            info = apps_summary[app]
            base = info["baseline"]
            fin = info["final"]
            delta_mb = (fin["total_live_bytes"] - base["total_live_bytes"]) / (1024 * 1024)
            mem_rows.append(
                f"<tr>"
                f'<td><span class="dot" style="background:{APP_COLORS[app]}"></span><strong>{_esc(app)}</strong></td>'
                f"<td>{_fmt_mib(base['total_live_bytes'])} &rarr; {_fmt_mib(fin['total_live_bytes'])} ({delta_mb:+.1f} MiB)</td>"
                f"<td>{_fmt_mib(base['rss_bytes'])} &rarr; {_fmt_mib(fin['rss_bytes'])} (peak {_fmt_mib(info.get('peak_rss_bytes'))})</td>"
                f"<td>{base.get('fd_count', 'n/a')} &rarr; {fin.get('fd_count', 'n/a')} (peak {info.get('peak_fd_count', 'n/a')})</td>"
                f"<td>{base.get('os_threads', 'n/a')} &rarr; {fin.get('os_threads', 'n/a')} (peak {info.get('peak_os_threads', 'n/a')})</td>"
                f"</tr>"
            )
            pc = info.get("perf_final") or {}
            td = info.get("threads_final") or {}
            states = td.get("state_counts", {})
            blocked = states.get("BLOCKED", 0)
            deadlocks = td.get("deadlock_count", 0)
            state_summary = ", ".join(f"{k}:{v}" for k, v in sorted(states.items())) or "n/a"
            gc_rows.append(
                f"<tr>"
                f'<td><span class="dot" style="background:{APP_COLORS[app]}"></span><strong>{_esc(app)}</strong></td>'
                f"<td>{pc.get('young_gc_count', 0)} ({pc.get('young_gc_ms', 0.0):.1f} ms)</td>"
                f"<td>{pc.get('full_gc_count', 0)} ({pc.get('full_gc_ms', 0.0):.1f} ms)</td>"
                f"<td>{pc.get('safepoint_count', 0)} ({pc.get('safepoint_ms', 0.0):.1f} ms)</td>"
                f"<td>{pc.get('loaded_classes', 0):,}</td>"
                f'<td class="{"text-fail" if deadlocks else ""}">{deadlocks}</td>'
                f'<td class="{"text-warn" if blocked else ""}">{blocked} <span class="muted">({_esc(state_summary)})</span></td>'
                f"</tr>"
            )

        tracked_classes = metrics.get("tracked_classes", [])
        tracked_rows = []
        for cls in tracked_classes:
            cells = []
            for app in heap_groups:
                info = apps_summary[app]
                b_cnt = info["baseline"].get("tracked_classes", {}).get(cls, {}).get("instances", 0)
                f_cnt = info["final"].get("tracked_classes", {}).get(cls, {}).get("instances", 0)
                cells.append(f"<td>{b_cnt} &rarr; <strong>{f_cnt}</strong></td>")
            tracked_rows.append(
                f'<tr><td class="mono" title="{_esc(cls)}">{_esc(_short_class_name(cls))}</td>{"".join(cells)}</tr>'
            )

        hist_buttons = []
        hist_panels = []
        for idx, app in enumerate(heap_groups):
            active = " active" if idx == 0 else ""
            tab_id = f"hist-{app}"
            hist_buttons.append(
                f'<button class="tab-btn{active}" data-group="hist" data-tab="{tab_id}" '
                f'onclick="showTabGroup(\'hist\', \'{tab_id}\')">{_esc(app)}</button>'
            )
            top_classes = apps_summary[app]["final"].get("top_classes", [])
            hist_panels.append(
                f'<div id="{tab_id}" class="tab-panel{active}" data-group="hist">'
                f"{_svg_class_histogram(app, top_classes)}</div>"
            )

        telemetry_html = f"""
  <h2>Runtime telemetry charts</h2>
  <div class="card">
    {_svg_line_chart("Process RSS Over Time", "MiB (/proc VmRSS)", rss_series, step_markers, unit=" MiB")}
  </div>
  <div class="charts-two-col">
    <div class="card">
      {_svg_line_chart("Open File Descriptors Over Time", "FD count (/proc/fd)", fd_series, step_markers, width=620, height=260)}
    </div>
    <div class="card">
      {_svg_line_chart("OS Platform Threads Over Time", "Threads (/proc/status)", thread_series, step_markers, width=620, height=260)}
    </div>
  </div>
  <div class="card">
    {_svg_grouped_bars("Post-GC Live Heap (Baseline vs Final)", "MiB (jcmd GC.class_histogram)", heap_groups, [("Baseline", "#38bdf8", heap_base), ("Final", "#34d399", heap_final)], unit=" MiB")}
  </div>

  <h2>Top live classes histogram (post-GC)</h2>
  <div class="card">
    <div class="tab-bar">{"".join(hist_buttons)}</div>
    {"".join(hist_panels)}
  </div>

  <h2>Memory, file descriptors, and threads</h2>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>Application</th>
          <th>Live Heap (base &rarr; final)</th>
          <th>Process RSS (base &rarr; final)</th>
          <th>Open FDs (base &rarr; final)</th>
          <th>OS Threads (base &rarr; final)</th>
        </tr>
      </thead>
      <tbody>{"".join(mem_rows)}</tbody>
    </table>
  </div>

  <h2>GC pauses, safepoints, classloading, and thread states</h2>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>Application</th>
          <th>Young GC</th>
          <th>Full GC</th>
          <th>Safepoints</th>
          <th>Loaded Classes</th>
          <th>Deadlocks</th>
          <th>BLOCKED (All States)</th>
        </tr>
      </thead>
      <tbody>{"".join(gc_rows)}</tbody>
    </table>
  </div>

  <h2>Tracked Casual / Netty / Narayana live instances (baseline &rarr; final)</h2>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>Class</th>
          {"".join(f"<th>{_esc(app)}</th>" for app in heap_groups)}
        </tr>
      </thead>
      <tbody>{"".join(tracked_rows)}</tbody>
    </table>
  </div>
"""

    extra_kpis = ""
    if counters:
        extra_kpis = (
            f'<div class="kpi"><div class="kpi-label">2PC Committed</div>'
            f'<div class="kpi-value">{counters["post_front"]:,}</div></div>'
            f'<div class="kpi"><div class="kpi-label">DB Balance</div>'
            f'<div class="kpi-value">{counters["db1_pct"]}% / {counters["db2_pct"]}%</div></div>'
        )

    banner_cls = "pass" if overall_passed else "fail"
    banner_text = "PASS" if overall_passed else "FAIL"
    fsync_meta = (
        f' &middot; ObjectStore fsync: <strong>{"on" if run.get("fsync") else "off"}</strong>'
        if "fsync" in run
        else ""
    )

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Casual Quarkus Load Report — {_esc(run["run_id"])}</title>
<style>{REPORT_CSS}</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>Casual Quarkus Load Test Report</h1>
      <div class="meta">
        Run ID: <strong class="mono">{_esc(run["run_id"])}</strong> &middot;
        Mode: <strong>{_esc(run["mode"])}</strong> &middot;
        Service: <strong class="mono">{_esc(run["service"])}</strong> &middot;
        Duration / step: <strong>{_esc(run["duration"])}</strong>{fsync_meta}
      </div>
    </div>
    <span class="pill big {banner_cls}">{banner_text}</span>
  </header>

  <section class="kpi-grid">
    <div class="kpi"><div class="kpi-label">Total Requests</div><div class="kpi-value">{total_reqs:,}</div></div>
    <div class="kpi"><div class="kpi-label">Peak Throughput</div><div class="kpi-value">{_esc(peak_rps_str)}</div></div>
    <div class="kpi"><div class="kpi-label">Best Avg Latency</div><div class="kpi-value">{_esc(best_lat_str)}</div></div>
    <div class="kpi"><div class="kpi-label">Total Errors</div><div class="kpi-value">{total_errors}</div></div>
    {extra_kpis}
  </section>

  <h2>Verification gates</h2>
  <section class="gates-grid">
    {"".join(gate_cards)}
  </section>

  <h2>Concurrency scaling charts</h2>
  <div class="charts-two-col">
    <div class="card">
      {_svg_grouped_bars("Throughput vs Concurrency", "Requests / second", step_labels, [("Throughput", "#38bdf8", step_rps)], unit=" req/s", width=620, height=270)}
    </div>
    <div class="card">
      {_svg_grouped_bars("Latency vs Concurrency", "Milliseconds", step_labels, [("Avg Latency", "#34d399", step_avg_ms), ("Max Latency", "#fbbf24", step_max_ms)], unit=" ms", width=620, height=270)}
    </div>
  </div>

  <h2>Concurrency ramp results</h2>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>Concurrency</th>
          <th>Threads</th>
          <th>Status</th>
          <th>Throughput</th>
          <th>Avg Latency</th>
          <th>Stdev</th>
          <th>Max Latency</th>
          <th>Requests</th>
          <th>Non-2xx</th>
          <th>Socket Errors</th>
        </tr>
      </thead>
      <tbody>{"".join(step_rows)}</tbody>
    </table>
  </div>

  {telemetry_html}

  <h2>Load generator output (wrk)</h2>
  <div class="card">
    <div class="tab-bar">{"".join(wrk_tab_buttons)}</div>
    {"".join(wrk_tab_panels)}
  </div>
</div>
<script>
function showTabGroup(group, id) {{
  document.querySelectorAll('.tab-panel[data-group="' + group + '"]').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn[data-group="' + group + '"]').forEach(b => b.classList.remove('active'));
  document.getElementById(id).classList.add('active');
  document.querySelector('.tab-btn[data-group="' + group + '"][data-tab="' + id + '"]').classList.add('active');
}}
</script>
</body>
</html>
"""
    output_path.write_text(html_doc, encoding="utf-8")
    return output_path


def generate_report(metrics: dict[str, Any], output_path: Path) -> Path:
    """Dispatches to the chaos or load report renderer based on metrics['report_type']."""
    if metrics.get("report_type") == "load":
        return generate_load_html_report(metrics, output_path)
    return generate_html_report(metrics, output_path)


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: report_generator.py <run-log-directory>", file=sys.stderr)
        return 1
    log_dir = Path(sys.argv[1])
    metrics_path = log_dir / "metrics.json"
    if not metrics_path.is_file():
        print(f"Error: metrics.json not found in {log_dir}", file=sys.stderr)
        return 1
    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    out = generate_report(metrics, log_dir / "report.html")
    print(f"Generated {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
