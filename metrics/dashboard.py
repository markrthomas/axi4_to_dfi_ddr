#!/usr/bin/env python3
"""Render metrics/metrics.db -> metrics/dashboard.html (v2: one static, self-contained page - CSS, SVG and a little
JS inline, no CDN, no external fetch).
[swarm-kit: shared file, do not fork per repo; title / KPIs / section titles come from metrics/metrics.json]

  dashboard.py [--db PATH] [--out PATH] [--runs N]

Latest local run in full, grouped into domains (Verification, Design / RTL, Performance, CI / compute, AI / swarm):
KPI cards (value, kind, change vs the previous run on the same branch, sparkline of the last N runs - measured
solid, estimated dashed, gaps where a run did not have the metric), then every row with its kind badge.  An
advisory regression banner (same rules as collect.py), a status trend, and the filterable / sortable history
(local, CI, Railway and swarm runs).  Values are printed as stored; nothing is computed here except deltas and
counts of stored statuses.
"""
import argparse
import html
import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True                 # never leave __pycache__ in metrics/
import collect  # noqa: E402  (same directory: shares the regression rules and coefficients loader)

DOMAINS = [
    ("verif", "Verification",
     "What ran and how it did: flows, tests, coverage, formal, random regression.  A missing artifact is NOT_RUN.",
     ["flow", "test", "scenario", "coverage", "formal", "rr"]),
    ("design", "Design / RTL",
     "Size and shape of the RTL.  Cell / gate counts come from an out-of-gate yosys generic synthesis without a "
     "liberty file: their value is the trend, not the absolute number.",
     ["design", "resource", "power"]),
    ("perf", "Performance", "Throughput / latency from the DV runs and design-parameter bounds.", ["perf"]),
    ("compute", "CI / compute",
     "Measured from outside each flow (rusage of the make process tree); energy and cost are modeled from the "
     "measured core-seconds.", ["compute"]),
    ("ai", "AI / swarm",
     "Cost per line of code: the last swarm run's CLI-reported tokens and cost (exact, per model) over the lines that "
     "run committed; plus every commit since the previous collection split AI vs human by its Co-Authored-By "
     "trailer, generated (new code) vs fixed (fix-commit churn).  Energy is modeled from tokens.",
     ["ai", "swarm"]),
]
CAT_TITLE = {"flow": "Flows (wall clock)", "test": "Tests", "scenario": "Shared scenario set: env vs golden model",
             "coverage": "Coverage", "formal": "Formal (SymbiYosys)", "rr": "Random regression",
             "design": "Source &amp; verification collateral", "resource": "Generic synthesis (no liberty)",
             "power": "Power &amp; area (estimate)", "perf": "Performance", "compute": "Compute",
             "ai": "AI usage", "swarm": "Swarm (kit &lt;= v0.4 rows)"}
DEFAULT_KPIS = {
    "verif": [("formal", "jobs_pass"), ("rr", "pass_rate")],
    "design": [("design", "rtl_lines"), ("design", "rtl_modules"), ("design", "sva_assert"),
               ("design", "immediate_assert"), ("design", "covergroups"), ("design", "lint_warnings"),
               ("resource", "cells"), ("resource", "flops"), ("resource", "gate_equivalents"),
               ("resource", "fmax_mhz"), ("resource", "comb_path_levels"), ("resource", "memory_bits")],
    "perf": [],
    "compute": [("compute", "wall_s"), ("compute", "core_s"), ("compute", "peak_rss_mb"),
                ("compute", "cpu_energy_wh"), ("compute", "ci_cost_usd")],
    "ai": [("ai", "tokens_per_line"), ("ai", "cost_per_line_usd"), ("ai", "run_lines_changed"),
           ("ai", "ai_lines_generated"), ("ai", "ai_lines_fixed"), ("ai", "ai_share_pct"),
           ("ai", "tokens_total"), ("ai", "cost_usd"), ("ai", "energy_wh"), ("ai", "duration_s")],
}
MAX_KPIS = 12
CSS = """
:root { color-scheme: light; --bg:#ffffff; --card:#f7f7f7; --line:#e3e3e3; --grid:#ececec;
  --text-primary:#191919; --text-secondary:#666666;
  --series-1:#257de0; --series-2:#f47230; --neutral:#a3a3a3;
  --good:#0aac23; --critical:#dc3c3d; --warning:#fbb315; --est-text:#8a5a00; --meas-text:#1b64be; }
@media (prefers-color-scheme: dark) { :root { color-scheme: dark; --bg:#121212; --card:#191919; --line:#2e2e2e;
  --grid:#262626; --text-primary:#efefef; --text-secondary:#9c9c9c; --series-1:#338ced; --series-2:#e76624;
  --neutral:#6b6b6b; --est-text:#f2b84b; --meas-text:#84b9f3; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--text-primary);
       font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
main { max-width:1180px; margin:0 auto; padding:24px 16px 56px; }
h1 { font-size:22px; margin:0 0 6px; } h2 { font-size:18px; margin:34px 0 4px; } h3 { font-size:14px; margin:18px 0 6px; }
.sub { color:var(--text-secondary); margin:0 0 10px; }
.meta { display:flex; flex-wrap:wrap; gap:6px 18px; color:var(--text-secondary); font-size:13px; margin:6px 0; }
.meta b { color:var(--text-primary); font-weight:600; }
code { font-size:12px; }
.badge { display:inline-block; padding:0 7px; border-radius:9px; font-size:11px; border:1px solid currentColor; white-space:nowrap; }
.k-measured { color:var(--meas-text); } .k-estimated { color:var(--est-text); } .k-not_attributable { color:var(--text-secondary); }
.st { font-weight:600; white-space:nowrap; } .st::before { margin-right:3px; }
.s-PASS { color:var(--good); } .s-PASS::before { content:"\\2714"; }
.s-FAIL { color:var(--critical); } .s-FAIL::before { content:"\\2716"; }
.s-NOT_RUN, .s-SKIP { color:var(--text-secondary); font-weight:400; } .s-NOT_RUN::before { content:"\\2013"; }
.banner { border:1px solid var(--line); border-left:4px solid var(--good); background:var(--card); padding:10px 14px;
          border-radius:6px; margin:14px 0; }
.banner.bad { border-left-color:var(--critical); } .banner ul { margin:6px 0 0 18px; padding:0; }
.tiles { display:flex; flex-wrap:wrap; gap:10px; margin:12px 0; }
.tile { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:8px 14px; min-width:118px; }
.tile .v { font-size:20px; font-weight:600; font-variant-numeric:tabular-nums; } .tile .l { color:var(--text-secondary); font-size:12px; }
.cards { display:grid; grid-template-columns:repeat(auto-fill,minmax(240px,1fr)); gap:10px; margin:10px 0 6px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:10px 12px 6px; }
.card .top { display:flex; justify-content:space-between; gap:8px; align-items:baseline; }
.card .n { color:var(--text-secondary); font-size:12px; overflow-wrap:anywhere; }
.card .v { font-size:22px; font-weight:600; font-variant-numeric:tabular-nums; margin-top:2px; }
.card .d { color:var(--text-secondary); font-size:12px; } .card .d.worse { color:var(--critical); font-weight:600; }
svg.spark { display:block; width:100%; height:46px; margin-top:4px; overflow:visible; }
svg.spark .ln { fill:none; stroke:var(--series-1); stroke-width:2; stroke-linejoin:round; stroke-linecap:round; }
svg.spark .ln.est { stroke:var(--series-2); stroke-dasharray:5 3; }
svg.spark .pt { fill:var(--series-1); stroke:var(--card); stroke-width:2; } svg.spark .pt.est { fill:var(--series-2); }
svg.spark .base { stroke:var(--grid); stroke-width:1; } svg.spark .hit { fill:transparent; }
.wrap { overflow-x:auto; }
table { border-collapse:collapse; width:100%; background:var(--card); border:1px solid var(--line); }
th,td { text-align:left; padding:5px 9px; border-bottom:1px solid var(--line); vertical-align:top; }
th { font-weight:600; color:var(--text-secondary); font-size:11px; text-transform:uppercase; letter-spacing:.03em; }
th.sort { cursor:pointer; user-select:none; } th.sort::after { content:" \\2195"; opacity:.5; }
td.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
td.detail { color:var(--text-secondary); font-size:12px; max-width:520px; }
td.worse { color:var(--critical); font-weight:600; }
body.hide-na tr.na { display:none; }
.controls { display:flex; flex-wrap:wrap; gap:8px 14px; align-items:center; margin:8px 0; font-size:13px; color:var(--text-secondary); }
.controls input[type=search], .controls select { font:inherit; padding:3px 6px; background:var(--bg); color:var(--text-primary);
  border:1px solid var(--line); border-radius:4px; }
svg.trend { width:100%; height:150px; display:block; }
svg.trend .p { fill:var(--good); } svg.trend .f { fill:var(--critical); } svg.trend .n { fill:var(--neutral); }
svg.trend text { fill:var(--text-secondary); font-size:10px; } svg.trend .ax { stroke:var(--grid); }
.legend { display:flex; gap:14px; font-size:12px; color:var(--text-secondary); margin:4px 0; }
.legend i { display:inline-block; width:10px; height:10px; border-radius:2px; margin-right:4px; vertical-align:-1px; }
#tip { position:fixed; pointer-events:none; background:var(--text-primary); color:var(--bg); font-size:12px; padding:4px 8px;
       border-radius:4px; display:none; z-index:9; max-width:320px; }
"""
JS = r"""
(function(){
  var tip=document.getElementById('tip');
  document.addEventListener('mouseover',function(e){var t=e.target.closest('[data-tip]');
    if(!t){tip.style.display='none';return;} tip.textContent=t.getAttribute('data-tip'); tip.style.display='block';});
  document.addEventListener('mousemove',function(e){tip.style.left=(e.clientX+12)+'px'; tip.style.top=(e.clientY+12)+'px';});
  var na=document.getElementById('na'); if(na){na.addEventListener('change',function(){
    document.body.classList.toggle('hide-na',!na.checked);});}
  var q=document.getElementById('hq'), tr=document.getElementById('htrig'), tb=document.querySelector('#hist tbody');
  function filt(){var s=(q.value||'').toLowerCase(), g=tr.value, n=0;
    tb.querySelectorAll('tr').forEach(function(r){var ok=(!s||r.textContent.toLowerCase().indexOf(s)>=0)&&(!g||r.dataset.trig===g);
      r.style.display=ok?'':'none'; if(ok)n++;}); document.getElementById('hn').textContent=n+' run(s) shown';}
  if(q){q.addEventListener('input',filt); tr.addEventListener('change',filt);}
  document.querySelectorAll('table.sortable th.sort').forEach(function(th,i){th.addEventListener('click',function(){
    var t=th.closest('table'), b=t.tBodies[0], rows=Array.prototype.slice.call(b.rows), idx=th.cellIndex,
        dir=th.dataset.dir==='asc'?'desc':'asc'; th.dataset.dir=dir;
    rows.sort(function(a,c){var x=a.cells[idx].dataset.v||a.cells[idx].textContent, y=c.cells[idx].dataset.v||c.cells[idx].textContent,
      nx=parseFloat(x), ny=parseFloat(y), r=(!isNaN(nx)&&!isNaN(ny))?nx-ny:x.localeCompare(y); return dir==='asc'?r:-r;});
    rows.forEach(function(r){b.appendChild(r);});});});
})();
"""


def esc(s):
    return html.escape("" if s is None else str(s))


def fmt(v, unit=None):
    if v is None:
        return "&mdash;"
    a = abs(v)
    if a >= 1e6:
        s = f"{v / 1e6:.2f}M"
    elif a >= 1e4:
        s = f"{v / 1e3:.1f}k"
    elif float(v).is_integer():
        s = f"{int(v):,}"
    elif a >= 100:
        s = f"{v:,.1f}"
    else:
        s = f"{v:.3g}" if a < 1 else f"{v:,.2f}".rstrip("0").rstrip(".")
    return s + (f" {esc(unit)}" if unit else "")


def prev_map(con, rid, branch, depth=20):
    """{(cat, scope, name): (value, status, run_id)} from the newest earlier run on the same branch having it."""
    out = {}
    for (pr,) in con.execute("SELECT run_id FROM runs WHERE run_id<? AND git_branch IS ? ORDER BY run_id DESC LIMIT ?",
                             (rid, branch, depth)):
        for cat, sc, name, v, st in con.execute("SELECT category, scope, name, value, status FROM metrics WHERE run_id=? "
                                                "AND kind!='not_attributable'", (pr,)):
            out.setdefault((cat, sc or "", name), (v, st, pr))
    return out


def delta(cur, prev):
    if cur is None or prev is None:
        return ""
    if prev == 0:
        return "no change" if cur == 0 else f"from 0"
    pct = 100.0 * (cur - prev) / abs(prev)
    return "no change" if abs(pct) < 0.05 else f"{pct:+.1f}%"


def series(con, cat, scope, name, runs):
    q = ("SELECT value, kind FROM metrics WHERE run_id=? AND category=? AND scope=? AND name=? "
         "AND kind!='not_attributable' AND value IS NOT NULL LIMIT 1")
    return [(rid, ts, con.execute(q, (rid, cat, scope, name)).fetchone()) for rid, ts in runs]


def sparkline(pts, unit):
    """pts: [(run_id, ts, (value, kind) | None)] oldest -> newest.  One series: no legend (the card title names it)."""
    have = [(i, p[2]) for i, p in enumerate(pts) if p[2]]
    if len(have) < 2:
        return "<svg class='spark' viewBox='0 0 240 46'><line class='base' x1='0' y1='40' x2='240' y2='40'/>" + \
               "<text x='0' y='28' fill='currentColor' font-size='11' opacity='.6'>trend after a second run</text></svg>"
    vals = [h[1][0] for h in have]
    lo, hi = min(vals), max(vals)
    if hi == lo:
        lo, hi = lo - 1, hi + 1
    W, H, P = 240.0, 46.0, 5.0
    n = max(len(pts) - 1, 1)
    X = lambda i: P + (W - 2 * P) * i / n
    Y = lambda v: H - P - (H - 2 * P) * (v - lo) / (hi - lo)
    parts = [f"<line class='base' x1='{P}' y1='{H - P}' x2='{W - P}' y2='{H - P}'/>"]
    seg, segs = [], []
    last_i = None
    for i, (v, k) in have:
        if last_i is not None and i != last_i + 1:      # a run without the metric: break the line, never bridge it
            segs.append(seg)
            seg = []
        seg.append((i, v, k))
        last_i = i
    segs.append(seg)
    for s in segs:
        if len(s) > 1:
            est = all(k == "estimated" for _, _, k in s)
            parts.append(f"<polyline class='ln{' est' if est else ''}' points='"
                         + " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v, _ in s) + "'/>")
    for i, (v, k) in have:
        rid, ts = pts[i][0], pts[i][1]
        tip = f"run {rid} · {ts[:16]} · {fmt(v, unit)} ({k})".replace("&mdash;", "-")
        last = i == have[-1][0]
        if last:
            parts.append(f"<circle class='pt{' est' if k == 'estimated' else ''}' cx='{X(i):.1f}' cy='{Y(v):.1f}' r='4'/>")
        parts.append(f"<circle class='hit' cx='{X(i):.1f}' cy='{Y(v):.1f}' r='9' data-tip='{esc(tip)}'/>")
    return f"<svg class='spark' viewBox='0 0 {W:.0f} {H:.0f}' preserveAspectRatio='none' role='img'>{''.join(parts)}</svg>"


def kpi_rows(con, rid, dom, cats, cfg):
    want = list(DEFAULT_KPIS.get(dom, []))
    if dom == "verif":
        hc = cfg.get("headline_coverage")
        covs = [r[0] for r in con.execute("SELECT name FROM metrics WHERE run_id=? AND category='coverage' AND unit='%' "
                                          "AND value IS NOT NULL AND scope='' ORDER BY rowid", (rid,))]
        if hc in covs:
            covs.remove(hc)
            covs.insert(0, hc)
        want = [("coverage", c) for c in covs[:3]] + want
    for k in cfg.get("kpis", []):
        if k[0] in cats and (k[0], k[1]) not in want:
            want.append((k[0], k[1]))
    out = []
    for cat, name in want:
        row = con.execute("SELECT category, scope, name, value, unit, kind, status FROM metrics WHERE run_id=? AND "
                          "category=? AND name=? AND scope='' AND value IS NOT NULL LIMIT 1", (rid, cat, name)).fetchone()
        if row:
            out.append(row)
    return out[:MAX_KPIS]


def domain_html(con, rid, branch, dom, title, desc, cats, cfg, prev, runs, regkeys):
    present = [c for (c,) in con.execute("SELECT DISTINCT category FROM metrics WHERE run_id=?", (rid,)) if c in cats]
    if not present:
        return ""
    out = [f"<h2 id='{dom}'>{title}</h2><p class='sub'>{desc}</p>"]
    kp = kpi_rows(con, rid, dom, cats, cfg)
    if kp:
        out.append("<div class='cards'>")
        for cat, sc, name, v, unit, kind, st in kp:
            pv = prev.get((cat, "", name))
            d = delta(v, pv[0] if pv else None)
            worse = (cat, "", name) in regkeys
            out.append(f"<div class='card'><div class='top'><span class='n'>{esc(name)}</span>"
                       f"<span class='badge k-{kind}'>{kind.replace('_', ' ')}</span></div>"
                       f"<div class='v'>{fmt(v, unit)}</div>"
                       f"<div class='d{' worse' if worse else ''}'>{esc(d) + ' vs previous' if d else 'first value'}"
                       f"{' &middot; regression' if worse else ''}</div>"
                       f"{sparkline(series(con, cat, '', name, runs), unit)}</div>")
        out.append("</div>")
    if dom == "ai":
        out.append(model_table(con, rid))
    sect = dict((s[0], s[1]) for s in cfg.get("sections", []))
    for cat in [c for c in cats if c in present]:
        rows = con.execute("SELECT scope, name, value, unit, status, kind, source, detail FROM metrics WHERE run_id=? "
                           "AND category=? ORDER BY (scope != ''), scope, rowid", (rid, cat)).fetchall()
        out.append(f"<h3>{sect.get(cat) or CAT_TITLE.get(cat) or esc(cat)}</h3>")
        out.append("<div class='wrap'><table><thead><tr><th>Scope</th><th>Metric</th><th>Value</th><th>vs prev</th>"
                   "<th>Status</th><th>Kind</th><th>Source / why not attributable</th></tr></thead><tbody>")
        for sc, name, v, unit, st, kind, source, detail in rows:
            pv = prev.get((cat, sc or "", name))
            d = delta(v, pv[0] if pv else None) if kind != "not_attributable" else ""
            worse = (cat, sc or "", name) in regkeys
            stc = f"<span class='st s-{esc(st)}'>{esc(st.replace('_', ' '))}</span>" if st else ""
            src, det = esc(source), esc(detail)
            out.append(f"<tr class='{'na' if kind == 'not_attributable' else ''}'><td>{esc(sc) or '&mdash;'}</td>"
                       f"<td><code>{esc(name)}</code></td><td class='num'>{fmt(v, unit)}</td>"
                       f"<td class='num{' worse' if worse else ''}'>{esc(d)}</td><td>{stc}</td>"
                       f"<td><span class='badge k-{kind}'>{kind.replace('_', ' ')}</span></td>"
                       f"<td class='detail'>{src}{'<br>' if src and det else ''}{det}</td></tr>")
        out.append("</tbody></table></div>")
    return "\n".join(out)


def model_table(con, rid):
    """One row per model: what it cost and what it produced, for cost-usage comparisons."""
    cols = ["tokens_input", "tokens_output", "tokens_cache_read", "tokens_total", "cost_usd", "tokens_per_line",
            "cost_per_line_usd", "energy_wh"]
    models = [m for (m,) in con.execute("SELECT DISTINCT scope FROM metrics WHERE run_id=? AND category='ai' AND "
                                        "scope!='' AND scope NOT LIKE 'trailer:%' ORDER BY scope", (rid,))]
    trailers = con.execute("SELECT scope, MAX(CASE WHEN name='ai_commits' THEN value END), "
                           "MAX(CASE WHEN name='ai_lines_generated' THEN value END), "
                           "MAX(CASE WHEN name='ai_lines_fixed' THEN value END) FROM metrics WHERE run_id=? AND "
                           "category='ai' AND scope LIKE 'trailer:%' GROUP BY scope ORDER BY scope", (rid,)).fetchall()
    if not models and not trailers:
        return ""
    out = ["<h3>AI usage by model</h3>"]
    if models:
        out.append("<div class='wrap'><table><thead><tr><th>Model (CLI)</th>" + "".join(
            f"<th>{c.replace('_', ' ')}</th>" for c in cols) + "</tr></thead><tbody>")
        for m in models:
            vals = dict(con.execute("SELECT name, value FROM metrics WHERE run_id=? AND category='ai' AND scope=?",
                                    (rid, m)).fetchall())
            out.append(f"<tr><td><code>{esc(m)}</code></td>" + "".join(
                f"<td class='num'>{fmt(vals.get(c))}</td>" for c in cols) + "</tr>")
        out.append("</tbody></table></div>")
    if trailers:
        out.append("<p class='sub'>Commits since the previous collection, by the model named in their "
                   "<code>Co-Authored-By</code> trailer (a repo convention, not proof of the model that ran).</p>"
                   "<div class='wrap'><table><thead><tr><th>Trailer model</th><th>commits</th><th>lines generated</th>"
                   "<th>lines fixed</th></tr></thead><tbody>")
        for sc, n, g, fx in trailers:
            out.append(f"<tr><td>{esc(sc.split(': ', 1)[-1])}</td><td class='num'>{fmt(n)}</td>"
                       f"<td class='num'>{fmt(g)}</td><td class='num'>{fmt(fx)}</td></tr>")
        out.append("</tbody></table></div>")
    return "\n".join(out)


def counts(con, rid, cat=None):
    q = "SELECT status, COUNT(*) FROM metrics WHERE run_id=? AND status IS NOT NULL"
    a = [rid]
    if cat:
        q += " AND category=?"
        a.append(cat)
    return dict(con.execute(q + " GROUP BY status", a).fetchall())


def headline_cov(con, rid, cfg):
    name = cfg.get("headline_coverage")
    q = ("SELECT value FROM metrics WHERE run_id=? AND name=? AND value IS NOT NULL", (rid, name)) if name else \
        ("SELECT value FROM metrics WHERE run_id=? AND category='coverage' AND unit='%' AND value IS NOT NULL "
         "ORDER BY rowid LIMIT 1", (rid,))
    row = con.execute(*q).fetchone()
    return row[0] if row else None


def scalar(con, rid, cat, name):
    row = con.execute("SELECT value FROM metrics WHERE run_id=? AND category=? AND name=? AND scope='' "
                      "AND value IS NOT NULL LIMIT 1", (rid, cat, name)).fetchone()
    return row[0] if row else None


def trend(con, n=40):
    runs = [r[0] for r in con.execute("SELECT run_id FROM runs ORDER BY run_id DESC LIMIT ?", (n,))][::-1]
    if len(runs) < 2:
        return "<p class='sub'>The status trend appears after the second run.</p>"
    W, H, L, B = 1000.0, 150.0, 34.0, 18.0
    data = [(rid, counts(con, rid)) for rid in runs]
    top = max(sum(c.get(k, 0) for k in ("PASS", "FAIL", "NOT_RUN")) for _, c in data) or 1
    bw = (W - L - 4) / len(data)
    parts = [f"<line class='ax' x1='{L}' y1='{H - B}' x2='{W}' y2='{H - B}'/>",
             f"<text x='{L - 4}' y='{H - B}' text-anchor='end'>0</text>",
             f"<text x='{L - 4}' y='12' text-anchor='end'>{top}</text>",
             f"<line class='ax' x1='{L}' y1='8' x2='{W}' y2='8' stroke-dasharray='2 3'/>"]
    for i, (rid, c) in enumerate(data):
        x, y = L + i * bw + 1, H - B
        for k, cls in (("PASS", "p"), ("FAIL", "f"), ("NOT_RUN", "n")):
            h = (H - B - 8) * c.get(k, 0) / top
            if h >= 1:
                y -= h
                parts.append(f"<rect class='{cls}' x='{x:.1f}' y='{y + 1:.1f}' width='{max(bw - 2, 1):.1f}' "
                             f"height='{max(h - 2, 1):.1f}' rx='2' data-tip='run {rid}: {c.get(k, 0)} {k.replace('_', ' ')}'/>")
        if i in (0, len(data) - 1) or len(data) <= 12:
            parts.append(f"<text x='{x + bw / 2:.1f}' y='{H - 4}' text-anchor='middle'>{rid}</text>")
    return ("<div class='legend'><span><i style='background:var(--good)'></i>PASS rows</span>"
            "<span><i style='background:var(--critical)'></i>FAIL rows</span>"
            "<span><i style='background:var(--neutral)'></i>not run</span><span>x: run id</span></div>"
            f"<svg class='trend' viewBox='0 0 {W:.0f} {H:.0f}' preserveAspectRatio='none' role='img'>{''.join(parts)}</svg>")


def history(con, cfg):
    cols = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
    runs = con.execute("SELECT run_id, ts_utc, git_sha, git_branch, git_dirty, note, host, "
                       f"{'trig' if 'trig' in cols else 'NULL'}, {'regressions' if 'regressions' in cols else 'NULL'} "
                       "FROM runs ORDER BY run_id DESC").fetchall()
    trigs = sorted({(r[7] or ("railway" if (r[6] or "").startswith("railway/") else "local")) for r in runs})
    out = ["<div class='controls'><input type='search' id='hq' placeholder='filter: sha, branch, note...'>"
           "<label>trigger <select id='htrig'><option value=''>all</option>"
           + "".join(f"<option>{esc(t)}</option>" for t in trigs) + f"</select></label><span id='hn'>{len(runs)} run(s) shown</span></div>",
           "<div class='wrap'><table id='hist' class='sortable'><thead><tr>"
           + "".join(f"<th class='sort'>{h}</th>" for h in ("Run", "UTC", "Trigger", "Commit", "Branch", "PASS", "FAIL",
                                                           "Not run", "Coverage %", "Flow wall s", "Regr.", "Note"))
           + "</tr></thead><tbody>"]
    for rid, ts, sha, br, dirty, note, host, trig, regs in runs:
        trig = trig or ("railway" if (host or "").startswith("railway/") else "local")
        c = counts(con, rid)
        cov = headline_cov(con, rid, cfg)
        wall = scalar(con, rid, "compute", "wall_s")
        if wall is None:
            wall = con.execute("SELECT SUM(value) FROM metrics WHERE run_id=? AND category='flow'", (rid,)).fetchone()[0]
        out.append(f"<tr data-trig='{esc(trig)}'><td class='num' data-v='{rid}'>{rid}</td><td style='white-space:nowrap'>{esc(ts.replace('T', ' ').rstrip('Z'))}</td>"
                   f"<td>{esc(trig)}</td><td><code>{esc(sha)}</code>{' (dirty)' if dirty else ''}</td><td>{esc(br)}</td>"
                   f"<td class='num' data-v='{c.get('PASS', 0)}'>{c.get('PASS', 0)}</td>"
                   f"<td class='num{' worse' if c.get('FAIL') else ''}' data-v='{c.get('FAIL', 0)}'>{c.get('FAIL', 0)}</td>"
                   f"<td class='num' data-v='{c.get('NOT_RUN', 0)}'>{c.get('NOT_RUN', 0)}</td>"
                   f"<td class='num' data-v='{cov if cov is not None else -1}'>{fmt(cov)}</td>"
                   f"<td class='num' data-v='{wall if wall is not None else -1}'>{fmt(wall)}</td>"
                   f"<td class='num{' worse' if regs else ''}' data-v='{regs or 0}'>{'' if regs is None else regs}</td>"
                   f"<td class='detail'>{esc(note)}{' &middot; ' + esc(host) if (host or '').startswith('railway/') else ''}</td></tr>")
    out.append("</tbody></table></div>")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(HERE, "metrics.db"))
    ap.add_argument("--out", default=os.path.join(HERE, "dashboard.html"))
    ap.add_argument("--runs", type=int, default=30, help="runs shown in each sparkline")
    a = ap.parse_args()
    if not os.path.exists(a.db):
        print(f"dashboard: {a.db} not found; run `make metrics` first")
        return 1
    cfgp = os.path.join(HERE, "metrics.json")
    cfg = json.load(open(cfgp)) if os.path.exists(cfgp) else {}
    coeff = collect.load_coeff()
    con = collect.open_db(a.db)                  # also migrates a v1 database in place (rows kept)
    q = "SELECT run_id, ts_utc, git_sha, git_branch, git_dirty, host, tools, note FROM runs "
    # headline = the newest run by its own timestamp, wherever it ran (local, CI, Railway import): an imported
    # Railway run gets a new run_id when it is merged, so run_id order is import order, not run order
    last = con.execute(q + "ORDER BY ts_utc DESC, run_id DESC LIMIT 1").fetchone()
    if not last:
        print("dashboard: no runs in the database")
        return 1
    rid, ts, sha, br, dirty, host, tools, note = last
    ext = con.execute("SELECT trig, runner, runner_vcpu, runner_ram_mb, collector_ver FROM runs WHERE run_id=?",
                      (rid,)).fetchone()
    tools = json.loads(tools or "{}")
    title = cfg.get("title_html") or esc(cfg.get("title") or os.path.basename(ROOT))
    runs = con.execute("SELECT run_id, ts_utc FROM runs WHERE git_branch IS ? AND run_id<=? ORDER BY run_id DESC LIMIT ?",
                       (br, rid, a.runs)).fetchall()[::-1]
    scope_txt = "on this branch"
    if len(runs) < 2:                            # a new branch: trend over every run rather than an isolated point
        runs = con.execute("SELECT run_id, ts_utc FROM runs WHERE run_id<=? ORDER BY run_id DESC LIMIT ?",
                           (rid, a.runs)).fetchall()[::-1]
        scope_txt = "(all branches: fewer than 2 on this one)"
    prev = prev_map(con, rid, br)
    regs = collect.regressions(con, rid, coeff)
    regkeys = {(c, s or "", n) for c, s, n, *_ in regs}
    c = counts(con, rid)
    fl = counts(con, rid, "flow")
    wall = scalar(con, rid, "compute", "wall_s")
    if wall is None:                             # a v1 run: no compute rows, sum the flow rows
        wall = con.execute("SELECT SUM(value) FROM metrics WHERE run_id=? AND category='flow'", (rid,)).fetchone()[0]
    fj = (scalar(con, rid, "formal", "jobs_pass"), scalar(con, rid, "formal", "jobs_run"))
    tok = scalar(con, rid, "ai", "tokens_total")
    cov = headline_cov(con, rid, cfg)
    band = coeff.get("regression", {}).get("dead_band_pct", 2.0)
    body = [f"<h1>{title} &mdash; DV metrics</h1>",
            "<p class='sub'>Design, verification, compute and AI numbers per run.  Self-contained: CSS, SVG and script "
            "are inline; nothing is fetched.  Generated by <code>metrics/dashboard.py</code> (dv-swarm-kit) from "
            "<code>metrics/metrics.db</code>.  Not on the gate.</p>",
            "<div class='meta'>" + "".join(f"<span>{k} <b>{v}</b></span>" for k, v in [
                ("run", f"#{rid}"), ("commit", f"<code>{esc(sha or '?')}</code>{' (dirty)' if dirty else ''}"),
                ("branch", esc(br or "?")), ("when", esc(ts)), ("trigger", esc((ext or [None])[0] or "local")),
                ("runner", esc(f"{ext[1]}, {ext[2]} vCPU, {ext[3]} MiB" if ext and ext[1] else host or "?")),
                ("collector", esc((ext and ext[4]) or "1.x")), ("history", f"{len(runs)} run(s) {scope_txt}")]) + "</div>",
            ("<div class='meta'>" + "".join(f"<span>{esc(k)} <code>{esc(v)}</code></span>" for k, v in tools.items())
             + "</div>") if tools else "",
            f"<div class='meta'>{esc(note)}</div>" if note else "",
            "<div class='controls'><span class='badge k-measured'>measured</span> read from a real artifact of the run "
            "<span class='badge k-estimated'>estimated</span> modeled from measured inputs &times; a documented "
            "coefficient (<code>metrics/coefficients*.json</code>) <span class='badge k-not_attributable'>not attributable"
            "</span> no data source &mdash; the reason is recorded, never a number"
            "<label><input type='checkbox' id='na' checked> show not-attributable rows</label></div>"]
    if regs:
        items = "".join(f"<li><code>{esc(cat)}/{esc(sc) + '/' if sc else ''}{esc(n)}</code>: {fmt(pv, u)} &rarr; "
                        f"{fmt(v, u)}{f' ({p:+.1f}%)' if p is not None else ''} &middot; {esc(why)}</li>"
                        for cat, sc, n, v, pv, p, u, why in regs[:40])
        body.append(f"<div class='banner bad'><b>{len(regs)} advisory regression flag(s)</b> vs the previous run on "
                    f"<code>{esc(br)}</code> (dead band {band}%, direction policy in coefficients "
                    f"<code>regression</code>).  Advisory: nothing gates on this.<ul>{items}</ul></div>")
    else:
        body.append(f"<div class='banner'><b>No regressions</b> vs the previous run on <code>{esc(br)}</code> "
                    f"(dead band {band}%).</div>")
    tiles = [("PASS rows", f"<span class='st s-PASS'>{c.get('PASS', 0)}</span>"),
             ("FAIL rows", f"<span class='st s-FAIL'>{c.get('FAIL', 0)}</span>" if c.get("FAIL") else "0"),
             ("Not run", str(c.get("NOT_RUN", 0))),
             ("Flows PASS", f"{fl.get('PASS', 0)} / {sum(fl.values())}" if fl else "&mdash;"),
             ("Flow wall time", fmt(wall, "s")), ("Headline coverage", fmt(cov, "%")),
             ("Formal jobs PASS", f"{int(fj[0])} / {int(fj[1])}" if fj[1] else "&mdash;"),
             ("Swarm tokens", fmt(tok))]
    body.append("<div class='tiles'>" + "".join(f"<div class='tile'><div class='v'>{v}</div><div class='l'>{l}</div></div>"
                                                for l, v in tiles) + "</div>")
    nav = " &middot; ".join(f"<a href='#{d}'>{t}</a>" for d, t, _, cats in DOMAINS
                            if con.execute(f"SELECT 1 FROM metrics WHERE run_id=? AND category IN ({','.join('?' * len(cats))}) LIMIT 1",
                                           [rid] + cats).fetchone())
    body.append(f"<div class='meta'>{nav} &middot; <a href='#trend'>Trend</a> &middot; <a href='#history'>History</a></div>")
    known = set()
    for dom, t, desc, cats in DOMAINS:
        known |= set(cats)
        body.append(domain_html(con, rid, br, dom, t, desc, cats, cfg, prev, runs, regkeys))
    extra = [x for (x,) in con.execute("SELECT DISTINCT category FROM metrics WHERE run_id=? ORDER BY category", (rid,))
             if x not in known]
    if extra:
        body.append(domain_html(con, rid, br, "other", "Other", "Repo-specific categories.", extra, cfg, prev, runs, regkeys))
    body += ["<h2 id='trend'>Status trend</h2>", trend(con), "<h2 id='history'>Run history</h2>",
             "<p class='sub'>Every run in the database: local, CI, swarm, and Railway batch runs imported from the "
             "<code>metrics-data</code> branch (<code>make railway-import</code>).  Click a heading to sort.</p>",
             history(con, cfg)]
    page = ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{esc(cfg.get('title') or os.path.basename(ROOT))} DV metrics</title><style>{CSS}</style></head>"
            "<body><main>" + "\n".join(x for x in body if x) + f"</main><div id='tip'></div><script>{JS}</script>"
            "</body></html>\n")
    assert "<script src" not in page and "<link " not in page, "dashboard must be self-contained (nothing fetched)"
    with open(a.out, "w") as fh:
        fh.write(page)
    print(f"dashboard: wrote {os.path.relpath(a.out, ROOT)} (run {rid}; {len(regs)} advisory regression flag(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
