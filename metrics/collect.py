#!/usr/bin/env python3
"""Collect one run's DV metrics into metrics/metrics.db (schema.sql, v2).
[swarm-kit: shared file, do not fork per repo; repo specifics live in metrics/metrics.json, metrics/coefficients.json
 and metrics/collect_local.py]

  collect.py [--run FLOW,...] [--note TEXT] [--db PATH]   one run: time the flows, then parse artifacts
             [--run-key KEY] [--once-per-sha] [--trigger T] [--no-synth] [--quiet]
  collect.py --rr-run DIR                 (re)write the 'rr' rows of the latest local run from a random-regression run
  collect.py --power-into-latest          (re)write the 'power' rows of the latest run (repo hook `power` only)
  collect.py --import-dir DIR             merge Railway runs (DIR/runs/*/metrics.db from the metrics-data branch)
  collect.py --init                       write a starter metrics/metrics.json from .claude/swarm.env (if absent)

Doctrine (identical in every repo):
  * every value is kind=measured (read from an artifact of this run), estimated (MODELED from measured inputs x a
    documented coefficient: metrics/coefficients.default.json, overridden key by key by metrics/coefficients.json)
    or not_attributable (no data source: value NULL, `detail` says why);
  * an artifact that is missing is recorded as NOT_RUN - never filled in; a skip is not a pass;
  * metrics are NOT on the gate: this runs after (or around) the repo's own make targets and never makes a DV env
    do extra work to produce a number.  The out-of-gate passes it runs itself (a yosys generic synth, a Verilator
    lint) time nothing and feed no DV env.

Four domains (the dashboard sections):
  verification  flow PASS/FAIL; test summaries in the captured flow logs (cocotb, UVM report summary, pytest,
                Bazel) and JUnit XML; lcov line/branch %; formal per .sby [tasks] entry + BMC depth + summary;
                repo-declared rows (metrics.json tests / extract / json); random regression (--rr-run)
  design        RTL files / lines / modules + per-module lines; concurrent + immediate assertion and covergroup
                counts; yosys generic synth of DUT_TOP (flattened: cells, flops, memory bits, comb path levels;
                gate equivalents + Fmax estimated; per-module cells / flops); verilator --lint-only -Wall counts
  compute       per flow: wall, user+sys core-seconds, peak RSS, CPU % (rusage of the make process tree - exact,
                no wrapper inside the flow); runner vCPU / RAM (cgroup-aware); CPU energy + CI cost (estimated)
  ai            the last swarm run (docker/last-run-metrics.json, only if newer than the previous collection):
                tokens per model (input / output / cache), CLI-reported cost, duration, turns; energy (estimated);
                per-agent split is not attributable (the CLI aggregates subagents); branch diff size vs default
Advisory regression flags: every measured/estimated number is compared with the previous run on the same branch
that has the same metric (direction + dead band in coefficients `regression`).  Printed, stored in
runs.regressions, shown by the dashboard; they never change the exit code.  Exit 1 iff a row of this run is FAIL.
"""
import argparse
import datetime
import glob
import importlib.util
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import time

COLLECTOR_VERSION = "2.0"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB = os.path.join(HERE, "metrics.db")
SCHEMA = os.path.join(HERE, "schema.sql")
CONFIG = os.path.join(HERE, "metrics.json")
COEFF_DEFAULT = os.path.join(HERE, "coefficients.default.json")
COEFF_REPO = os.path.join(HERE, "coefficients.json")
CAPTURE = os.path.join(HERE, "_capture")
SKIP_DIRS = {".git", "node_modules", "obj_dir", "__pycache__", ".bazel", "bazel-out", "_capture", "target",
             ".railway-import", "build", "sim_build_x4", ".venv", "venv"}
# lines worth echoing when a flow FAILs: tool error / failure banners and make's own "***" lines
FAIL_LINE = re.compile(r"\bFAIL(ED|URE)?\b|\berror\b(?!s: 0)|^make(\[\d+\])?: \*\*\*|\bTIMEOUT\b|Traceback", re.I)
FLOW_TIMEOUT = int(os.environ.get("METRICS_FLOW_TIMEOUT", "2700"))   # seconds per flow (default 45 min)
QUIET = False


def log(msg):
    if not QUIET:
        print(f"collect: {msg}", flush=True)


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


def auto_on(cfg, name, default=True):
    return bool(cfg.get("auto", {}).get(name, default))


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


HDL_EXT = (".sv", ".v", ".svh", ".vh")


SRC_EXT = HDL_EXT + (".scala", ".vhd", ".vhdl")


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
        txt = open(p, errors="replace").read()
        if t.get("fail") and re.search(t["fail"], txt, re.M):
            r.add(cat, t["name"], None, None, "measured", "FAIL", log,
                  "fail banner: " + re.search(t["fail"], txt, re.M).group(0)[:120])
            continue
        m = re.search(t["regex"], txt, re.M)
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


def init_config(prof):
    if os.path.exists(CONFIG):
        print(f"collect: {relpath(CONFIG)} exists; left alone")
        return 0
    cfg = {
        "title": prof.get("PROJECT") or os.path.basename(ROOT),
        "rtl": {"dir": prof.get("RTL_DIR", "rtl"), "top": prof.get("DUT_TOP", "")},
        "auto": {"design": True, "formal": True, "junit": True, "lcov": True, "resource": True, "lint": True, "ai": True},
        "tests": [], "extract": [], "json": [], "estimates": [], "gaps": [],
    }
    with open(CONFIG, "w") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    print(f"collect: wrote starter {relpath(CONFIG)} (edit it; see metrics/README.md)")
    return 0



def deep_merge(a, b):
    out = dict(a)
    for k, v in (b or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_coeff():
    """Kit defaults, overridden key by key by the repo's metrics/coefficients.json (repo wins)."""
    c = {}
    for p in (COEFF_DEFAULT, COEFF_REPO):
        if os.path.exists(p):
            try:
                c = deep_merge(c, json.load(open(p)))
            except ValueError as e:
                print(f"collect: WARNING: {relpath(p)} is not valid JSON ({e}); ignored", file=sys.stderr)
    return c


def tool_versions():
    v = {}
    for name, exe, cmd in [("iverilog", "iverilog", "iverilog -V 2>&1 | head -1"),
                           ("verilator", "verilator", "verilator --version"),
                           ("yosys", "yosys", "yosys -V"), ("sby", "sby", "sby --version 2>/dev/null || echo present"),
                           ("python", "python3", "python3 --version"),
                           ("cocotb", "python3", "python3 -c 'import cocotb;print(cocotb.__version__)' 2>/dev/null")]:
        out = sh(cmd) if shutil.which(exe) else ""
        v[name] = out.splitlines()[0] if out else "not found"
    return v


class Run:
    def __init__(self, con, run_id):
        self.con, self.run_id, self.n = con, run_id, 0

    def add(self, category, name, value=None, unit=None, kind="measured", status=None, source=None, detail=None,
            scope=""):
        assert kind in ("measured", "estimated", "not_attributable")
        if kind == "not_attributable":
            value = None
        self.con.execute("INSERT INTO metrics (run_id, category, name, value, unit, status, kind, source, detail, scope)"
                         " VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (self.run_id, category, name, value, unit, status, kind, source, detail, scope or ""))
        self.n += 1


class Ctx:
    """What a repo's metrics/collect_local.py gets: paths, profile, config, coefficients and the helpers above."""
    def __init__(self, cfg, prof, ran_flows, coeff=None):
        self.root, self.cfg, self.profile, self.ran_flows, self.coeff = ROOT, cfg, prof, ran_flows, coeff or {}
        self.rel, self.relpath, self.sh, self.walk = rel, relpath, sh, walk


# --------------------------------------------------------------------------------------------------- runner
def detect_trigger():
    e = os.environ
    if e.get("SWARM_BRANCH"):
        return "swarm"
    if e.get("RAILWAY_ENVIRONMENT") or e.get("RAILWAY_PROJECT_ID") or e.get("RAILWAY_SERVICE_NAME"):
        return "railway"
    if e.get("GITHUB_ACTIONS"):
        return "ci"
    if e.get("CODESPACES"):
        return "codespaces"
    return "local"


def runner_info():
    """(descriptor, vcpu, ram_mb, detail): cgroup limits win over the host's numbers (a Railway / container slice)."""
    vcpu = os.cpu_count() or 0
    det = []
    try:
        q, p = open("/sys/fs/cgroup/cpu.max").read().split()
        if q != "max":
            vcpu = max(1, min(vcpu, round(int(q) / int(p))))
            det.append("vCPU from cgroup cpu.max")
    except (OSError, ValueError):
        pass
    ram = None
    try:
        ram = int(re.search(r"MemTotal:\s+(\d+)", open("/proc/meminfo").read()).group(1)) // 1024
    except (OSError, AttributeError):
        pass
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            v = open(p).read().strip()
            if v != "max" and int(v) < (1 << 60):
                ram = min(ram or 1 << 40, int(v) // (1 << 20))
                det.append(f"RAM from {p}")
                break
        except (OSError, ValueError):
            pass
    desc = f"{platform.system()} {platform.release()} {platform.machine()}"
    return desc, vcpu, ram, "; ".join(det) or "os.cpu_count() + /proc/meminfo"


# --------------------------------------------------------------------------------------------------- flows
ABSENT_MARKERS = ("command not found", "no such file or directory", "unable to locate", "is not installed",
                  "no simulator", "modulenotfounderror", "importerror")
STATUS_WORDS = {"pass": "PASS", "passed": "PASS", "ok": "PASS", "fail": "FAIL", "failed": "FAIL", "error": "FAIL",
                "skip": "SKIP", "skipped": "SKIP"}


def flow_status(fc, text, rc, timed_out):
    """(status, why).  Without a metrics.json `flows` entry: exit code (0 = PASS).  With one (ucie2-style tiers):
    fail regex -> FAIL; pass regex -> PASS; not_run regex or a tool-absent marker -> NOT_RUN (absence is never a
    failure, and a skip is never a pass); else non-zero exit -> FAIL; else NOT_RUN (no positive banner)."""
    if timed_out:
        return "FAIL", f"TIMEOUT after {FLOW_TIMEOUT} s (killed)"
    if not fc:
        return ("PASS", None) if rc == 0 else ("FAIL", f"exit {rc}")
    if fc.get("fail") and re.search(fc["fail"], text, re.M):
        return "FAIL", "fail banner: " + re.search(fc["fail"], text, re.M).group(0)[:120]
    if fc.get("pass") and re.search(fc["pass"], text, re.M):
        return "PASS", None
    if fc.get("not_run") and re.search(fc["not_run"], text, re.M):
        return "NOT_RUN", "skip banner: " + re.search(fc["not_run"], text, re.M).group(0)[:120]
    low = text.lower()
    if fc.get("absent_is_not_run", True) and any(m in low for m in ABSENT_MARKERS):
        return "NOT_RUN", "tool absent (" + next(m for m in ABSENT_MARKERS if m in low) + ")"
    if rc != 0:
        return "FAIL", f"exit {rc}"
    return ("NOT_RUN", "exit 0 but no pass banner") if fc.get("pass") else ("PASS", None)


def banners(r, cfg, flow, text, flow_status_, src):
    """metrics.json `banners`: numbers mined from a flow's captured output.  Each entry: flow ('*' = any), regex
    (named groups: value, scope, status; else group 1 = value), category, name, unit, kind, scope, only_if_pass,
    pass_if, match (all = one row per match, e.g. per-job banners | first | last)."""
    for b in cfg.get("banners", []):
        if b.get("flow", "*") not in ("*", flow):
            continue
        if b.get("only_if_pass") and flow_status_ != "PASS":
            continue
        ms = list(re.finditer(b["regex"], text, re.M))
        mode = b.get("match", "all")                    # all (one row per match) | first | last
        ms = ms[:1] if mode == "first" else (ms[-1:] if mode == "last" else ms)
        for m in ms:
            gd = m.groupdict()
            raw = gd.get("value") if "value" in gd else (m.group(1) if m.groups() else None)
            v = _num(raw)
            st = STATUS_WORDS.get((gd.get("status") or "").lower()) if gd.get("status") else _check(v, b.get("pass_if"))
            sc = gd.get("scope") or b.get("scope", "")
            r.add(b.get("category", "test"), b["name"], v, b.get("unit"), b.get("kind", "measured"), st, src,
                  b.get("detail") or m.group(0).strip()[:160], scope=sc)


def run_flows(r, flows, trig, cfg=None, make_args=()):
    """Run each root make target and measure it from the outside: wall clock, and the rusage of the make process
    tree (os.wait4: user+sys core-seconds and peak RSS of the largest process).  Output is read through a pipe
    (exactly like a file, the child sees a non-tty) and written to _capture/flow-<t>.log; lines matching a
    metrics.json `steps` regex get a timestamp, giving per-step wall time (estimated: C tools block-buffer, so a
    banner's time is when it was flushed).  A flow past FLOW_TIMEOUT is killed (whole process group) -> FAIL.
    A flow whose metrics.json `flows.<t>.requires` paths are missing is not run -> NOT_RUN."""
    import threading
    cfg = cfg or {}
    os.makedirs(CAPTURE, exist_ok=True)
    tot_wall = tot_core = 0.0
    peak = 0.0
    fcfg = cfg.get("flows", {})
    for f in flows:
        fc = fcfg.get(f, {})
        miss = [g for g in fc.get("requires", []) if not glob.glob(rel(g))]
        if miss:
            r.add("flow", f"make {f}", kind="not_attributable", status="NOT_RUN", source="metrics.json flows.requires",
                  detail="not run: missing " + ", ".join(miss))
            log(f"make {f}: NOT_RUN (missing {', '.join(miss)})")
            continue
        log(f"make {f}: started (timeout {FLOW_TIMEOUT} s)")
        lp = os.path.join(CAPTURE, "flow-" + re.sub(r"[^A-Za-z0-9_.-]", "_", f) + ".log")
        steps = [(s["scope"], re.compile(s["regex"]), s.get("at", "end")) for s in cfg.get("steps", [])
                 if s.get("flow", f) == f]
        marks = []
        t0 = time.monotonic()
        timed_out, ru, status = False, None, None
        with open(lp, "wb") as fh:
            p = subprocess.Popen(["make", f] + list(make_args), cwd=ROOT, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, start_new_session=True)

            def pump():
                for raw in iter(p.stdout.readline, b""):
                    fh.write(raw)
                    if steps:
                        s = raw.decode(errors="replace")
                        for sc, rx, at in steps:
                            if rx.search(s):
                                marks.append((time.monotonic() - t0, sc, at))
                                break
                p.stdout.close()
            th = threading.Thread(target=pump, daemon=True)
            th.start()
            while True:
                pid, st, ru_ = os.wait4(p.pid, os.WNOHANG)
                if pid:
                    status, ru = st, ru_
                    break
                if time.monotonic() - t0 > FLOW_TIMEOUT:
                    timed_out = True
                    try:
                        os.killpg(p.pid, 9)
                    except ProcessLookupError:
                        pass
                    _, status, ru = os.wait4(p.pid, 0)
                    break
                time.sleep(0.2)
            th.join(timeout=30)
            p.returncode = os.waitstatus_to_exitcode(status)
        dt = time.monotonic() - t0
        rc = p.returncode
        text = open(lp, errors="replace").read()
        st, why = flow_status(fc, text, rc, timed_out)
        detail = None
        if st == "FAIL":
            detail = f"{why}; " + text[-800:]
        elif why:
            detail = why
        r.add("flow", f"make {f}", round(dt, 2), "s", "measured", st, "wall clock around `make`"
              + (f" ({' '.join(make_args)})" if make_args else ""), detail)
        core = ru.ru_utime + ru.ru_stime
        rss = ru.ru_maxrss / 1024.0                    # Linux: KiB
        src = "os.wait4 rusage of the `make` process tree"
        r.add("compute", "wall_s", round(dt, 2), "s", "measured", None, "wall clock around `make`", scope=f)
        r.add("compute", "core_s", round(core, 2), "core-s", "measured", None, src, "user + sys of make and every "
              "child it waited for", scope=f)
        r.add("compute", "peak_rss_mb", round(rss, 1), "MiB", "measured", None, src, "largest single process", scope=f)
        if dt > 0:
            r.add("compute", "cpu_util_pct", round(100 * core / dt, 1), "%", "measured", None, src,
                  "core-seconds / wall (100% = one core busy)", scope=f)
        # per-step wall time inside the flow: an `at: end` banner closes its step (time since the previous banner),
        # an `at: start` banner opens it (time until the next banner, or the end of the flow)
        seen = set()
        for i, (t, sc, at) in enumerate(marks):
            if (sc, at) in seen and at == "start":
                continue                                # a step announced twice: keep its first opening
            seen.add((sc, at))
            if at == "start":
                nxt = next((m[0] for m in marks[i + 1:] if m[1] != sc), dt)
                d = nxt - t
            else:
                d = t - (marks[i - 1][0] if i else 0.0)
            r.add("compute", "wall_s", round(d, 2), "s", "estimated", None, f"step banners in {relpath(lp)}",
                  "time between step banners; C tools block-buffer under a pipe, so a banner's time is its flush "
                  "time", scope=f"{f}/{sc}")
        tot_wall, tot_core, peak = tot_wall + dt, tot_core + core, max(peak, rss)
        scan_flow_log(r, f, lp)
        banners(r, cfg, f, text, st, relpath(lp))
        log(f"make {f}: {st}{' (TIMEOUT)' if timed_out else ''} in {dt:.1f} s, {core:.1f} core-s, peak {rss:.0f} MiB")
        if st == "FAIL":                                # say why, without making the user dig for the log
            hits = [ln.strip() for ln in text.splitlines() if FAIL_LINE.search(ln)]
            for ln in (hits[-6:] or [why or f"exit code {rc}"]):
                log(f"  {ln[:200]}")
            log(f"  full output: {os.path.relpath(lp, ROOT)}")
    return tot_wall, tot_core, peak


def compute_totals(r, flows, totals, trig, coeff):
    desc, vcpu, ram, rdet = runner_info()
    r.add("compute", "runner_vcpu", float(vcpu), "vCPU", "measured", None, "runner", rdet)
    if ram:
        r.add("compute", "runner_ram_mb", float(ram), "MiB", "measured", None, "runner", rdet)
    if not flows:
        r.add("compute", "wall_s", kind="not_attributable", status="NOT_RUN",
              detail="no flows run by this collection (collect.py without --run): nothing was timed")
        return
    wall, core, peak = totals
    r.add("compute", "wall_s", round(wall, 2), "s", "measured", None, "sum over the flows", f"{len(flows)} flow(s)")
    r.add("compute", "core_s", round(core, 2), "core-s", "measured", None, "sum over the flows")
    r.add("compute", "peak_rss_mb", round(peak, 1), "MiB", "measured", None, "max over the flows")
    ce = coeff.get("cpu_energy", {})
    if ce.get("watts_per_core"):
        wh = core / 3600.0 * ce["watts_per_core"] * ce.get("pue", 1.0)
        r.add("compute", "cpu_energy_wh", round(wh, 4), "Wh", "estimated", None, "coefficients:cpu_energy",
              f"measured {core:.1f} core-s x {ce['watts_per_core']} W/core x PUE {ce.get('pue', 1.0)} - modeled, "
              "no wall-plug meter")
    rate = coeff.get("ci_compute_cost_usd_per_core_hour", {}).get(trig)
    if rate is not None:
        r.add("compute", "ci_cost_usd", round(core / 3600.0 * rate, 5), "USD", "estimated", None,
              f"coefficients:ci_compute_cost_usd_per_core_hour.{trig}",
              f"measured core-s x {rate} USD/core-hour ({trig})")


# --------------------------------------------------------------------------------------------------- design
NOT_RTL = ["tb_*", "*_tb.*", "*_tb_*", "*testbench*", "*_sva.*", "*_sva_*", "*_chk.*", "*_bind.*", "*_bind_*",
           "*_assert*", "*_props.*", "*_formal.*", "*_cov.*"]


def rtl_sources(cfg, prof, exts=HDL_EXT):
    """RTL files: metrics.json rtl.files (globs) if given, else every HDL file under RTL_DIR - minus testbench /
    checker / SVA / bind files (NOT_RTL name patterns; rtl.exclude adds globs, rtl.exclude_default=false keeps them)."""
    import fnmatch
    rc = cfg.get("rtl", {})
    rtl_dir = rc.get("dir") or prof.get("RTL_DIR", "rtl")
    files = [p for g in (rc.get("files") or []) for p in sorted(glob.glob(rel(g)))]
    if not files:
        files = walk(["*" + e for e in exts], [rtl_dir])
        pats = (NOT_RTL if rc.get("exclude_default", True) else []) + rc.get("exclude", [])
        files = [f for f in files if not any(fnmatch.fnmatch(os.path.basename(f), x) or fnmatch.fnmatch(relpath(f), x)
                                              for x in pats)]
    return rtl_dir, files


def _code_lines(lines):
    n, blk = 0, False
    for ln in lines:
        s = ln.strip()
        if blk:
            if "*/" in s:
                blk, s = False, s.split("*/", 1)[1].strip()
            else:
                continue
        if s.startswith("/*"):
            if "*/" not in s:
                blk = True
            continue
        if s and not s.startswith("//"):
            n += 1
    return n


def design(r, cfg, prof):
    rtl_dir, files = rtl_sources(cfg, prof, SRC_EXT)          # testbench / checker files excluded (NOT_RTL)
    if not files:
        r.add("design", "rtl_files", kind="not_attributable", source=rtl_dir, detail=f"no HDL sources under {rtl_dir}/")
    else:
        lines = mods = 0
        per_mod = []
        for p in files:
            src = open(p, errors="replace").read().splitlines()
            lines += _code_lines(src)
            cur, start = None, 0
            for i, ln in enumerate(src):
                m = re.match(r"\s*(?:module|macromodule)\s+(?:automatic\s+)?([A-Za-z_]\w*)", ln)
                if m and cur is None:
                    cur, start = m.group(1), i
                    mods += 1
                elif cur and re.match(r"\s*endmodule\b", ln):
                    per_mod.append((cur, _code_lines(src[start:i + 1]), relpath(p)))
                    cur = None
                elif p.endswith(".scala") and re.match(r"\s*class\s+\w+.*extends\s+(Module|RawModule|LazyModule)", ln):
                    mods += 1
        langs = sorted({os.path.splitext(p)[1] for p in files})
        r.add("design", "rtl_files", float(len(files)), "files", "measured", None, rtl_dir + "/", " ".join(langs))
        r.add("design", "rtl_lines", float(lines), "lines", "measured", None, rtl_dir + "/",
              "non-blank, non-comment source lines")
        r.add("design", "rtl_modules", float(mods), "modules", "measured", None, rtl_dir + "/",
              "`module` declarations (Scala: classes extending a Chisel Module)")
        for name, n, src in per_mod:
            r.add("design", "rtl_lines", float(n), "lines", "measured", None, src, "module body", scope=name)
    # verification collateral: counted over every HDL file in the repo (RTL may be assertion-free by doctrine)
    hdl = walk(["*" + e for e in HDL_EXT])
    pats = {"sva_assert": r"\bassert\s+property\b", "sva_assume": r"\bassume\s+property\b",
            "sva_cover": r"\bcover\s+property\b",
            "immediate_assert": r"\bassert\s*(?:final\s*|#0\s*)?\(", "immediate_assume": r"\bassume\s*\(",
            "immediate_cover": r"\bcover\s*\(", "covergroups": r"^\s*covergroup\b"}
    cnt = dict.fromkeys(pats, 0)
    for p in hdl:
        txt = re.sub(r"//[^\n]*", "", open(p, errors="replace").read())
        txt = re.sub(r"/\*.*?\*/", "", txt, flags=re.S)
        for k, rx in pats.items():
            cnt[k] += len(re.findall(rx, txt, re.M))
    for k, v in cnt.items():
        r.add("design", k, float(v), "count", "measured", None, f"{len(hdl)} HDL files",
              "occurrences in source (static count, not a hit count)")


def _yosys_read(cfg, prof, files, top):
    """(read script, frontend name, note) for the repo's RTL: slang (native or plugin) when available, else the
    built-in Verilog frontend; metrics.json rtl.frontend / rtl.defines / rtl.files override."""
    rc = cfg.get("rtl", {})
    def ok(script):          # old yosys exits 0 on `help <unknown>`: look at the text too
        p = subprocess.run(["yosys", "-p", script], cwd=ROOT, capture_output=True, text=True)
        return p.returncode == 0 and not re.search(r"No such command|Can't load|cannot open|ERROR", p.stdout + p.stderr)
    native = ok("help read_slang")
    plugin = not native and ok("plugin -i slang")
    fe = rc.get("frontend") or ("slang" if native or plugin else "verilog")
    files = [f for f in files if not f.endswith((".svh", ".vh"))]
    pkgs = [f for f in files if re.search(r"(_pkg|_defs|pkg)\.sv$", f)]
    files = pkgs + [f for f in files if f not in pkgs]
    incs = sorted({os.path.dirname(f) or "." for f in files})
    inc = " ".join(f"-I {i}" for i in incs)
    defs = " ".join(f"-D{d}" for d in rc.get("defines", []))
    if fe == "slang":
        read = f"{'plugin -i slang; ' if plugin else ''}read_slang --single-unit {inc} {defs} --top {top} {' '.join(files)}"
    else:
        read = f"read_verilog -sv {inc} {defs} {' '.join(files)}"
    return read, fe


def _first_error(out):
    errs = [l.strip() for l in out.splitlines() if "ERROR" in l]
    return (errs[0] if errs else out.strip()[-300:])[:400]


FLOP_RX = re.compile(r"^\$_(S?DFF|DFFE|SDFFE|SDFFCE|DFFSR|DFFSRE|ALDFF|ALDFFE)")
LATCH_RX = re.compile(r"^\$_(DLATCH|SR_)")


def _netlist_stats(mod, weights, default_w):
    cells = flops = latches = 0
    ge, mem_bits, unweighted = 0.0, 0, 0
    for c in mod.get("cells", {}).values():
        t = c["type"]
        p = c.get("parameters", {})
        if t.startswith("$mem"):
            try:
                mem_bits += int(p["WIDTH"], 2) * int(p["SIZE"], 2)
            except (KeyError, ValueError):
                pass
            continue
        if not t.startswith("$"):
            continue                       # a submodule instance (hierarchical netlist)
        cells += 1
        if FLOP_RX.match(t):
            flops += 1
            ge += weights.get("dff", default_w)
        elif LATCH_RX.match(t):
            latches += 1
            ge += weights.get("latch", default_w)
        elif t in weights:
            ge += weights[t]
        else:
            ge += default_w
            unweighted += 1
    return dict(cells=cells, flops=flops, latches=latches, ge=ge, mem_bits=mem_bits, unweighted=unweighted)


def synth(r, cfg, prof, coeff):
    """Out-of-gate yosys generic synthesis of DUT_TOP (no liberty): flattened totals + per-module numbers."""
    rc = cfg.get("rtl", {})
    top = rc.get("top") or prof.get("DUT_TOP")
    if not shutil.which("yosys"):
        r.add("resource", "cells", kind="not_attributable", status="NOT_RUN", detail="yosys not on PATH")
        return
    rtl_dir, files = rtl_sources(cfg, prof, (".sv", ".v", ".svh", ".vh"))
    files = [relpath(f) for f in files]
    if not files or not top:
        r.add("resource", "cells", kind="not_attributable",
              detail=f"no Verilog/SV sources under {rtl_dir}/ or no DUT_TOP (generated RTL: set rtl.files in metrics.json)")
        return
    read, fe = _yosys_read(cfg, prof, files, top)
    os.makedirs(CAPTURE, exist_ok=True)
    flat, hier, ltp = (os.path.join(CAPTURE, x) for x in ("synth_flat.json", "synth_hier.json", "synth_ltp.txt"))
    for x in (flat, hier, ltp):
        if os.path.exists(x):
            os.remove(x)
    common = "proc; opt -full; wreduce; alumacc; opt; memory -nomap; opt_clean; techmap; opt -fast; opt_clean"
    script = (f"{read}; hierarchy -top {top}; design -save elab; "
              f"flatten; {common}; write_json {flat}; tee -q -o {ltp} ltp -noff; "
              f"design -load elab; {common}; write_json {hier}")
    t0 = time.monotonic()
    try:
        res = subprocess.run(["yosys", "-q", "-p", script], cwd=ROOT, capture_output=True, text=True,
                             timeout=int(rc.get("timeout_s", 1800)))
    except subprocess.TimeoutExpired:
        r.add("resource", "cells", kind="not_attributable", status="NOT_RUN", source="yosys",
              detail="generic synthesis timed out (metrics.json rtl.timeout_s)")
        return
    dt = time.monotonic() - t0
    if res.returncode != 0 or not os.path.exists(flat):
        r.add("resource", "cells", kind="not_attributable", status="NOT_RUN", source=f"yosys ({fe})",
              detail="generic synthesis failed (set rtl.files / rtl.frontend / rtl.defines / rtl.exclude in "
                     "metrics.json): " + _first_error(res.stdout + res.stderr))
        return
    gec = coeff.get("gate_equivalents", {})
    weights, dw = gec.get("weights", {}), gec.get("default", 1.0)
    src = f"yosys {fe} generic synth (proc/opt/memory -nomap/techmap, no liberty), top={top}"
    mods = json.load(open(flat))["modules"]
    s = _netlist_stats(mods.get(top) or next(iter(mods.values())), weights, dw)
    r.add("resource", "cells", float(s["cells"]), "cells", "estimated", None, src,
          f"generic gate-level cells, flattened ({dt:.0f} s); no liberty, so a trend number")
    r.add("resource", "flops", float(s["flops"]), "flops", "measured", None, src, "1-bit $_DFF* cells after techmap")
    if s["latches"]:
        r.add("resource", "latches", float(s["latches"]), "latches", "measured", None, src, "$_DLATCH* / $_SR_ cells")
    r.add("resource", "memory_bits", float(s["mem_bits"]), "bits", "measured", None, src,
          "$mem_v2 arrays kept unmapped (memory -nomap): WIDTH x SIZE")
    r.add("resource", "gate_equivalents", round(s["ge"], 1), "GE", "estimated", None, "coefficients:gate_equivalents",
          f"generic cells x NAND2-equivalent weights; {s['unweighted']} cell(s) at the default weight")
    lv = None
    if os.path.exists(ltp):
        m = re.search(r"length=(\d+)", open(ltp).read())
        lv = int(m.group(1)) if m else None
    if lv is not None:
        r.add("resource", "comb_path_levels", float(lv), "levels", "measured", None, "yosys ltp -noff (flattened)",
              "longest topological path through generic cells, flops cut")
        fe_ = coeff.get("fmax_estimate", {})
        if fe_.get("ns_per_level"):
            ns = lv * fe_["ns_per_level"] + fe_.get("clk_overhead_ns", 0.0)
            r.add("resource", "fmax_mhz", round(1000.0 / ns, 1) if ns > 0 else None, "MHz", "estimated", None,
                  "coefficients:fmax_estimate", f"1 / ({lv} levels x {fe_['ns_per_level']} ns + "
                  f"{fe_.get('clk_overhead_ns', 0.0)} ns); no liberty timing - trend only, never sign-off")
    else:
        r.add("resource", "comb_path_levels", kind="not_attributable", source="yosys ltp", detail="ltp gave no length")
    if os.path.exists(hier) and cfg.get("per_module", True):
        hm = json.load(open(hier))["modules"]
        inst = {}
        for m in hm.values():
            for c in m.get("cells", {}).values():
                if not c["type"].startswith("$"):
                    inst[c["type"]] = inst.get(c["type"], 0) + 1
        for name, m in sorted(hm.items()):
            if m.get("attributes", {}).get("blackbox"):
                continue
            ms = _netlist_stats(m, weights, dw)
            nm = re.sub(r"^\$paramod\\\\?|\\", "", name)
            det = f"per module definition (own cells only, submodules excluded); {inst.get(name, 1 if name == top else 0)} instance(s)"
            r.add("resource", "cells", float(ms["cells"]), "cells", "estimated", None, src + " (hierarchical)", det, scope=nm)
            r.add("resource", "flops", float(ms["flops"]), "flops", "measured", None, src + " (hierarchical)", det, scope=nm)
            if ms["mem_bits"]:
                r.add("resource", "memory_bits", float(ms["mem_bits"]), "bits", "measured", None, src + " (hierarchical)",
                      det, scope=nm)


def lint(r, cfg, prof):
    """verilator --lint-only -Wall over the RTL (out-of-gate re-run): warning / error counts."""
    rc = cfg.get("rtl", {})
    top = rc.get("top") or prof.get("DUT_TOP")
    if not shutil.which("verilator"):
        r.add("design", "lint_warnings", kind="not_attributable", status="NOT_RUN", detail="verilator not on PATH")
        return
    _, files = rtl_sources(cfg, prof, (".sv", ".v"))
    files = [relpath(f) for f in files]
    if not files:
        r.add("design", "lint_warnings", kind="not_attributable", detail="no Verilog/SV RTL sources")
        return
    pkgs = [f for f in files if re.search(r"(_pkg|_defs|pkg)\.sv$", f)]
    files = pkgs + [f for f in files if f not in pkgs]
    incs = sorted({os.path.dirname(f) or "." for f in files})
    cmd = (["verilator", "--lint-only", "-Wall", "-Wno-fatal", "--timing"] + (["--top-module", top] if top else [])
           + [f"-I{i}" for i in incs] + [f"-D{d}" for d in rc.get("defines", [])] + rc.get("lint_args", []) + files)
    env = dict(os.environ)
    env.pop("VERILATOR_ROOT", None)
    try:
        res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=600, env=env)
    except subprocess.TimeoutExpired:
        r.add("design", "lint_warnings", kind="not_attributable", status="NOT_RUN", detail="verilator lint timed out")
        return
    out = res.stderr + res.stdout
    w = len(re.findall(r"^%Warning-", out, re.M))
    e = len(re.findall(r"^%Error(?!: Exiting due to)", out, re.M))
    src = "verilator --lint-only -Wall (out-of-gate re-run, all warnings on)"
    r.add("design", "lint_warnings", float(w), "warnings", "measured", None, src, "the repo's own lint may waive some")
    r.add("design", "lint_errors", float(e), "errors", "measured", "FAIL" if e else None, src,
          (out.strip().splitlines() or [""])[0][:200] if e else None)


# --------------------------------------------------------------------------------------------------- formal
def sby_depths(path):
    """{task or '': depth} from an .sby [options] section ('depth N' or 'task: depth N')."""
    d, sec = {}, None
    for ln in open(path, errors="replace"):
        s = ln.strip()
        if s.startswith("["):
            sec = s
            continue
        if sec == "[options]":
            m = re.match(r"(?:([\w ]+):\s*)?depth\s+(\d+)", s)
            if m:
                for t in (m.group(1) or "").split() or [""]:
                    d[t] = int(m.group(2))
    return d


def formal(r, cfg):
    files = [f for f in walk(["*.sby"]) if not os.path.basename(f).startswith("_")]
    if not files:
        r.add("formal", "sby_jobs", kind="not_attributable", detail="no *.sby in the repo")
        return
    n = ran = ok = 0
    for sby in files:
        d, base = os.path.dirname(sby), os.path.splitext(os.path.basename(sby))[0]
        tasks = sby_tasks(sby)
        depths = sby_depths(sby)
        for t in tasks or [None]:
            n += 1
            name = f"{base}.{t}" if t else base
            job = f"{base}_{t}" if t else base
            cands = [os.path.join(d, x, "status") for x in (job, "_" + job)]   # plain or tool-adapted run
            have = [c for c in cands if os.path.exists(c)]
            stf = max(have, key=os.path.getmtime) if have else cands[0]
            dep = depths.get(t or "", depths.get(""))
            if have:
                s = open(stf).read().split()
                st = s[0] if s else "?"
                ran += 1
                ok += st == "PASS"
                r.add("formal", name, float(dep) if dep is not None else None, "depth" if dep is not None else None,
                      "measured", st, relpath(stf), f"depth {dep} from {relpath(sby)}" if dep is not None else None)
            else:
                r.add("formal", name, kind="not_attributable", status="NOT_RUN", source=relpath(stf),
                      detail="no status file (formal not run)")
    r.add("formal", "jobs_total", float(n), "jobs", "measured", None, f"{len(files)} .sby file(s)", "per [tasks] entry")
    r.add("formal", "jobs_run", float(ran), "jobs", "measured", None, "status files present")
    r.add("formal", "jobs_pass", float(ok), "jobs", "measured", "PASS" if ran and ok == ran else (None if not ran else "FAIL"),
          "status files present", f"{ok}/{ran} run job(s) PASS")


# --------------------------------------------------------------------------------------------------- ai / swarm
def model_class(model):
    m = (model or "").lower()
    return next((c for c in ("opus", "sonnet", "haiku") if c in m), "other")


def ai(r, coeff, since_ts):
    """Rows from the last swarm run; returns its JSON (with _tokens) when fresh, else None."""
    p = rel("docker/last-run-metrics.json")
    if not os.path.exists(p):
        r.add("ai", "tokens_total", kind="not_attributable", status="NOT_RUN",
              detail="no swarm run recorded (docker/last-run-metrics.json absent)")
        return None
    mt = datetime.datetime.fromtimestamp(os.path.getmtime(p), datetime.timezone.utc)
    mts = mt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if since_ts and mts <= since_ts:
        r.add("ai", "tokens_total", kind="not_attributable", status="NOT_RUN", source="docker/last-run-metrics.json",
              detail=f"no swarm run since the previous collection (file written {mts}, previous run {since_ts})")
        return None
    d = json.load(open(p))
    src = f"docker/last-run-metrics.json ({mts})"
    st = "PASS" if d.get("rc", 0) == 0 else "FAIL"
    cls = coeff.get("inference_energy_wh_per_1k_tokens", {}).get("classes", {})
    total_tok, total_wh = 0, 0.0
    models = d.get("models")
    if models:
        for model, u in models.items():
            k = {"input": u.get("input", 0), "output": u.get("output", 0), "cache_read": u.get("cache_read", 0),
                 "cache_creation": u.get("cache_creation", 0)}
            tok = sum(k.values())
            total_tok += tok
            for kk, v in k.items():
                r.add("ai", f"tokens_{kk}", float(v), "tokens", "measured", None, src, scope=model)
            r.add("ai", "tokens_total", float(tok), "tokens", "measured", None, src, scope=model)
            if u.get("cost_usd") is not None:
                r.add("ai", "cost_usd", float(u["cost_usd"]), "USD", "measured", None, src,
                      "as reported by the Claude Code CLI (modelUsage.costUSD)", scope=model)
            c = cls.get(model_class(model)) or cls.get("other")
            if c:
                wh = sum(k[kk] / 1000.0 * c.get(kk, 0) for kk in k)
                total_wh += wh
                r.add("ai", "energy_wh", round(wh, 3), "Wh", "estimated", None,
                      f"coefficients:inference_energy_wh_per_1k_tokens.{model_class(model)}",
                      "measured tokens x per-1k-token class coefficients - a yardstick, not a footprint", scope=model)
    else:                                               # kit <= v0.4 file: one total per model
        for row in d.get("agents", []):
            total_tok += row.get("tokens") or 0
            r.add("ai", "tokens_total", row.get("tokens"), "tokens", "measured", row.get("status"), src,
                  "input+output+cache (no per-kind split in this file version)", scope=row.get("model", ""))
    r.add("ai", "tokens_total", float(total_tok), "tokens", "measured", st, src, f"swarm exit {d.get('rc')}")
    if d.get("total_cost_usd") is not None:
        r.add("ai", "cost_usd", float(d["total_cost_usd"]), "USD", "measured", None, src, "CLI total_cost_usd")
    if total_wh:
        r.add("ai", "energy_wh", round(total_wh, 3), "Wh", "estimated", None,
              "coefficients:inference_energy_wh_per_1k_tokens", "sum over models")
    if d.get("duration_ms") is not None:
        r.add("ai", "duration_s", round(d["duration_ms"] / 1000.0, 1), "s", "measured", None, src)
    if d.get("num_turns") is not None:
        r.add("ai", "turns", float(d["num_turns"]), "turns", "measured", None, src)
    r.add("ai", "per_agent_tokens", kind="not_attributable", source=src,
          detail="the CLI's modelUsage is per model and aggregates subagents; a per-agent split needs a stream-json "
                 "capture of the run")
    d["_tokens"] = total_tok
    return d


def branch_diff(r):
    br = sh("git rev-parse --abbrev-ref HEAD")
    dflt = (sh("git symbolic-ref --short refs/remotes/origin/HEAD") or "").replace("origin/", "")
    if not dflt:
        dflt = next((b for b in ("main", "master") if sh(f"git rev-parse --verify -q origin/{b}")), "")
    if not br or br == "HEAD" or not dflt or br == dflt:
        return
    base = sh(f"git merge-base origin/{dflt} HEAD")
    if not base:
        r.add("ai", "branch_lines_added", kind="not_attributable", detail=f"no merge-base with origin/{dflt} (shallow clone?)")
        return
    add = rem = files = 0
    for ln in sh(f"git diff --numstat {base}..HEAD").splitlines():
        a, b, _ = (ln.split("\t") + ["", ""])[:3]
        files += 1
        add += int(a) if a.isdigit() else 0
        rem += int(b) if b.isdigit() else 0
    src = f"git diff --numstat <merge-base with origin/{dflt}>..HEAD"
    r.add("ai", "branch_files_changed", float(files), "files", "measured", None, src, f"branch {br}")
    r.add("ai", "branch_lines_added", float(add), "lines", "measured", None, src)
    r.add("ai", "branch_lines_removed", float(rem), "lines", "measured", None, src)


# --------------------------------------------------------------------------------------------------- code lines
CODE_EXCLUDE = ["metrics/metrics.db", "metrics/dashboard.html", "metrics/_capture/*", "*.lock", "package-lock.json",
                "*.min.js", "docker/last-run-metrics.json"]
FIX_RX = re.compile(r"^(fix|bugfix|hotfix|revert)(\(.*?\))?!?:|\b(fix(es|ed)?|bug|repair|regression|broken|correct)\b",
                    re.I)
TRAILER_RX = re.compile(r"^Co-Authored-By:\s*(Claude[^<\n]*?)\s*<", re.I | re.M)


def _commits(rng, cfg):
    """[(sha, subject, ai_model or None, kind, added, removed)] for a git range; binary + excluded paths skipped.
    AI = a `Co-Authored-By: Claude ...` trailer (model = the trailer text, as the repo convention wrote it) or a
    Claude / bot author.  kind = fix (subject matches FIX_RX) | new."""
    import fnmatch
    excl = CODE_EXCLUDE + cfg.get("code_lines", {}).get("exclude", [])
    out = sh(f"git log --no-merges --numstat --format='@@%H%x1f%an%x1f%s%x1f%(trailers:key=Co-Authored-By,valueonly,separator=%x1e)' {rng}",
             timeout=120)
    res, cur = [], None
    for ln in out.splitlines():
        if ln.startswith("@@"):
            h, an, subj, tr = (ln[2:].split("\x1f") + ["", "", ""])[:4]
            m = re.search(r"(Claude[^<\x1e]*?)\s*<", tr or "", re.I)
            model = m.group(1).strip() if m else ("Claude (author)" if re.search(r"claude|\[bot\]", an, re.I) else None)
            cur = [h[:7], subj, model, "fix" if FIX_RX.search(subj) else "new", 0, 0]
            res.append(cur)
        elif cur and "\t" in ln:
            a, b, path = (ln.split("\t") + ["", "", ""])[:3]
            if not (a.isdigit() and b.isdigit()) or any(fnmatch.fnmatch(path, x) for x in excl):
                continue
            cur[4] += int(a)
            cur[5] += int(b)
    return res


def code_lines(r, cfg, prev_sha, swarm):
    """AI code-line economics.
    (1) The last swarm run, when docker/last-run-metrics.json is fresh and carries start_sha..end_sha (kit >= 0.6):
        exact CLI tokens / cost over the lines that run committed -> tokens_per_line, cost_per_line_usd (overall and
        per model: the model's share of the tokens over all of the run's lines - the CLI cannot split lines by model).
    (2) Every commit since the previous collection (or all reachable history on the first run): lines by AI vs human,
        AI lines by trailer model, generated (new code) vs fixed (churn of fix commits)."""
    src_note = "git log --numstat (binary + metrics data files excluded)"
    if swarm and swarm.get("start_sha") and swarm.get("end_sha"):
        rng = f"{swarm['start_sha']}..{swarm['end_sha']}"
        cs = _commits(rng, cfg)
        gen = sum(c[4] for c in cs if c[3] == "new")
        fix = sum(c[4] + c[5] for c in cs if c[3] == "fix")
        changed = sum(c[4] + c[5] for c in cs)
        src = f"{src_note}, swarm run {rng}"
        r.add("ai", "run_commits", float(len(cs)), "commits", "measured", None, src)
        r.add("ai", "run_lines_generated", float(gen), "lines", "measured", None, src, "lines added by non-fix commits")
        r.add("ai", "run_lines_fixed", float(fix), "lines", "measured", None, src, "lines added + removed by fix commits")
        r.add("ai", "run_lines_changed", float(changed), "lines", "measured", None, src, "added + removed, all commits")
        tok, cost = swarm.get("_tokens"), swarm.get("total_cost_usd")
        if changed and tok:
            r.add("ai", "tokens_per_line", round(tok / changed, 1), "tokens/line", "measured", None, src,
                  f"{tok:,} tokens / {changed:,} changed lines (both measured)")
        else:
            r.add("ai", "tokens_per_line", kind="not_attributable", source=src,
                  detail="the swarm run committed no countable lines" if tok else "no token count for the run")
        if changed and cost is not None:
            r.add("ai", "cost_per_line_usd", round(cost / changed, 5), "USD/line", "measured", None, src,
                  f"CLI total_cost_usd {cost} / {changed:,} lines")
        if changed and fix:
            r.add("ai", "cost_per_fixed_line_usd", round(cost / fix, 5) if cost is not None else None, "USD/line",
                  "measured" if cost is not None else "not_attributable", None, src,
                  "whole-run cost over fix-commit lines only (an upper bound per fixed line)")
        for model, u in (swarm.get("models") or {}).items():
            mt = sum(u.get(k, 0) for k in ("input", "output", "cache_read", "cache_creation"))
            if changed:
                r.add("ai", "tokens_per_line", round(mt / changed, 1), "tokens/line", "measured", None, src,
                      "this model's tokens over all lines of the run (the CLI cannot split lines by model)", scope=model)
                if u.get("cost_usd") is not None:
                    r.add("ai", "cost_per_line_usd", round(u["cost_usd"] / changed, 5), "USD/line", "measured", None,
                          src, "this model's cost over all lines of the run", scope=model)
    shallow = sh("git rev-parse --is-shallow-repository") == "true"
    if prev_sha and sh(f"git cat-file -e {prev_sha}^{{commit}} && echo ok") == "ok":
        rng, what = f"{prev_sha}..HEAD", f"since the previous collection ({prev_sha})"
    else:
        rng, what = "HEAD", "all reachable history" + (" (SHALLOW clone: partial)" if shallow else "")
    cs = _commits(rng, cfg)
    src = f"{src_note}, {what}"
    ai_ = [c for c in cs if c[2]]
    hum = [c for c in cs if not c[2]]
    ai_ch = sum(c[4] + c[5] for c in ai_)
    hu_ch = sum(c[4] + c[5] for c in hum)
    r.add("ai", "ai_commits", float(len(ai_)), "commits", "measured", None, src,
          "commits with a Co-Authored-By: Claude trailer (or a Claude / bot author)")
    r.add("ai", "ai_lines_generated", float(sum(c[4] for c in ai_ if c[3] == "new")), "lines", "measured", None, src,
          "lines added by AI non-fix commits")
    r.add("ai", "ai_lines_fixed", float(sum(c[4] + c[5] for c in ai_ if c[3] == "fix")), "lines", "measured", None, src,
          "lines added + removed by AI fix commits")
    r.add("ai", "human_lines_changed", float(hu_ch), "lines", "measured", None, src, f"{len(hum)} commit(s)")
    if ai_ch + hu_ch:
        r.add("ai", "ai_share_pct", round(100.0 * ai_ch / (ai_ch + hu_ch), 1), "%", "measured", None, src,
              f"AI {ai_ch:,} of {ai_ch + hu_ch:,} changed lines")
    by = {}
    for c in ai_:
        d = by.setdefault(c[2], [0, 0, 0])
        d[0] += 1
        d[1] += c[4] if c[3] == "new" else 0
        d[2] += c[4] + c[5] if c[3] == "fix" else 0
    for model, (n, g, fx) in sorted(by.items()):
        det = "model as written in the commit trailer (a repo convention; not proof of the model that ran)"
        r.add("ai", "ai_commits", float(n), "commits", "measured", None, src, det, scope=f"trailer: {model}")
        r.add("ai", "ai_lines_generated", float(g), "lines", "measured", None, src, det, scope=f"trailer: {model}")
        r.add("ai", "ai_lines_fixed", float(fx), "lines", "measured", None, src, det, scope=f"trailer: {model}")


# --------------------------------------------------------------------------------------------------- regressions
LOWER_BETTER_UNITS = {"s", "core-s", "MiB", "Wh", "USD", "USD/line", "tokens/line", "warnings", "errors"}
# no better-or-worse direction: these describe the run, they are not a quality
NO_DIRECTION = {"cpu_util_pct", "runner_vcpu", "runner_ram_mb", "ai_share_pct", "ai_commits", "run_commits",
                "human_lines_changed", "run_lines_changed", "run_lines_generated", "ai_lines_generated",
                "ai_lines_fixed", "run_lines_fixed", "turns", "duration_s"}


def _direction(cat, name, unit, policy):
    """up = higher is better, down = lower is better, None = no opinion.  Time / memory / energy / cost units decide
    first (a flow named `make coverage` is a duration, not a coverage %), then the name regexes in coefficients."""
    if name in NO_DIRECTION:
        return None
    if cat == "flow" or unit in LOWER_BETTER_UNITS:
        return "down"
    for rx, d in policy.get("direction", []):
        if re.search(rx, name):
            return d
    return None


def regressions(con, run_id, coeff):
    """[(category, scope, name, cur, prev, pct, unit, why)] vs the previous run on the same branch that has the same
    metric (value non-NULL, not not_attributable).  Advisory only."""
    pol = coeff.get("regression", {})
    band = float(pol.get("dead_band_pct", 2.0))
    row = con.execute("SELECT git_branch FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not row:
        return []
    br = row[0]
    prev_runs = [x[0] for x in con.execute("SELECT run_id FROM runs WHERE run_id<? AND git_branch IS ? "
                                           "ORDER BY run_id DESC LIMIT 20", (run_id, br))]
    if not prev_runs:
        return []
    out = []
    cur = con.execute("SELECT category, scope, name, value, unit, status, kind FROM metrics WHERE run_id=?",
                      (run_id,)).fetchall()
    for cat, scope, name, v, unit, st, kind in cur:
        for pr in prev_runs:
            p = con.execute("SELECT value, status, kind FROM metrics WHERE run_id=? AND category=? AND scope=? AND name=?"
                            " AND kind!='not_attributable' LIMIT 1", (pr, cat, scope or "", name)).fetchone()
            if p:
                break
        else:
            continue
        pv, pst, _ = p
        if pst == "PASS" and st == "FAIL":
            out.append((cat, scope, name, v, pv, None, unit, "PASS -> FAIL"))
            continue
        if v is None or pv is None or kind == "not_attributable":
            continue
        d = _direction(cat, name, unit, pol)
        if not d:
            continue
        timing = cat == "flow" or unit in ("s", "core-s", "MiB")
        b = float(pol.get("time_dead_band_pct", 25.0)) if timing else band
        if timing and abs(v - pv) < float(pol.get("time_min_delta", 2.0)):
            continue                                     # run-to-run jitter on a short flow is not a regression
        if pv == 0:
            worse = (d == "down" and v > 0) or (d == "up" and v < 0)
            pct = None
        else:
            pct = 100.0 * (v - pv) / abs(pv)
            worse = (d == "down" and pct > b) or (d == "up" and pct < -b)
        if worse:
            out.append((cat, scope, name, v, pv, pct, unit, f"{'higher' if d == 'down' else 'lower'} is worse"))
    return out


# --------------------------------------------------------------------------------------------------- db
V2_RUN_COLS = [("run_key", "TEXT"), ("trig", "TEXT"), ("runner", "TEXT"), ("runner_vcpu", "INTEGER"),
               ("runner_ram_mb", "INTEGER"), ("collector_ver", "TEXT"), ("regressions", "INTEGER")]


def migrate(con):
    """Bring a v1 metrics.db to v2 in place: ADD COLUMN only, every existing row kept."""
    have = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
    for c, t in V2_RUN_COLS:
        if c not in have:
            con.execute(f"ALTER TABLE runs ADD COLUMN {c} {t}")
    if "scope" not in {r[1] for r in con.execute("PRAGMA table_info(metrics)")}:
        con.execute("ALTER TABLE metrics ADD COLUMN scope TEXT NOT NULL DEFAULT ''")
    con.execute("CREATE INDEX IF NOT EXISTS idx_runs_key ON runs(run_key)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_metrics_key ON metrics(category, scope, name)")
    con.commit()


def open_db(path):
    con = sqlite3.connect(path)
    con.executescript(open(SCHEMA).read())
    migrate(con)
    return con


def import_runs(con, src_db, host):
    """Merge the runs of another metrics.db (v1 or v2) - new run ids, rows copied verbatim so kind/status are kept.
    A run already present (same ts_utc + git_sha, any host) is skipped, so the import can be repeated."""
    n_runs = n_rows = 0
    src = sqlite3.connect(src_db)
    rcols = [r[1] for r in src.execute("PRAGMA table_info(runs)")]
    mcols = {r[1] for r in src.execute("PRAGMA table_info(metrics)")}
    want = ["run_id", "ts_utc", "git_sha", "git_branch", "git_dirty", "host", "tools", "note"] + [c for c, _ in V2_RUN_COLS]
    sel = ", ".join(c if c in rcols else "NULL" for c in want)
    for row in src.execute(f"SELECT {sel} FROM runs ORDER BY run_id"):
        d = dict(zip(want, row))
        if con.execute("SELECT 1 FROM runs WHERE ts_utc=? AND git_sha IS ?", (d["ts_utc"], d["git_sha"])).fetchone():
            continue
        d["note"] = (d["note"] + " | " if d["note"] else "") + f"imported from {d['host']}"
        d["host"] = host
        d["trig"] = d["trig"] or "railway"
        cols = [c for c in want if c != "run_id"]
        cur = con.execute(f"INSERT INTO runs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                          [d[c] for c in cols])
        scope = "scope" if "scope" in mcols else "''"
        rows = src.execute(f"SELECT category, name, value, unit, status, kind, source, detail, {scope} FROM metrics "
                           "WHERE run_id=?", (d["run_id"],)).fetchall()
        con.executemany("INSERT INTO metrics (run_id, category, name, value, unit, status, kind, source, detail, scope) "
                        f"VALUES ({cur.lastrowid},?,?,?,?,?,?,?,?,?)", rows)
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


# --------------------------------------------------------------------------------------------------- main
def main():
    global QUIET
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="", help="comma/space separated root make targets to run and time first")
    ap.add_argument("--note", default="")
    ap.add_argument("--db", default=DB)
    ap.add_argument("--run-key", default="", help="idempotency key; re-collecting the same key replaces that run")
    ap.add_argument("--once-per-sha", action="store_true",
                    help="do nothing if this commit + trigger is already collected and the tree is clean")
    ap.add_argument("--trigger", default="", help="local | ci | railway | codespaces | swarm (default: detected)")
    ap.add_argument("--make-arg", action="append", default=[], metavar="VAR=VAL",
                    help="extra make argument for every flow (repeatable), e.g. VERILATOR=/opt/v/bin/verilator")
    ap.add_argument("--no-synth", action="store_true", help="skip the yosys generic synthesis + verilator lint")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--import-dir", default="", help="merge the runs of DIR/runs/*/metrics.db (host railway/<service>)")
    ap.add_argument("--rr-run", default="", metavar="DIR", help="(re)write the 'rr' rows of the latest local run")
    ap.add_argument("--power-into-latest", action="store_true",
                    help="(re)write the 'power' rows of the latest run via the repo hook power(r, ctx)")
    ap.add_argument("--init", action="store_true", help="write a starter metrics/metrics.json (if absent)")
    a = ap.parse_args()
    QUIET = a.quiet
    prof, cfg, coeff = profile(), load_config(), load_coeff()
    if a.init:
        return init_config(prof)
    con = open_db(a.db)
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
        local.power(r, Ctx(cfg, prof, [], coeff))
        con.commit()
        print(f"collect: run {row[0]}: {r.n} power rows written -> {os.path.relpath(a.db, ROOT)}")
        return 0

    trig = a.trigger or detect_trigger()
    sha = sh("git rev-parse --short HEAD") or os.environ.get("RAILWAY_GIT_COMMIT_SHA", "")[:7]
    branch = sh("git rev-parse --abbrev-ref HEAD") or os.environ.get("RAILWAY_GIT_BRANCH", "")
    dirty = 1 if sh("git status --porcelain --untracked-files=no") else 0
    if a.once_per_sha and not dirty and con.execute("SELECT 1 FROM runs WHERE git_sha=? AND trig=?",
                                                    (sha, trig)).fetchone():
        print(f"collect: up to date: {sha} ({trig}) already collected; nothing run")
        return 0
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    key = a.run_key or f"{sha}/{trig}/{os.environ.get('GITHUB_RUN_ID') or ts}"
    old = con.execute("SELECT run_id FROM runs WHERE run_key=?", (key,)).fetchall()
    for (rid,) in old:                                   # idempotent: same key replaces that run
        con.execute("DELETE FROM metrics WHERE run_id=?", (rid,))
        con.execute("DELETE FROM runs WHERE run_id=?", (rid,))
    prev_ts = (con.execute("SELECT MAX(ts_utc) FROM runs").fetchone() or [None])[0]
    prev_sha = (con.execute("SELECT git_sha FROM runs WHERE git_sha IS NOT NULL AND git_sha != '' AND "
                            "(host IS NULL OR host NOT LIKE 'railway/%') ORDER BY run_id DESC LIMIT 1").fetchone()
                or [None])[0]
    desc, vcpu, ram, _ = runner_info()
    cur = con.execute("INSERT INTO runs (ts_utc, git_sha, git_branch, git_dirty, host, tools, note, run_key, trig, "
                      "runner, runner_vcpu, runner_ram_mb, collector_ver) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (ts, sha, branch, dirty, os.uname().nodename, json.dumps(tool_versions()), a.note, key, trig,
                       desc, vcpu, ram, COLLECTOR_VERSION))
    r = Run(con, cur.lastrowid)
    flows = [f for f in re.split(r"[,\s]+", a.run) if f]
    totals = run_flows(r, flows, trig, cfg, a.make_arg) if flows else (0.0, 0.0, 0.0)
    compute_totals(r, flows, totals, trig, coeff)
    if auto_on(cfg, "design"):
        design(r, cfg, prof)
    declared(r, cfg)
    ctx = Ctx(cfg, prof, flows, coeff)
    if local and hasattr(local, "collect"):
        local.collect(r, ctx)
    if auto_on(cfg, "junit"):
        junit(r, cfg)
    if auto_on(cfg, "lcov"):
        lcov(r, cfg)
    if auto_on(cfg, "formal"):
        formal(r, cfg)
    if not a.no_synth and auto_on(cfg, "resource"):
        synth(r, cfg, prof, coeff)
    if not a.no_synth and auto_on(cfg, "lint"):
        lint(r, cfg, prof)
    if local and hasattr(local, "power"):
        local.power(r, ctx)
    if auto_on(cfg, "swarm") and auto_on(cfg, "ai"):
        swarm_run = ai(r, coeff, prev_ts)
        branch_diff(r)
        if auto_on(cfg, "code_lines"):
            code_lines(r, cfg, prev_sha, swarm_run)
    con.commit()
    regs = regressions(con, r.run_id, coeff)
    con.execute("UPDATE runs SET regressions=? WHERE run_id=?", (len(regs), r.run_id))
    con.commit()
    for cat, scope, name, v, pv, pct, unit, why in regs:
        print(f"collect: regression: {cat}/{scope + '/' if scope else ''}{name}: {pv} -> {v} {unit or ''}"
              f"{f' ({pct:+.1f}%)' if pct is not None else ''} [{why}]")
    bad = con.execute("SELECT COUNT(*) FROM metrics WHERE run_id=? AND status='FAIL'", (r.run_id,)).fetchone()[0]
    print(f"collect: run {r.run_id} ({key}): {r.n} metric rows -> {os.path.relpath(a.db, ROOT)} "
          f"({bad} FAIL, {len(regs)} advisory regression flag(s))")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
