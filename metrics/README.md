# metrics — DV metrics database + dashboard (swarm-kit)

Shared across the RTL/DV repos by [`markrthomas/dv-swarm-kit`](https://github.com/markrthomas/dv-swarm-kit).
**Kit-owned** (overwritten by `sync.sh`): `collect.py`, `dashboard.py`, `schema.sql`, `metrics.mk`, this README.
**Repo-owned**: `metrics.json` (what this repo measures), optional `collect_local.py`, and the data:
`metrics.db` + `dashboard.html` (both committed; `_capture/` is scratch, git-ignored).

| command | what |
|---|---|
| `make metrics` | run + wall-clock-time `METRICS_FLOWS` (profile; default `CI_TARGET`), then parse the artifacts -> one run in `metrics.db`; exit 1 if any row is FAIL |
| `make metrics METRICS_FLOWS=regress,formal` | a subset |
| `make dashboard` | `metrics.db` -> `dashboard.html` (static page: latest run, trend, Railway runs, history) |
| `make rr-metrics RUN=<RR_DIR>/runs/<ts>` | random-regression rows onto the latest local run |
| `make railway-import` | merge the runs the Railway batch published to the `metrics-data` branch |
| `python3 metrics/collect.py` | collect from whatever artifacts are on disk now (no flows run; may be stale) |

## Rules
- Every value is **measured** (read from an artifact of the run), **estimated** (design parameters or a
  pre-synthesis elaboration) or **not_attributable** (no data source: value NULL, `detail` says why).
- A missing artifact is stored as `NOT_RUN`, never filled in. A skip is not a pass.
- **Not on the gate.** Never add `metrics`/`dashboard` to `regress`/`check`/`ci`, and never make a DV env do extra
  work to produce a number: measurement must not change the thing it measures.
- The Railway batch (`docker/entrypoint.sh ci`, `METRICS=yes`) runs `make metrics` + `make dashboard` and publishes
  `metrics.db`/`dashboard.html` to `metrics-data` (`runs/<UTC>-<sha>/`), never to `main`.

## What is collected automatically
| category | source |
|---|---|
| `flow` | each `METRICS_FLOWS` target: wall time + PASS/FAIL (output in `_capture/flow-<t>.log`) |
| `test` | summaries in those logs (cocotb `TESTS=/PASS=/FAIL=`, UVM report summary, pytest, Bazel); JUnit XML files |
| `coverage` | lcov `*.info` (line %, branch %) |
| `formal` | every `*.sby`, per `[tasks]` entry: `<base>_<task>/status` |
| `design` | RTL files / lines / modules under `RTL_DIR`; static counts of SVA assert/assume/cover + covergroups |
| `resource` | yosys coarse elaboration of `DUT_TOP` (estimated: flop / memory bits, coarse cells) |
| `swarm` | `docker/last-run-metrics.json` (tokens per model, cost) |

Turn one off with `"auto": {"lcov": false}` in `metrics.json`.

## metrics.json (repo-owned)
```json
{
  "title": "CHI -> UCIe bridge",
  "headline_coverage": "line:sim/coverage.info",
  "rtl": {"dir": "src", "top": "chi_to_ucie_bridge", "files": ["src/pkg.sv", "src/*.sv"], "frontend": "slang", "defines": []},
  "auto": {"design": true, "formal": true, "junit": true, "lcov": true, "resource": true, "swarm": true},
  "tests":     [{"name": "smoke", "log": "sim/smoke.log", "regex": "SMOKE PASS: (?P<frames>\\d+) frames"}],
  "extract":   [{"category": "perf", "name": "bw", "file": "sim/perf.log", "regex": "BW ([\\d.]+) Gb/s", "unit": "Gb/s"}],
  "json":      [{"category": "coverage", "name": "functional", "file": "dv/cocotb/fcov.json", "key": "overall", "unit": "%", "pass_if": ">=90"}],
  "estimates": [{"category": "perf", "name": "raw_bw_bound", "value": 32, "unit": "Gb/s", "source": "pkg.sv", "detail": "64b x 500 MHz"}],
  "gaps":      [{"category": "perf", "name": "fmax", "detail": "no timing library / STA in this flow"}],
  "sections":  [["flow", "Flows"], ["test", "Tests"]]
}
```
`tests`: PASS if the regex matches the log (named groups -> value + detail), FAIL if the log exists without a
match, NOT_RUN if there is no log. `pass_if` (`>=80`, `==0`, ...) turns an extracted number into PASS/FAIL.

`collect_local.py` (optional) for anything the declarative rows cannot express:
```python
def collect(r, ctx):          # called on every run; ctx.root / ctx.rel() / ctx.cfg / ctx.profile / ctx.ran_flows
    r.add("perf", "latency", 123.0, "ns", "measured", None, "dv/vlt/logs/lat.log", "p99")
def power(r, ctx):            # optional; also run by `collect.py --power-into-latest`
    ...
```
