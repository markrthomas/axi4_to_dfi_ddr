#!/usr/bin/env python3
"""Collect one run's DV metrics into metrics/metrics.db (schema.sql).
[swarm-kit: shared file, do not fork per repo; repo specifics live in metrics/metrics.json + metrics/collect_local.py]

  collect.py [--run FLOW,...] [--note TEXT] [--db PATH]   one run: time the flows, then parse artifacts
  collect.py --rr-run DIR                 (re)write the 'rr' rows of the latest local run from a random-regression run
  collect.py --power-into-latest          (re)write the 'power' rows of the latest run (repo hook `power` only)
  collect.py --import-dir DIR             merge Railway runs (DIR/runs/*/metrics.db from the metrics-data branch)
  collect.py --init                       write a starter metrics/metrics.json from .claude/swarm.env (if absent)

Doctrine (identical in every repo):
  * every value is kind=measured (read from an artifact of this run), estimated (computed from design parameters
    or a pre-synthesis elaboration) or not_attributable (no data source: value NULL, `detail` says why);
  * an artifact that is missing is recorded as NOT_RUN - never filled in; a skip is not a pass;
  * metrics are NOT on the gate: this runs after (or around) the repo's own make targets and never makes a DV env
    do extra work to produce a number.

--run   runs each listed root make target, wall-clock timed (category flow, PASS/FAIL), its output captured to
        metrics/_capture/flow-<target>.log and scanned for standard summaries (cocotb TESTS=/PASS=/FAIL=, UVM report
        summary, pytest, Bazel).  Without --run only artifacts already on disk are read (they may be stale).
Generic artifact discovery (switch any off with "auto": {"<name>": false} in metrics.json):
  design    RTL files / lines / modules under RTL_DIR; concurrent (SVA) + immediate assert/assume/cover and
            covergroups across the repo (static counts, measured)
  formal    every *.sby (not the _*.sby tool-adapted copies): its [tasks] -> <dir>/[_]<base>_<task>/status (or
            <dir>/[_]<base>/status) -> PASS/FAIL/NOT_RUN
  junit     JUnit XML (cocotb results.xml, pytest --junitxml) -> tests / failures per file
  lcov      lcov *.info -> line % and branch % (Verilator --coverage, cocotb + lcov)
  resource  yosys coarse elaboration of DUT_TOP -> flop / memory bits, coarse cells (estimated)
  swarm     docker/last-run-metrics.json -> tokens per model of the last swarm run
Repo-specific rows: metrics.json `tests` (log + PASS regex), `extract` (regex on a file), `json` (a key of a JSON
file), `estimates` (design-parameter rows, kind=estimated), `gaps` (not_attributable rows), and an optional
metrics/collect_local.py with collect(r, ctx) [and power(r, ctx)].
"""
import argparse
import datetime
import glob
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB = os.path.join(HERE, "metrics.db")
SCHEMA = os.path.join(HERE, "schema.sql")
CONFIG = os.path.join(HERE, "metrics.json")
CAPTURE = os.path.join(HERE, "_capture")
SKIP_DIRS = {".git", "node_modules", "obj_dir", "__pycache__", ".bazel", "bazel-out", "_capture", "target",
             ".railway-import", "build", "sim_build_x4", ".venv", "venv"}
FLOW_TIMEOUT = int(os.environ.get("METRICS_FLOW_TIMEOUT", "2700"))   # seconds per flow (default 45 min)


# --------------------------------------------------------------------------------------------------- helpers
def rel(p):
    return p if os.path.isabs(p) else os.path.join(ROOT, p)


def relpath(p):
    return os.path.relpath(p, ROOT)


def sh(cmd, timeout=60):
    try:
        return subprocess.run(cmd, shell=True, cwd=ROOT, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


def profile():
    """.claude/swarm.env as a dict (environment variables win, as in docker/profile.sh)."""
    d = {}
    p = rel(".claude/swarm.env")
    if os.path.exists(p):
        for line in open(p):
            m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line.rstrip("\n"))
            if not m:
                continue
            v = m.group(2)
            v = re.sub(r"\s+#.*$", "", v) if not v.startswith(('"', "'")) else v
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            elif v.startswith(('"', "'")):          # quoted value followed by a comment
                q = v[0]
                v = v[1:v.index(q, 1)] if q in v[1:] else v[1:]
            d[m.group(1)] = v
    for k in list(d):
        if k in os.environ:
            d[k] = os.environ[k]
    return d


def load_config():
    if os.path.exists(CONFIG):
        with open(CONFIG) as fh:
            return json.load(fh)
    return {}


def walk(patterns, roots=None):
    """Files under the repo matching any fnmatch pattern (basename), skipping build/VCS dirs."""
    import fnmatch
    out = []
    for top in roots or [ROOT]:
        top = rel(top)
        if not os.path.isdir(top):
            continue
        for dp, dns, fns in os.walk(top):
            dns[:] = [d for d in dns if d not in SKIP_DIRS and not d.startswith("bazel-")]
            for f in fns:
                if any(fnmatch.fnmatch(f, pat) for pat in patterns):
                    out.append(os.path.join(dp, f))
    return sorted(out)


def tool_versions():
    v = {}
    for name, cmd in [("iverilog", "iverilog -V 2>&1 | head -1"), ("verilator", "verilator --version"),
                      ("yosys", "yosys -V"), ("sby", "sby --version 2>/dev/null || (command -v sby >/dev/null && echo present)"),
                      ("python", "python3 --version"),
                      ("cocotb", "python3 -c 'import cocotb;print(cocotb.__version__)' 2>/dev/null")]:
        exe = "python3" if name in ("python", "cocotb") else name
        out = sh(cmd) if shutil.which(exe) else ""
        v[name] = out.splitlines()[0] if out else "not found"
    return v


class Run:
    def __init__(self, con, run_id):
        self.con, self.run_id, self.n = con, run_id, 0

    def add(self, category, name, value=None, unit=None, kind="measured", status=None, source=None, detail=None):
        assert kind in ("measured", "estimated", "not_attributable")
        if kind == "not_attributable":
            value = None
        self.con.execute("INSERT INTO metrics VALUES (?,?,?,?,?,?,?,?,?)",
                         (self.run_id, category, name, value, unit, status, kind, source, detail))
        self.n += 1


class Ctx:
    """What a repo's metrics/collect_local.py gets: paths, profile, config and the helpers above."""
    def __init__(self, cfg, prof, ran_flows):
        self.root, self.cfg, self.profile, self.ran_flows = ROOT, cfg, prof, ran_flows
        self.rel, self.relpath, self.sh, self.walk = rel, relpath, sh, walk


def auto_on(cfg, name, default=True):
    return bool(cfg.get("auto", {}).get(name, default))


# --------------------------------------------------------------------------------------------------- flows
SUMMARY_RX = [
    # (label, regex, groups -> (total, fail))  every occurrence in the log is summed
    ("cocotb", re.compile(r"TESTS=(\d+)\s+PASS=(\d+)\s+FAIL=(\d+)(?:\s+SKIP=(\d+))?"),
     lambda m: (int(m.group(1)), int(m.group(3)))),
    ("pytest", re.compile(r"^=+ (?:(\d+) failed, )?(\d+) passed.*? in [\d.]+s", re.M),
     lambda m: (int(m.group(2)) + int(m.group(1) or 0), int(m.group(1) or 0))),
    ("pytest", re.compile(r"^=+ (\d+) failed(?:, (\d+) passed)?.*? in [\d.]+s", re.M),
     lambda m: (int(m.group(1)) + int(m.group(2) or 0), int(m.group(1)))),
    ("bazel", re.compile(r"Executed \d+ out of (\d+) tests?: (?:(\d+) tests? pass)?(?:.*?(\d+) fails?)?"),
     lambda m: (int(m.group(1)), int(m.group(3) or 0))),
]
UVM_RX = re.compile(r"UVM_(ERROR|FATAL)\s*:\s*(\d+)")


def scan_flow_log(r, flow, log):
    txt = open(log, errors="replace").read()
    src = relpath(log)
    for label in dict.fromkeys(x[0] for x in SUMMARY_RX):
        tot = fail = hits = 0
        for lab, rx, f in SUMMARY_RX:
            if lab != label:
                continue
            for m in rx.finditer(txt):
                t, fl = f(m)
                tot, fail, hits = tot + t, fail + fl, hits + 1
        if hits:
            r.add("test", f"{flow}:{label}", float(tot), "tests", "measured", "FAIL" if fail else "PASS", src,
                  f"{tot - fail}/{tot} passed over {hits} summary line(s) in the captured log")
    # UVM: one "--- UVM Report Summary ---" per simulation; the severity lines after it are the counts
    blocks = txt.split("--- UVM Report Summary ---")[1:]
    if blocks:
        err = fat = 0
        for b in blocks:
            c = dict((k, int(v)) for k, v in UVM_RX.findall(b[:2000]))
            err, fat = err + c.get("ERROR", 0), fat + c.get("FATAL", 0)
        r.add("test", f"{flow}:uvm", float(len(blocks)), "sims", "measured", "FAIL" if err or fat else "PASS", src,
              f"UVM_ERROR={err} UVM_FATAL={fat} over {len(blocks)} report summary block(s)")


def run_flows(r, flows):
    """Run each root make target, timed.  A flow that exceeds FLOW_TIMEOUT is killed (the whole process group, so
    simulator children go too) and recorded FAIL - a hung flow must not hold a container (and its bill) forever."""
    os.makedirs(CAPTURE, exist_ok=True)
    for f in flows:
        print(f"collect: make {f}: started (timeout {FLOW_TIMEOUT} s)", flush=True)
        log = os.path.join(CAPTURE, "flow-" + re.sub(r"[^A-Za-z0-9_.-]", "_", f) + ".log")
        t0 = time.monotonic()
        with open(log, "w") as fh:
            p = subprocess.Popen(["make", f], cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, text=True,
                                 start_new_session=True)
            timed_out = False
            try:
                p.wait(timeout=FLOW_TIMEOUT)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(p.pid, 9)
                except ProcessLookupError:
                    pass
                p.wait()
        dt = time.monotonic() - t0
        st = "PASS" if (p.returncode == 0 and not timed_out) else "FAIL"
        detail = None
        if st == "FAIL":
            tail = open(log, errors="replace").read()[-800:]
            detail = (f"TIMEOUT after {FLOW_TIMEOUT} s (killed); " if timed_out else f"exit {p.returncode}; ") + tail
        r.add("flow", f"make {f}", round(dt, 2), "s", "measured", st, "wall clock around `make`", detail)
        scan_flow_log(r, f, log)
        print(f"collect: make {f}: {st}{' (TIMEOUT)' if timed_out else ''} in {dt:.1f} s", flush=True)


# --------------------------------------------------------------------------------------------------- generic artifacts
HDL_EXT = (".sv", ".v", ".svh", ".vh")
SRC_EXT = HDL_EXT + (".scala", ".vhd", ".vhdl")


def design(r, cfg, prof):
    rtl_dir = cfg.get("rtl", {}).get("dir") or prof.get("RTL_DIR", "rtl")
    files = [p for p in walk(["*" + e for e in SRC_EXT], [rtl_dir])]
    if not files:
        r.add("design", "rtl_files", kind="not_attributable", source=rtl_dir, detail=f"no HDL sources under {rtl_dir}/")
    else:
        lines = mods = 0
        for p in files:
            for ln in open(p, errors="replace"):
                s = ln.strip()
                if s and not s.startswith(("//", "*", "/*")):
                    lines += 1
                if re.match(r"\s*(module|class)\s+\w", ln) and not re.match(r"\s*class\s+\w+\s*;", ln):
                    mods += 1
        langs = sorted({os.path.splitext(p)[1] for p in files})
        r.add("design", "rtl_files", float(len(files)), "files", "measured", None, rtl_dir + "/", " ".join(langs))
        r.add("design", "rtl_lines", float(lines), "lines", "measured", None, rtl_dir + "/",
              "non-blank, non-comment source lines")
        r.add("design", "rtl_modules", float(mods), "modules", "measured", None, rtl_dir + "/",
              "`module` (HDL) / `class` (Scala) declarations")
    # verification collateral: counted over every HDL file in the repo (RTL may be assertion-free by doctrine)
    hdl = walk(["*" + e for e in HDL_EXT])
    pats = {"sva_assert": r"\bassert\s+property\b", "sva_assume": r"\bassume\s+property\b",
            "sva_cover": r"\bcover\s+property\b",
            "immediate_assert": r"\bassert\s*(?:final\s*|#0\s*)?\(", "immediate_assume": r"\bassume\s*\(",
            "immediate_cover": r"\bcover\s*\(", "covergroups": r"^\s*covergroup\b"}
    cnt = dict.fromkeys(pats, 0)
    for p in hdl:
        txt = re.sub(r"//[^\n]*", "", open(p, errors="replace").read())
        for k, rx in pats.items():
            cnt[k] += len(re.findall(rx, txt, re.M))
    for k, v in cnt.items():
        r.add("design", k, float(v), "count", "measured", None, f"{len(hdl)} HDL files",
              "occurrences in source (static count, not a hit count)")


def sby_tasks(path):
    tasks, sec = [], None
    for ln in open(path, errors="replace"):
        s = ln.strip()
        if s.startswith("["):
            sec = s
            continue
        if sec == "[tasks]" and s and not s.startswith("#"):
            name = s.split()[0].rstrip(":")
            if name and name != "--":
                tasks.append(name)
    return tasks


def formal(r, cfg):
    # tool-adapted copies (`_<base>.sby`, written by a formal Makefile) are not separate jobs
    files = [f for f in walk(["*.sby"]) if not os.path.basename(f).startswith("_")]
    if not files:
        r.add("formal", "sby_jobs", kind="not_attributable", detail="no *.sby in the repo")
        return
    for sby in files:
        d, base = os.path.dirname(sby), os.path.splitext(os.path.basename(sby))[0]
        tasks = sby_tasks(sby)
        for t in tasks or [None]:
            name = f"{base}.{t}" if t else base
            job = f"{base}_{t}" if t else base
            cands = [os.path.join(d, x, "status") for x in (job, "_" + job)]   # plain or tool-adapted run
            have = [c for c in cands if os.path.exists(c)]
            stf = max(have, key=os.path.getmtime) if have else cands[0]
            if have:
                s = open(stf).read().split()
                r.add("formal", name, None, None, "measured", s[0] if s else "?", relpath(stf))
            else:
                r.add("formal", name, kind="not_attributable", status="NOT_RUN", source=relpath(stf),
                      detail="no status file (formal not run)")


def junit(r, cfg):
    import xml.etree.ElementTree as ET
    pats = cfg.get("junit_globs") or ["results.xml", "*junit*.xml", "test-results*.xml"]
    for p in walk(pats):
        try:
            root = ET.parse(p).getroot()
        except Exception:
            continue
        suites = [root] if root.tag == "testsuite" else root.findall(".//testsuite")
        cases = [c for s in suites for c in s.findall("testcase")]
        if not cases:
            continue
        fail = sum(1 for c in cases if c.find("failure") is not None or c.find("error") is not None)
        skip = sum(1 for c in cases if c.find("skipped") is not None)
        name = os.path.dirname(relpath(p)) or relpath(p)
        r.add("test", f"junit:{name}", float(len(cases)), "tests", "measured",
              "FAIL" if fail else ("SKIP" if skip == len(cases) else "PASS"), relpath(p),
              f"{len(cases) - fail - skip} pass, {fail} fail/error, {skip} skipped (file on disk: may predate this run "
              "unless the flow that writes it ran)")


def lcov(r, cfg):
    for p in walk(cfg.get("lcov_globs") or ["*.info"]):
        try:
            txt = open(p, errors="replace").read()
        except Exception:
            continue
        if "SF:" not in txt or "end_of_record" not in txt:
            continue
        tot = lambda k: sum(int(x) for x in re.findall(rf"^{k}:(\d+)", txt, re.M))
        lf, lh, brf, brh = tot("LF"), tot("LH"), tot("BRF"), tot("BRH")
        if not lf and "DA:" in txt:      # some writers omit LF/LH
            da = re.findall(r"^DA:\d+,(\d+)", txt, re.M)
            lf, lh = len(da), sum(1 for x in da if int(x) > 0)
        name = relpath(p)
        if lf:
            r.add("coverage", f"line:{name}", round(100.0 * lh / lf, 2), "%", "measured", None, name,
                  f"{lh}/{lf} lines (lcov)")
        if brf:
            r.add("coverage", f"branch:{name}", round(100.0 * brh / brf, 2), "%", "measured", None, name,
                  f"{brh}/{brf} branches (lcov)")


def resource(r, cfg, prof):
    rc = cfg.get("rtl", {})
    top = rc.get("top") or prof.get("DUT_TOP")
    rtl_dir = rc.get("dir") or prof.get("RTL_DIR", "rtl")
    if not shutil.which("yosys"):
        r.add("resource", "flop_bits", kind="not_attributable", status="NOT_RUN", detail="yosys not on PATH")
        return
    files = [relpath(p) for g in (rc.get("files") or []) for p in sorted(glob.glob(rel(g)))] or \
            [relpath(p) for p in walk(["*.sv", "*.v"], [rtl_dir])]
    if not files or not top:
        r.add("resource", "flop_bits", kind="not_attributable",
              detail=f"no Verilog/SV sources under {rtl_dir}/ or no DUT_TOP (generated RTL: set rtl.files in metrics.json)")
        return
    pkgs = [f for f in files if re.search(r"(_pkg|_defs|pkg)\.sv$", f)]
    files = pkgs + [f for f in files if f not in pkgs and not f.endswith((".svh", ".vh"))]
    incs = sorted({os.path.dirname(f) or "." for f in files})
    net = os.path.join(CAPTURE, "netlist.json")
    os.makedirs(CAPTURE, exist_ok=True)
    ok = lambda s: subprocess.run(["yosys", "-q", "-p", s], cwd=ROOT, capture_output=True).returncode == 0
    native = ok("help read_slang")                       # upstream Yosys with slang built in
    plugin = not native and ok("plugin -i slang")         # yosys-slang as a plugin
    fe = rc.get("frontend") or ("slang" if native or plugin else "verilog")
    inc = " ".join(f"-I {i}" for i in incs)
    defs = " ".join(f"-D{d}" for d in rc.get("defines", []))
    if fe == "slang":
        read = f"{'plugin -i slang; ' if plugin else ''}read_slang --single-unit {inc} {defs} --top {top} {' '.join(files)}"
    else:
        read = f"read_verilog -sv {inc} {defs} {' '.join(files)}; hierarchy -top {top}"
    script = f"{read}; proc; flatten; opt -fast; memory -nomap; opt_clean; write_json {net}"
    t0 = time.monotonic()
    try:
        res = subprocess.run(["yosys", "-q", "-p", script], cwd=ROOT, capture_output=True, text=True,
                             timeout=int(rc.get("timeout_s", 1200)))
    except subprocess.TimeoutExpired:
        r.add("resource", "flop_bits", kind="not_attributable", status="FAIL", source="yosys",
              detail="yosys coarse elaboration timed out")
        return
    dt = time.monotonic() - t0
    if res.returncode != 0 or not os.path.exists(net):
        # an elaboration problem in the estimator is not a DV failure: record it, do not fail the run
        r.add("resource", "flop_bits", kind="not_attributable", status="NOT_RUN", source=f"yosys ({fe})",
              detail="coarse elaboration failed (set rtl.files / rtl.frontend / rtl.defines in metrics.json): "
                     + (res.stderr or res.stdout)[-300:])
        return
    mods = json.load(open(net))["modules"]
    m = mods.get(top) or next(iter(mods.values()))
    ff = mem = 0
    for c in m["cells"].values():
        t, p = c["type"], c.get("parameters", {})
        try:
            if "dff" in t.lower():
                ff += int(p["WIDTH"], 2)
            if t.startswith("$mem"):
                mem += int(p["WIDTH"], 2) * int(p["SIZE"], 2)
        except (KeyError, ValueError):
            pass
    src = f"yosys ({fe}) proc/flatten/opt/memory -nomap, coarse cells"
    r.add("resource", "flop_bits", float(ff), "bits", "estimated", None, src,
          f"sum of $dff-family widths after coarse elaboration of {top} ({dt:.0f} s); pre-optimisation, no liberty")
    r.add("resource", "memory_bits", float(mem), "bits", "estimated", None, src, "inferred $mem arrays")
    r.add("resource", "coarse_cells", float(len(m["cells"])), "cells", "estimated", None, src,
          "RTLIL coarse cells (word-level), not gates")


def swarm(r):
    p = rel("docker/last-run-metrics.json")
    if os.path.exists(p):
        d = json.load(open(p))
        for row in d.get("agents", []):
            r.add("swarm", f"{row.get('agent')}x{row.get('model')}", row.get("tokens"), "tokens", "measured",
                  row.get("status"), "docker/last-run-metrics.json")
        if d.get("total_cost_usd") is not None:
            r.add("swarm", "cost", d["total_cost_usd"], "USD", "measured", None, "docker/last-run-metrics.json",
                  "as reported by the Claude Code CLI")
    else:
        r.add("swarm", "agent_x_model", kind="not_attributable", status="NOT_RUN",
              detail="no swarm run recorded (docker/last-run-metrics.json absent)")


# --------------------------------------------------------------------------------------------------- repo-declared rows
def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _check(v, rule):
    """rule: '>=80', '<=0', '==0'  -> PASS/FAIL (None when no rule)."""
    if not rule or v is None:
        return None
    m = re.match(r"\s*(>=|<=|==|>|<)\s*(-?[\d.]+)", str(rule))
    if not m:
        return None
    a, b = v, float(m.group(2))
    ok = {">=": a >= b, "<=": a <= b, "==": a == b, ">": a > b, "<": a < b}[m.group(1)]
    return "PASS" if ok else "FAIL"


def declared(r, cfg):
    for t in cfg.get("tests", []):                     # directed test: log + PASS regex
        log, cat = t["log"], t.get("category", "test")
        p = rel(log)
        if not os.path.exists(p):
            r.add(cat, t["name"], kind="not_attributable", status="NOT_RUN", source=log, detail="log not found (test not run)")
            continue
        m = re.search(t["regex"], open(p, errors="replace").read(), re.M)
        if not m:
            r.add(cat, t["name"], None, None, "measured", "FAIL", log, "PASS line not found")
            continue
        gd = {k: v for k, v in m.groupdict().items() if v is not None}
        vk = t.get("value") or next(iter(gd), None)
        r.add(cat, t["name"], _num(gd.get(vk)) if vk else None, t.get("unit") or (vk if vk else None), "measured",
              "PASS", log, ", ".join(f"{k}={v}" for k, v in gd.items() if k != vk) or None)
    for e in cfg.get("extract", []):                    # one number from a text file
        p, cat = rel(e["file"]), e.get("category", "perf")
        if not os.path.exists(p):
            r.add(cat, e["name"], kind="not_attributable", status="NOT_RUN", source=e["file"], detail="file not found")
            continue
        ms = re.findall(e["regex"], open(p, errors="replace").read(), re.M)
        if not ms:
            r.add(cat, e["name"], kind="not_attributable", status="NOT_RUN", source=e["file"], detail="pattern not found")
            continue
        m = ms[-1] if e.get("last", True) else ms[0]
        v = _num(m[int(e.get("group", 1)) - 1] if isinstance(m, tuple) else m)
        r.add(cat, e["name"], v, e.get("unit"), e.get("kind", "measured"), _check(v, e.get("pass_if")), e["file"],
              e.get("detail"))
    for j in cfg.get("json", []):                       # one number from a JSON file
        p, cat = rel(j["file"]), j.get("category", "coverage")
        if not os.path.exists(p):
            r.add(cat, j["name"], kind="not_attributable", status="NOT_RUN", source=j["file"], detail="file not found")
            continue
        v = json.load(open(p))
        try:
            for k in j["key"].split("."):
                v = v[int(k)] if isinstance(v, list) else v[k]
        except (KeyError, IndexError, ValueError, TypeError):
            r.add(cat, j["name"], kind="not_attributable", status="NOT_RUN", source=j["file"], detail=f"key {j['key']} absent")
            continue
        v = _num(v)
        r.add(cat, j["name"], v, j.get("unit"), j.get("kind", "measured"), _check(v, j.get("pass_if")), j["file"],
              j.get("detail"))
    for e in cfg.get("estimates", []):                  # design-parameter numbers, never measured
        r.add(e.get("category", "perf"), e["name"], e.get("value"), e.get("unit"), "estimated", None,
              e.get("source"), e.get("detail"))
    for g in cfg.get("gaps", []):                       # known holes, recorded instead of a number
        r.add(g.get("category", "perf"), g["name"], kind="not_attributable", source=g.get("source"), detail=g.get("detail"))


def local_module(cfg):
    p = rel(cfg.get("local", "metrics/collect_local.py"))
    if not os.path.exists(p):
        return None
    spec = importlib.util.spec_from_file_location("collect_local", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------------------------------- rr / import
def rr_ingest(r, run_dir, corpus_path):
    """Random-regression results (<RR_DIR>/runs/<ts>/results.jsonl + triage.json, <RR_DIR>/corpus.json) -> category
    'rr'.  Every number is counted from those files (kind=measured); a missing file is NOT_RUN."""
    path = os.path.join(run_dir, "results.jsonl")
    src = relpath(rel(path))
    if not os.path.exists(rel(path)):
        r.add("rr", "jobs", kind="not_attributable", status="NOT_RUN", detail=f"{src} not found")
        return
    jobs = [json.loads(l) for l in open(rel(path)) if l.strip()]
    n = len(jobs)
    npass = sum(1 for j in jobs if j.get("status") == "PASS")
    r.add("rr", "jobs", n, "jobs", "measured", None, src, "run " + os.path.basename(os.path.normpath(run_dir)))
    r.add("rr", "jobs_pass", npass, "jobs", "measured", None, src)
    r.add("rr", "jobs_fail", n - npass, "jobs", "measured", "FAIL" if n - npass else "PASS", src)
    if n:
        r.add("rr", "pass_rate", 100.0 * npass / n, "%", "measured", None, src)
    for cfg in sorted({str(j.get("config")) for j in jobs}):
        cj = [j for j in jobs if str(j.get("config")) == cfg]
        cp = sum(1 for j in cj if j.get("status") == "PASS")
        r.add("rr", f"config.{cfg}.jobs", len(cj), "jobs", "measured", None, src)
        r.add("rr", f"config.{cfg}.pass_rate", 100.0 * cp / len(cj), "%", "measured",
              "PASS" if cp == len(cj) else "FAIL", src, f"{cp}/{len(cj)} jobs PASS")
    tp = os.path.join(os.path.dirname(rel(path)), "triage.json")
    if os.path.exists(tp):
        tri = json.load(open(tp))
        r.add("rr", "unique_failure_clusters", len(tri.get("clusters", [])), "clusters", "measured", None,
              relpath(tp), f"{tri.get('failing', 0)} failing job(s) clustered by normalised signature")
    else:
        r.add("rr", "unique_failure_clusters", kind="not_attributable", status="NOT_RUN",
              detail="triage.json absent: run `make rr-triage RUN=<dir>`")
    if os.path.exists(rel(corpus_path)):
        c = json.load(open(rel(corpus_path)))
        cs = relpath(rel(corpus_path))
        r.add("rr", "corpus_entries", len(c), "entries", "measured", None, cs)
        for st in ("open", "fixed"):
            r.add("rr", f"corpus_{st}", sum(1 for e in c if isinstance(e, dict) and e.get("status") == st),
                  "entries", "measured", None, cs)
    else:
        r.add("rr", "corpus_entries", kind="not_attributable", status="NOT_RUN", detail="corpus.json absent")


def import_runs(con, src_db, host):
    """Merge the runs of another metrics.db (new run ids, rows copied verbatim so kind/status are preserved).
    A run already present (same ts_utc + git_sha, any host) is skipped, so the import can be repeated."""
    n_runs = n_rows = 0
    src = sqlite3.connect(src_db)
    for rid, ts, sha, br, dirty, h, tools, note in src.execute(
            "SELECT run_id, ts_utc, git_sha, git_branch, git_dirty, host, tools, note FROM runs ORDER BY run_id"):
        if con.execute("SELECT 1 FROM runs WHERE ts_utc=? AND git_sha IS ?", (ts, sha)).fetchone():
            continue
        note2 = (note + " | " if note else "") + f"imported from {h}"
        cur = con.execute("INSERT INTO runs (ts_utc, git_sha, git_branch, git_dirty, host, tools, note) "
                          "VALUES (?,?,?,?,?,?,?)", (ts, sha, br, dirty, host, tools, note2))
        rows = src.execute("SELECT category, name, value, unit, status, kind, source, detail FROM metrics "
                           "WHERE run_id=?", (rid,)).fetchall()
        con.executemany("INSERT INTO metrics VALUES (%d,?,?,?,?,?,?,?,?)" % cur.lastrowid, rows)
        n_runs += 1
        n_rows += len(rows)
    src.close()
    return n_runs, n_rows


def import_dir(con, d):
    n_runs = n_rows = 0
    for sub in sorted(glob.glob(os.path.join(d, "runs", "*")) or glob.glob(os.path.join(d, "*"))):
        db = os.path.join(sub, "metrics.db")
        if not os.path.exists(db):
            continue
        meta = {}
        try:
            meta = json.load(open(os.path.join(sub, "run.json")))
        except Exception:
            pass
        a, b = import_runs(con, db, "railway/" + (meta.get("service") or "unknown"))
        n_runs += a
        n_rows += b
    con.commit()
    return n_runs, n_rows


# --------------------------------------------------------------------------------------------------- init
def init_config(prof):
    if os.path.exists(CONFIG):
        print(f"collect: {relpath(CONFIG)} exists; left alone")
        return 0
    cfg = {
        "title": prof.get("PROJECT") or os.path.basename(ROOT),
        "rtl": {"dir": prof.get("RTL_DIR", "rtl"), "top": prof.get("DUT_TOP", "")},
        "auto": {"design": True, "formal": True, "junit": True, "lcov": True, "resource": True, "swarm": True},
        "tests": [], "extract": [], "json": [], "estimates": [], "gaps": [],
    }
    with open(CONFIG, "w") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    print(f"collect: wrote starter {relpath(CONFIG)} (edit it; see metrics/README.md)")
    return 0


# --------------------------------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="", help="comma/space separated root make targets to run and time first")
    ap.add_argument("--note", default="")
    ap.add_argument("--db", default=DB)
    ap.add_argument("--import-dir", default="", help="merge the runs of DIR/runs/*/metrics.db (host railway/<service>)")
    ap.add_argument("--rr-run", default="", metavar="DIR", help="(re)write the 'rr' rows of the latest local run")
    ap.add_argument("--power-into-latest", action="store_true",
                    help="(re)write the 'power' rows of the latest run via the repo hook power(r, ctx)")
    ap.add_argument("--init", action="store_true", help="write a starter metrics/metrics.json (if absent)")
    a = ap.parse_args()
    prof, cfg = profile(), load_config()
    if a.init:
        return init_config(prof)
    con = sqlite3.connect(a.db)
    con.executescript(open(SCHEMA).read())
    if a.import_dir:
        n, rows = import_dir(con, a.import_dir)
        print(f"collect: imported {n} run(s), {rows} metric rows from {a.import_dir}")
        return 0
    local = local_module(cfg)
    if a.rr_run:
        row = con.execute("SELECT MAX(run_id) FROM runs WHERE host IS NULL OR host NOT LIKE 'railway/%'").fetchone()
        if not row or row[0] is None:
            print("collect: no local run in the database to attach rr rows to")
            return 1
        con.execute("DELETE FROM metrics WHERE run_id=? AND category='rr'", (row[0],))
        r = Run(con, row[0])
        rr_dir = prof.get("RR_DIR", "dv/random")
        rr_ingest(r, a.rr_run, cfg.get("rr_corpus") or os.path.join(rr_dir, "corpus.json"))
        con.commit()
        print(f"collect: run {row[0]}: {r.n} rr rows written -> {os.path.relpath(a.db, ROOT)}")
        return 0
    if a.power_into_latest:
        if not (local and hasattr(local, "power")):
            print("collect: this repo has no power hook (metrics/collect_local.py: power(r, ctx))")
            return 1
        row = con.execute("SELECT MAX(run_id) FROM runs").fetchone()
        if not row or row[0] is None:
            print("collect: no run in the database to attach power rows to")
            return 1
        con.execute("DELETE FROM metrics WHERE run_id=? AND category='power'", (row[0],))
        r = Run(con, row[0])
        local.power(r, Ctx(cfg, prof, []))
        con.commit()
        print(f"collect: run {row[0]}: {r.n} power rows written -> {os.path.relpath(a.db, ROOT)}")
        return 0
    dirty = 1 if sh("git status --porcelain --untracked-files=no") else 0
    cur = con.execute("INSERT INTO runs (ts_utc, git_sha, git_branch, git_dirty, host, tools, note) VALUES (?,?,?,?,?,?,?)",
                      (datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       sh("git rev-parse --short HEAD") or os.environ.get("RAILWAY_GIT_COMMIT_SHA", "")[:7],
                       sh("git rev-parse --abbrev-ref HEAD") or os.environ.get("RAILWAY_GIT_BRANCH", ""), dirty,
                       os.uname().nodename, json.dumps(tool_versions()), a.note))
    r = Run(con, cur.lastrowid)
    flows = [f for f in re.split(r"[,\s]+", a.run) if f]
    if flows:
        run_flows(r, flows)
    if auto_on(cfg, "design"):
        design(r, cfg, prof)
    declared(r, cfg)
    if local and hasattr(local, "collect"):
        local.collect(r, Ctx(cfg, prof, flows))
    if auto_on(cfg, "junit"):
        junit(r, cfg)
    if auto_on(cfg, "lcov"):
        lcov(r, cfg)
    if auto_on(cfg, "formal"):
        formal(r, cfg)
    if auto_on(cfg, "resource"):
        resource(r, cfg, prof)
    if local and hasattr(local, "power"):
        local.power(r, Ctx(cfg, prof, flows))
    if auto_on(cfg, "swarm"):
        swarm(r)
    con.commit()
    bad = con.execute("SELECT COUNT(*) FROM metrics WHERE run_id=? AND status='FAIL'", (r.run_id,)).fetchone()[0]
    print(f"collect: run {r.run_id}: {r.n} metric rows -> {os.path.relpath(a.db, ROOT)} ({bad} FAIL)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
