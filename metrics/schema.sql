-- metrics.db — append-only DV run history (swarm-kit: shared file, do not fork per repo).
-- Schema v2 (kit v0.5.0).  collect.py migrates a v1 database in place (ALTER TABLE ADD COLUMN; every existing
-- row is kept, new columns come up NULL / '' = "never measured").
--
-- Every metric row carries a kind:
--   'measured'          read from a real artifact of this run (a log, a status file, coverage.info, rusage, a
--                       yosys netlist, the swarm's CLI usage JSON)
--   'estimated'         MODELED from measured inputs x a documented coefficient (metrics/coefficients*.json):
--                       gate equivalents, Fmax, energy, CI cost - a trend, never a sign-off number
--   'not_attributable'  asked for, but no data source exists: value is NULL and `detail` says why
-- Never store a guessed number as measured.
CREATE TABLE IF NOT EXISTS runs (
  run_id        INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_utc        TEXT NOT NULL,
  git_sha       TEXT,
  git_branch    TEXT,
  git_dirty     INTEGER,
  host          TEXT,            -- hostname, or railway/<service> for an imported batch run
  tools         TEXT,            -- JSON: tool -> version string
  note          TEXT,
  -- v2
  run_key       TEXT,            -- idempotency key "<sha>/<trigger>/<ts>" (re-collecting the same key replaces it)
  trig          TEXT,            -- local | ci | railway | codespaces | swarm
  runner        TEXT,            -- OS / kernel / arch descriptor
  runner_vcpu   INTEGER,
  runner_ram_mb INTEGER,
  collector_ver TEXT,
  regressions   INTEGER          -- advisory regression flags vs the previous run on the same branch
);
CREATE TABLE IF NOT EXISTS metrics (
  run_id   INTEGER NOT NULL REFERENCES runs(run_id),
  category TEXT NOT NULL,        -- flow | compute | test | scenario | coverage | formal | rr | design | resource
                                 -- | power | perf | swarm | ai  (free text; the dashboard groups them into domains)
  name     TEXT NOT NULL,
  value    REAL,                 -- NULL when kind = not_attributable (or a pure status)
  unit     TEXT,
  status   TEXT,                 -- PASS / FAIL / SKIP / NOT_RUN where it applies
  kind     TEXT NOT NULL CHECK (kind IN ('measured', 'estimated', 'not_attributable')),
  source   TEXT,                 -- artifact path or command the value came from
  detail   TEXT,
  -- v2
  scope    TEXT NOT NULL DEFAULT ''   -- module / env / flow / proof / model; '' = whole design or run
);
CREATE INDEX IF NOT EXISTS idx_metrics_run ON metrics(run_id);
