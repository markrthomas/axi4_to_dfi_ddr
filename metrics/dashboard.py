#!/usr/bin/env python3
"""Render metrics/metrics.db -> metrics/dashboard.html (static, no external assets).
[swarm-kit: shared file, do not fork per repo; title / extra sections come from metrics/metrics.json]

  dashboard.py [--db PATH] [--out PATH]

Shows the latest local run in full (every value with its kind badge: measured / estimated / not attributable),
a trend of the last runs, the Railway batch runs and the whole run history.  Values are printed exactly as
stored; nothing is computed or filled in here except counts of stored statuses.
"""
import argparse
import html
import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SECTIONS = [
    ("flow", "Flows (wall clock)"),
    ("test", "Tests"),
    ("scenario", "Shared scenario set: env vs golden model"),
    ("coverage", "Coverage"),
    ("formal", "Formal (SymbiYosys)"),
    ("perf", "Performance"),
    ("design", "Design &amp; verification collateral (static counts)"),
    ("resource", "Resource (pre-synthesis estimate)"),
    ("power", "Power &amp; area (estimate)"),
    ("rr", "Random regression (jobs, per-config pass rate, failure clusters, corpus)"),
    ("swarm", "Agent swarm (agent x model)"),
]
CSS = """
:root { --bg:#ffffff; --fg:#1d2127; --muted:#5b6470; --line:#dfe3e8; --card:#f6f8fa;
        --ok:#1a7f37; --bad:#cf222e; --na:#6e7781; --meas:#0969da; --est:#9a6700; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0d1117; --fg:#e6edf3; --muted:#8d96a0; --line:#30363d; --card:#161b22;
          --ok:#3fb950; --bad:#f85149; --na:#8d96a0; --meas:#58a6ff; --est:#d29922; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
       font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
main { max-width:1100px; margin:0 auto; padding:24px 16px 48px; }
h1 { font-size:22px; margin:0 0 4px; } h2 { font-size:16px; margin:28px 0 8px; }
.meta { color:var(--muted); margin-bottom:8px; }
.wrap { overflow-x:auto; }
table { border-collapse:collapse; width:100%; background:var(--card); border:1px solid var(--line); }
th,td { text-align:left; padding:6px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
th { font-weight:600; color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.03em; }
td.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
td.detail { color:var(--muted); font-size:12px; }
.badge { display:inline-block; padding:1px 7px; border-radius:10px; font-size:11px; border:1px solid currentColor; white-space:nowrap; }
.k-measured { color:var(--meas); } .k-estimated { color:var(--est); } .k-not_attributable { color:var(--na); }
.s-PASS { color:var(--ok); font-weight:600; } .s-FAIL { color:var(--bad); font-weight:600; }
.s-NOT_RUN, .s-SKIP { color:var(--na); }
.note { color:var(--muted); font-size:12px; margin-top:6px; }
.tiles { display:flex; flex-wrap:wrap; gap:10px; margin:12px 0 4px; }
.tile { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:8px 14px; min-width:120px; }
.tile .v { font-size:20px; font-weight:600; font-variant-numeric:tabular-nums; } .tile .l { color:var(--muted); font-size:12px; }
svg.trend { width:100%; height:120px; background:var(--card); border:1px solid var(--line); }
svg.trend .ok { fill:var(--ok); } svg.trend .bad { fill:var(--bad); } svg.trend .na { fill:var(--na); opacity:.45; }
svg.trend .cov { stroke:var(--meas); fill:none; stroke-width:2; } svg.trend text { fill:var(--muted); font-size:10px; }
code { font-size:12px; }
"""


def fmt(v):
    if v is None:
        return "&mdash;"
    if float(v).is_integer():
        return f"{int(v):,}"
    return f"{v:,.3f}".rstrip("0").rstrip(".")


def section(con, run_id, cat):
    rows = con.execute("SELECT name, value, unit, status, kind, source, detail FROM metrics "
                       "WHERE run_id=? AND category=? ORDER BY rowid", (run_id, cat)).fetchall()
    if not rows:
        return "<p class='note'>No rows for this run.</p>"
    out = ["<div class='wrap'><table><tr><th>Metric</th><th>Value</th><th>Status</th><th>Kind</th>"
           "<th>Source / detail</th></tr>"]
    for name, value, unit, status, kind, source, detail in rows:
        val = fmt(value) + (f" {html.escape(unit)}" if unit and value is not None else "")
        st = f"<span class='s-{html.escape(status)}'>{html.escape(status)}</span>" if status else ""
        src, det = html.escape(source or ""), html.escape(detail or "")
        out.append(f"<tr><td><code>{html.escape(name)}</code></td><td class='num'>{val}</td><td>{st}</td>"
                   f"<td><span class='badge k-{kind}'>{kind.replace('_', ' ')}</span></td>"
                   f"<td class='detail'>{src}{'<br>' if src and det else ''}{det}</td></tr>")
    out.append("</table></div>")
    return "\n".join(out)


def headline_cov(con, rid, cfg):
    """The coverage number shown in the history/trend: metrics.json `headline_coverage` (a metric name), else the
    first coverage row of the run with unit %.  None when the run has none."""
    name = cfg.get("headline_coverage")
    q = ("SELECT value FROM metrics WHERE run_id=? AND name=? AND value IS NOT NULL", (rid, name)) if name else \
        ("SELECT value FROM metrics WHERE run_id=? AND category='coverage' AND unit='%' AND value IS NOT NULL "
         "ORDER BY rowid LIMIT 1", (rid,))
    row = con.execute(*q).fetchone()
    return row[0] if row else None


def counts(con, rid, cat=None):
    q = "SELECT status, COUNT(*) FROM metrics WHERE run_id=? AND status IS NOT NULL"
    args = [rid]
    if cat:
        q += " AND category=?"
        args.append(cat)
    return dict(con.execute(q + " GROUP BY status", args).fetchall())


def tiles(con, rid, cfg):
    c = counts(con, rid)
    fl = counts(con, rid, "flow")
    wall = con.execute("SELECT SUM(value) FROM metrics WHERE run_id=? AND category='flow'", (rid,)).fetchone()[0]
    cov = headline_cov(con, rid, cfg)
    t = [("PASS rows", f"<span class='s-PASS'>{c.get('PASS', 0)}</span>"),
         ("FAIL rows", f"<span class='s-FAIL'>{c.get('FAIL', 0)}</span>"),
         ("Not run", str(c.get("NOT_RUN", 0))),
         ("Flows PASS", f"{fl.get('PASS', 0)} / {sum(fl.values())}" if fl else "&mdash;"),
         ("Flow wall time", fmt(wall) + " s" if wall is not None else "&mdash;"),
         ("Headline coverage", fmt(cov) + " %" if cov is not None else "&mdash;")]
    return "<div class='tiles'>" + "".join(f"<div class='tile'><div class='v'>{v}</div><div class='l'>{l}</div></div>"
                                           for l, v in t) + "</div>"


def trend(con, cfg, n=40):
    """Stacked PASS / FAIL / NOT_RUN status counts per run (bars) + headline coverage % (line), oldest -> newest."""
    runs = [r[0] for r in con.execute("SELECT run_id FROM runs ORDER BY run_id DESC LIMIT ?", (n,)).fetchall()][::-1]
    if len(runs) < 2:
        return "<p class='note'>The trend appears after the second run.</p>"
    W, H, pad = 1000, 120, 14
    data = [(rid, counts(con, rid), headline_cov(con, rid, cfg)) for rid in runs]
    top = max(sum(c.get(k, 0) for k in ("PASS", "FAIL", "NOT_RUN")) for _, c, _ in data) or 1
    bw = (W - 2 * pad) / len(data)
    parts, pts = [], []
    for i, (rid, c, cov) in enumerate(data):
        x, y = pad + i * bw, H - pad
        for k, cls in (("PASS", "ok"), ("FAIL", "bad"), ("NOT_RUN", "na")):
            h = (H - 2 * pad) * c.get(k, 0) / top
            if h:
                y -= h
                parts.append(f"<rect class='{cls}' x='{x + 1:.1f}' y='{y:.1f}' width='{max(bw - 2, 1):.1f}' height='{h:.1f}'>"
                             f"<title>run {rid}: {c.get(k, 0)} {k}</title></rect>")
        if cov is not None:
            pts.append(f"{x + bw / 2:.1f},{H - pad - (H - 2 * pad) * cov / 100:.1f}")
    if len(pts) > 1:
        parts.append(f"<polyline class='cov' points='{' '.join(pts)}'><title>headline coverage %</title></polyline>")
    parts.append(f"<text x='{pad}' y='10'>status rows per run (green PASS, red FAIL, grey not run); "
                 f"blue line = headline coverage % (0-100)</text>")
    return f"<svg class='trend' viewBox='0 0 {W} {H}' preserveAspectRatio='none' role='img'>{''.join(parts)}</svg>"


def history(con, cfg):
    runs = con.execute("SELECT run_id, ts_utc, git_sha, git_branch, git_dirty, note, host FROM runs "
                       "ORDER BY run_id DESC").fetchall()
    out = ["<div class='wrap'><table><tr><th>Run</th><th>UTC</th><th>Host</th><th>Commit</th><th>PASS</th><th>FAIL</th>"
           "<th>Not run</th><th>Coverage %</th><th>Note</th></tr>"]
    for rid, ts, sha, br, dirty, note, host in runs:
        c = counts(con, rid)
        cov = headline_cov(con, rid, cfg)
        out.append(f"<tr><td>{rid}</td><td>{html.escape(ts)}</td><td>{html.escape(host or '')}</td><td><code>{html.escape(sha or '')}</code> "
                   f"{html.escape(br or '')}{' (dirty)' if dirty else ''}</td>"
                   f"<td class='num s-PASS'>{c.get('PASS', 0)}</td><td class='num s-FAIL'>{c.get('FAIL', 0)}</td>"
                   f"<td class='num'>{c.get('NOT_RUN', 0)}</td><td class='num'>{fmt(cov)}</td>"
                   f"<td class='detail'>{html.escape(note or '')}</td></tr>")
    out.append("</table></div>")
    return "\n".join(out)


def railway(con):
    """Runs imported from the Railway batch job (host railway/<service>): flow results and total flow wall time."""
    runs = con.execute("SELECT run_id, ts_utc, git_sha, host FROM runs WHERE host LIKE 'railway/%' "
                       "ORDER BY run_id DESC LIMIT 30").fetchall()
    if not runs:
        return ("<p class='note'>No Railway runs imported yet: the batch job publishes to the "
                "<code>metrics-data</code> branch; import with <code>make railway-import</code>.</p>")
    out = ["<div class='wrap'><table><tr><th>Run</th><th>UTC</th><th>Service</th><th>Commit</th><th>Flows PASS</th>"
           "<th>Flows FAIL</th><th>Flow wall time</th></tr>"]
    for rid, ts, sha, host in runs:
        c = counts(con, rid, "flow")
        wall = con.execute("SELECT SUM(value) FROM metrics WHERE run_id=? AND category='flow'", (rid,)).fetchone()[0]
        out.append(f"<tr><td>{rid}</td><td>{html.escape(ts)}</td><td>{html.escape(host.split('/', 1)[1])}</td>"
                   f"<td><code>{html.escape(sha or '')}</code></td>"
                   f"<td class='num s-PASS'>{c.get('PASS', 0)}</td><td class='num s-FAIL'>{c.get('FAIL', 0)}</td>"
                   f"<td class='num'>{fmt(wall) + ' s' if wall is not None else '&mdash;'}</td></tr>")
    out.append("</table></div>")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(HERE, "metrics.db"))
    ap.add_argument("--out", default=os.path.join(HERE, "dashboard.html"))
    a = ap.parse_args()
    if not os.path.exists(a.db):
        print(f"dashboard: {a.db} not found; run `make metrics` first")
        return 1
    cfgp = os.path.join(HERE, "metrics.json")
    cfg = json.load(open(cfgp)) if os.path.exists(cfgp) else {}
    con = sqlite3.connect(a.db)
    # headline = the newest run that is not a Railway import (a Railway run may lack local-only rows)
    q = "SELECT run_id, ts_utc, git_sha, git_branch, git_dirty, host, tools, note FROM runs "
    last = con.execute(q + "WHERE host IS NULL OR host NOT LIKE 'railway/%' ORDER BY run_id DESC LIMIT 1").fetchone() or \
        con.execute(q + "ORDER BY run_id DESC LIMIT 1").fetchone()
    if not last:
        print("dashboard: no runs in the database")
        return 1
    rid, ts, sha, br, dirty, host, tools, note = last
    tools = json.loads(tools or "{}")
    title = cfg.get("title_html") or html.escape(cfg.get("title") or os.path.basename(ROOT))
    body = [f"<h1>{title} &mdash; DV metrics</h1>",
            f"<div class='meta'>Latest run {rid} &middot; {html.escape(ts)} &middot; <code>{html.escape(sha or '?')}</code> "
            f"on {html.escape(br or '?')}{' (uncommitted changes)' if dirty else ''} &middot; host {html.escape(host or '?')}"
            f"{' &middot; ' + html.escape(note) if note else ''}</div>",
            "<div class='meta'>Tools: " + " &middot; ".join(f"{html.escape(k)} <code>{html.escape(str(v))}</code>"
                                                            for k, v in tools.items()) + "</div>",
            "<p class='note'><span class='badge k-measured'>measured</span> read from an artifact of this run &nbsp; "
            "<span class='badge k-estimated'>estimated</span> computed from design parameters or a pre-synthesis "
            "elaboration &nbsp; <span class='badge k-not_attributable'>not attributable</span> no data source; "
            "the gap is recorded instead of a number.</p>",
            tiles(con, rid, cfg),
            "<h2>Trend</h2>", trend(con, cfg)]
    sections = [tuple(s) for s in cfg.get("sections", [])] or SECTIONS
    known = {c for c, _ in sections}
    extra = [c for (c,) in con.execute("SELECT DISTINCT category FROM metrics WHERE run_id=? ORDER BY category", (rid,))
             if c not in known]
    always = set(cfg.get("always_show", ["flow", "test", "coverage", "formal"]))
    for cat, t in sections + [(c, html.escape(c)) for c in extra]:
        if cat not in always and not con.execute("SELECT 1 FROM metrics WHERE run_id=? AND category=? LIMIT 1",
                                                 (rid, cat)).fetchone():
            continue                      # optional section this repo does not produce: leave it out
        body.append(f"<h2>{t}</h2>")
        body.append(section(con, rid, cat))
    body.append("<h2>Railway runs (batch job)</h2>")
    body.append(railway(con))
    body.append("<h2>Run history</h2>")
    body.append(history(con, cfg))
    page = ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(cfg.get('title') or os.path.basename(ROOT))} DV metrics</title><style>{CSS}</style>"
            "</head><body><main>" + "\n".join(body) + "</main></body></html>\n")
    with open(a.out, "w") as fh:
        fh.write(page)
    print(f"dashboard: wrote {os.path.relpath(a.out, ROOT)} (run {rid})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
