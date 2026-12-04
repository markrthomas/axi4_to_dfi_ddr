# swarm.mk — shared swarm/infra targets, included by the root Makefile (`include swarm.mk`).
# [swarm-kit: shared file, do not fork per repo; repo specifics come from .claude/swarm.env]
# Defines: heavy board board-wait swarm swarm-rr swarm-dry swarm-profile swarm-kit-check batch help-kit
# The repo's own Makefile must NOT define these names.

SWARM_ENV := .claude/swarm.env

# heavy: run one resource-hungry target at a time, machine-wide (UVM/Verilator builds, formal, ci).
# `make heavy T=vlt`. The lock lives in the recipe because Claude Code's permission checker cannot
# match a bare `flock ...` command line, but does allow `make ...`.
HEAVY_LOCK ?= /tmp/$(notdir $(CURDIR))-heavy.lock
HEAVY_WAIT ?= 1800
.PHONY: heavy board board-wait swarm swarm-rr swarm-dry swarm-profile swarm-kit-check batch help-kit
heavy:
	@test -n "$(T)" || { echo "usage: make heavy T=<target>  (e.g. T=vlt)"; exit 2; }
	flock -w $(HEAVY_WAIT) $(HEAVY_LOCK) $(MAKE) $(T)

# swarm status board (tools/swarm/board.py; board files live in $RR_DIR/board): manager view of every worker branch
board:
	python3 tools/swarm/board.py show
board-wait:
	python3 tools/swarm/board.py wait

# run a swarm locally / in a Codespace (needs `claude` on PATH + CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY)
swarm:
	docker/swarm.sh --task docker/swarm-task.md $(if $(MODEL),--model $(MODEL))
swarm-rr:
	docker/swarm.sh --task docker/rr-swarm-task.md $(if $(MODEL),--model $(MODEL))
swarm-dry:
	docker/swarm.sh --dry-run
	docker/swarm.sh --dry-run --task docker/rr-swarm-task.md

# the Railway batch (what the container ENTRYPOINT runs), runnable in a Codespace / checkout too
batch:
	docker/entrypoint.sh ci

swarm-profile:
	@bash -c '. docker/profile.sh; for k in PROJECT GH_REPO DV_ENVS GATE_TARGET CI_TARGET CROSSCHECK_TARGET INFRA_TARGETS HEAVY_TARGETS RTL_DIR MUTATION_FILE RR_DIR RR_STATUS METRICS METRICS_FLOWS METRICS_IMPL; do printf "%-18s %s\n" "$$k" "$${!k}"; done'

# drift check: kit version + the files the kit owns are present; profile names targets that exist
swarm-kit-check:
	@test -f $(SWARM_ENV) || { echo "swarm-kit-check: $(SWARM_ENV) missing"; exit 1; }
	@echo "swarm-kit $$(cat .claude/swarm-kit.version 2>/dev/null || echo '?')"
	@bash -c '. docker/profile.sh; rc=0; \
	  have=" $$($(MAKE) --no-print-directory -pRrq : 2>/dev/null | sed -n "s/^\([A-Za-z0-9_.-][A-Za-z0-9_.-]*\):.*/\1/p" | sort -u | tr "\n" " ") "; \
	  for t in $$GATE_TARGET $$CI_TARGET $$DV_ENVS $$INFRA_TARGETS $$CROSSCHECK_TARGET; do \
	    [[ "$$have" == *" $$t "* ]] || { echo "swarm-kit-check: profile names target \"$$t\" but the Makefile has no such target"; rc=1; }; done; \
	  if [ "$$RR_STATUS" = present ]; then for t in rr-build rr rr-triage rr-replay; do \
	    [[ "$$have" == *" $$t "* ]] || { echo "swarm-kit-check: RR_STATUS=present but no $$t target"; rc=1; }; done; fi; \
	  if [ "$${METRICS_IMPL:-kit}" = kit ]; then for f in metrics/collect.py metrics/dashboard.py metrics/metrics.json; do \
	    [ -f "$$f" ] || { echo "swarm-kit-check: METRICS_IMPL=kit but $$f missing (re-run sync.sh)"; rc=1; }; done; fi; \
	  for f in Dockerfile .claude/agents/swarm-manager.md tools/swarm/board.py; do [ -f "$$f" ] || { echo "swarm-kit-check: $$f missing"; rc=1; }; done; \
	  [ $$rc = 0 ] && echo "swarm-kit-check: OK"; exit $$rc'

# help-kit: the kit's own lines for the repo's `make help` (sync.sh puts `@$(MAKE) --no-print-directory help-kit`
# at the end of the repo's help recipe).  Lists only targets the kit provides; the metrics block appears only when
# the Makefile includes metrics/metrics.mk (METRICS_IMPL=kit).  Values are read from .claude/swarm.env at run time.
help-kit:
	@bash -c '. docker/profile.sh >/dev/null 2>&1; \
	  echo ""; \
	  echo "  Shared DV swarm kit (markrthomas/dv-swarm-kit $$(cat .claude/swarm-kit.version 2>/dev/null || echo ?)):"; \
	  echo "    make swarm               Swarm A: end-to-end re-verification of DV_ENVS ($${DV_ENVS:-?}) via Claude Code"; \
	  echo "    make swarm-rr            Swarm B: random regression (RR_STATUS=$${RR_STATUS:-?}); MODEL=<m> picks the model"; \
	  echo "    make swarm-dry           show what make swarm / make swarm-rr would run"; \
	  echo "    make board | board-wait  swarm status board (worker branches) / wait for the workers"; \
	  echo "    make batch               the Railway batch, locally: docker/entrypoint.sh ci (CI_TARGET=$${CI_TARGET:-?})"; \
	  echo "    make heavy T=<target>    one heavy target at a time, machine-wide ($${HEAVY_TARGETS:-uvm vlt formal ci})"; \
	  echo "    make swarm-profile       print .claude/swarm.env as the kit sees it"; \
	  echo "    make swarm-kit-check     check kit drift + that the profile names real targets"'
	@grep -qE '^-?include +metrics/metrics\.mk' $(firstword $(MAKEFILE_LIST)) || exit 0; \
	 bash -c '. docker/profile.sh >/dev/null 2>&1; \
	  echo ""; \
	  echo "  DV metrics + dashboard (post-gate, never part of check/regress/ci; details: metrics/README.md):"; \
	  echo "    make metrics             run + time METRICS_FLOWS ($${METRICS_FLOWS:-$${CI_TARGET:-ci}}), collect artifacts -> metrics/metrics.db"; \
	  echo "                             (METRICS_FLOWS=a,b for a subset; METRICS_ARGS=--no-synth skips the yosys/lint pass)"; \
	  echo "    make dashboard           render metrics/metrics.db -> metrics/dashboard.html (self-contained)"; \
	  echo "    make railway-import      merge the Railway runs published on branch metrics-data, re-render the dashboard"; \
	  echo "    make rr-metrics RUN=<d>  add a random-regression run ($${RR_DIR:-dv/random}/runs/<ts>) to the latest metrics run"'
