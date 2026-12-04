# metrics/metrics.mk — shared DV metrics targets, included by the root Makefile (`include metrics/metrics.mk`).
# [swarm-kit: shared file, do not fork per repo; repo specifics live in metrics/metrics.json (+ collect_local.py)]
# Defines: metrics dashboard rr-metrics railway-import.  (kit v0.5.0: collector / dashboard v2)  The repo's own Makefile must NOT define these names.
#
# Metrics are NOT on the gate: never add these to regress / check / ci prerequisites (a `make dashboard` render
# check in CI is fine - it reads the committed metrics.db and runs nothing).

# flows `make metrics` runs + times: METRICS_FLOWS from .claude/swarm.env, else CI_TARGET (comma or space list)
METRICS_FLOWS ?= $(shell bash -c '. docker/profile.sh >/dev/null 2>&1; echo "$${METRICS_FLOWS:-$${CI_TARGET:-ci}}"')
METRICS_NOTE ?=
# extra collect.py flags, e.g. --no-synth (skip the yosys/verilator passes), --once-per-sha, --run-key KEY
METRICS_ARGS ?=
METRICS_RR_DIR ?= $(shell bash -c '. docker/profile.sh >/dev/null 2>&1; echo "$${RR_DIR:-dv/random}"')

.PHONY: metrics dashboard rr-metrics railway-import

# run + time the flows, then collect real artifacts into metrics/metrics.db (each value measured / estimated /
# not_attributable); exit 1 if any row is FAIL.  `make metrics METRICS_FLOWS=regress,formal` for a subset.
metrics:
	python3 metrics/collect.py --run "$(METRICS_FLOWS)" --note "$(METRICS_NOTE)" $(METRICS_ARGS)

# render metrics/metrics.db -> metrics/dashboard.html (static page, no external assets)
dashboard:
	python3 metrics/dashboard.py

# random-regression results -> the latest run's 'rr' rows + dashboard:  make rr-metrics RUN=<RR_DIR>/runs/<ts>
rr-metrics:
	@test -n "$(RUN)" || { echo "usage: make rr-metrics RUN=$(METRICS_RR_DIR)/runs/<ts>"; exit 2; }
	@test -f "$(RUN)/triage.json" || $(MAKE) --no-print-directory rr-triage RUN=$(RUN) || true
	python3 metrics/collect.py --rr-run $(RUN)
	$(MAKE) --no-print-directory dashboard

# pull the runs the Railway batch published (docker/publish_metrics.sh -> branch metrics-data) into metrics.db
railway-import:
	@git fetch origin metrics-data || { echo "railway-import: no metrics-data branch yet (nothing published)"; exit 1; }
	rm -rf $(CURDIR)/.railway-import && mkdir -p $(CURDIR)/.railway-import
	git archive FETCH_HEAD runs | tar -x -C $(CURDIR)/.railway-import
	python3 metrics/collect.py --import-dir $(CURDIR)/.railway-import
	rm -rf $(CURDIR)/.railway-import
	$(MAKE) --no-print-directory dashboard
