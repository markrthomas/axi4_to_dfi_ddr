# metrics — DV metrics database + dashboard (swarm-kit, v2)

Shared across the RTL/DV repos by [`markrthomas/dv-swarm-kit`](https://github.com/markrthomas/dv-swarm-kit)
(v2 since kit v0.5.0, AI code-line economics + banner / step / tier rules since v0.6.0; every repo - including
axi-on-ucie-to-mem and ucie2-pipe7-bridge, whose own stores it replaced - uses it).
**Kit-owned** (overwritten by `sync.sh`): `collect.py`, `dashboard.py`, `schema.sql`, `metrics.mk`,
`coefficients.default.json`, this README.
**Repo-owned**: `metrics.json` (what this repo measures), optional `coefficients.json` (overrides any default
coefficient, key by key), optional `collect_local.py`, and the data: `metrics.db` + `dashboard.html` (both
committed; `_capture/` is scratch, git-ignored).

| command | what |
|---|---|
| `make metrics` | run + measure `METRICS_FLOWS` (profile; default `CI_TARGET`), parse the artifacts, run the out-of-gate yosys / verilator passes -> one run in `metrics.db`; exit 1 iff a row is FAIL |
| `make metrics METRICS_FLOWS=regress,formal` | a subset |
| `make metrics METRICS_ARGS=--no-synth` | skip the yosys synthesis + verilator lint passes |
| `make metrics METRICS_ARGS="--make-arg VERILATOR=/opt/v/bin/verilator"` | pass a make variable to every flow |
| `make metrics METRICS_ARGS=--once-per-sha` | do nothing if this commit + trigger is already collected (clean tree) - safe for push-triggered CI |
| `make dashboard` | `metrics.db` -> `dashboard.html` (self-contained page: KPI cards + sparklines, regressions, history) |
| `make rr-metrics RUN=<RR_DIR>/runs/<ts>` | random-regression rows onto the latest local run |
| `make railway-import` | merge the runs the Railway batch published to the `metrics-data` branch |
| `python3 metrics/collect.py` | collect from whatever artifacts are on disk now (no flows run; may be stale) |

## Rules
- Every value is **measured** (read from an artifact of the run), **estimated** (MODELED from measured inputs x a
  documented coefficient - gate equivalents, Fmax, energy, CI cost; the row's `source` names the coefficient) or
  **not_attributable** (no data source: value NULL, `detail` says why).
- A missing artifact is stored as `NOT_RUN`, never filled in. A skip is not a pass.
- **Not on the gate.** Never add `metrics`/`dashboard` to `regress`/`check`/`ci`, and never make a DV env do extra
  work to produce a number: measurement must not change the thing it measures. Flows are measured from outside
  (wall clock + `os.wait4` rusage of the `make` process tree); the yosys / verilator passes are separate runs.
- **Regression flags are advisory**: each number vs the previous run on the same branch with that metric
  (direction + dead band in coefficients `regression`; durations use a wider band + an absolute floor; PASS->FAIL
  always flags). Printed, stored in `runs.regressions`, shown on the dashboard; never an exit code.
- The Railway batch (`docker/entrypoint.sh ci`, `METRICS=yes`) runs `make metrics` + `make dashboard` and
  publishes `metrics.db`/`dashboard.html` to `metrics-data` (`runs/<UTC>-<sha>/`), never to `main`.

## What is collected (dashboard domains)
| domain | category | source |
|---|---|---|
| Verification | `flow` | each `METRICS_FLOWS` target: wall time + PASS/FAIL (output in `_capture/flow-<t>.log`) |
| | `test` | summaries in those logs (cocotb, UVM report summary, pytest, Bazel); JUnit XML; metrics.json `tests` |
| | `coverage` | lcov `*.info` (line %, branch %); metrics.json `json` (e.g. fcov) |
| | `formal` | every `*.sby` `[tasks]` entry: `[_]<base>_<task>/status` + BMC depth; jobs total / run / pass |
| | `rr` | `make rr-metrics` |
| Design / RTL | `design` | RTL files / lines / modules (testbench, checker, SVA, bind files excluded), per-module lines; concurrent + immediate assert/assume/cover, covergroups; `verilator --lint-only -Wall` warnings / errors |
| | `resource` | yosys generic synthesis of `DUT_TOP`, no liberty: flattened cells, flops, memory bits, comb path levels (measured), gate equivalents + Fmax (estimated); per-module cells / flops |
| CI / compute | `compute` | per flow and total: wall, core-seconds, peak RSS, CPU %; runner vCPU / RAM (cgroup-aware); CPU energy + CI cost (estimated) |
| AI / swarm | `ai` | `docker/last-run-metrics.json` when newer than the previous collection: tokens per model (input / output / cache), CLI cost, duration, turns; energy (estimated); branch diff size vs the default branch |
| | `ai` (code lines) | **swarm run** (`start_sha..end_sha` recorded by `docker/swarm.sh`): lines generated (non-fix commits), fixed (fix-commit churn), changed; **tokens per changed line** and **cost per changed line**, overall and per model (the model's share of the run's tokens / cost over all its lines); **every commit since the previous collection**: AI vs human changed lines, AI share %, AI lines by the model named in the `Co-Authored-By: Claude …` trailer |

Turn one off with `"auto": {"lint": false}` (keys: `design formal junit lcov resource lint ai code_lines`).

**AI code-line rules.** A commit is AI when it carries a `Co-Authored-By: Claude …` trailer (the trailer text is the
model *as the repo convention wrote it* - not proof of the model that ran; exact models come from the swarm's CLI
usage) or has a Claude / bot author. Fix commits: subject `fix:` / `revert:` or containing fix / bug / repair /
regression / correct. Binary files and the metrics data files are not counted (`code_lines.exclude` adds globs).
Tokens and cost per line are attributable only to a swarm run (its tokens are known exactly); commits made in
interactive sessions count toward the AI-vs-human split but have no token figure.

## metrics.json (repo-owned)
```json
{
  "title": "CHI -> UCIe bridge",
  "headline_coverage": "line:sim/coverage.info",
  "kpis": [["perf", "bw"]],
  "rtl": {"dir": "src", "top": "chi_to_ucie_bridge", "files": ["src/pkg.sv", "src/*.sv"], "exclude": ["src/legacy_*"],
          "frontend": "slang", "defines": [], "lint_args": ["-Wno-UNUSEDSIGNAL"], "timeout_s": 1800},
  "per_module": true,
  "auto": {"design": true, "formal": true, "junit": true, "lcov": true, "resource": true, "lint": true, "ai": true},
  "tests":     [{"name": "smoke", "log": "sim/smoke.log", "regex": "SMOKE PASS: (?P<frames>\\d+) frames"}],
  "extract":   [{"category": "perf", "name": "bw", "file": "sim/perf.log", "regex": "BW ([\\d.]+) Gb/s", "unit": "Gb/s"}],
  "json":      [{"category": "coverage", "name": "functional", "file": "dv/cocotb/fcov.json", "key": "overall", "unit": "%", "pass_if": ">=90"}],
  "estimates": [{"category": "perf", "name": "raw_bw_bound", "value": 32, "unit": "Gb/s", "source": "pkg.sv", "detail": "64b x 500 MHz"}],
  "gaps":      [{"category": "perf", "name": "fmax_signoff", "detail": "no timing library / STA in this flow"}],
  "sections":  [["test", "Directed tests"]],
  "flows":     {"lint": {"pass": "\\[lint\\] RTL OK", "fail": "ERROR", "not_run": "SKIP:", "requires": ["dv/build/x.trace"]}},
  "banners":   [{"flow": "formal", "category": "formal", "name": "bmc_depth", "match": "all",
                 "regex": "^\\[FORMAL\\] (?P<scope>\\S+): BMC depth (?P<value>\\d+) (?P<status>PASSED|FAILED)"}],
  "steps":     [{"flow": "ci", "scope": "lint", "at": "start", "regex": "^\\[LINT\\]"}],
  "code_lines": {"exclude": ["generated/*"]}
}
```
`tests`: PASS if the regex matches the log (named groups -> value + detail), FAIL if the log exists without a
match (or matches the optional `fail` regex), NOT_RUN if there is no log. `pass_if` (`>=80`, `==0`, ...) turns an
extracted number into PASS/FAIL.
`flows.<target>` (optional, per flow): without it a flow is PASS iff `make` exits 0. With it: `fail` regex -> FAIL,
`pass` regex -> PASS, `not_run` regex or a tool-absent message -> NOT_RUN (absence is never a failure, a skip is
never a pass), else non-zero exit -> FAIL, else NOT_RUN; `requires` globs that are missing -> not run at all.
`banners`: numbers from a flow's output - named groups `value`, `scope`, `status`; `match` all | first | last.
`steps`: per-step wall time inside one flow from banner timestamps (`at: start` opens a step, `at: end` closes it;
estimated, since C tools block-buffer).

`collect_local.py` (optional) for anything the declarative rows cannot express:
```python
def collect(r, ctx):          # every run; ctx.root / rel() / cfg / profile / ran_flows / coeff
    r.add("perf", "latency", 123.0, "ns", "measured", None, "dv/vlt/logs/lat.log", "p99", scope="rx_path")
def power(r, ctx):            # optional; also run by `collect.py --power-into-latest`
    ...
```

## Schema v2
`runs` gained `run_key trig runner runner_vcpu runner_ram_mb collector_ver regressions`; `metrics` gained `scope`.
`collect.py` / `dashboard.py` migrate a v1 database in place (ADD COLUMN only - every row kept).
