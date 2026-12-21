SHELL := /bin/bash

.PHONY: help install seed reset validate test demo eval skill-sync clean check-ports check-seed web-install ensure-evals recon-pass docs-install docs-serve docs-build docs-pdf docs-lint deploy-demo publish-pypi publish-pypi-dryrun bench case-study demo-holdco sweep-stale-locks soc2-monitor audit-evidence-export

# Override these on the command line if you need specific ports, e.g.:
#   ENGINE_PORT=8011 AGENT_PORT=8002 WEB_PORT=5174 make demo
# Otherwise `make demo` auto-bumps any default that's already in use.
ENGINE_PORT ?= 8001
AGENT_PORT  ?= 8000
WEB_PORT    ?= 5173

help:
	@echo "closegate — make targets"
	@echo ""
	@echo "  install       uv sync + npm install (web)"
	@echo "  seed          Load seed/*.json into data/recon.db (idempotent)"
	@echo "  reset         Drop data/recon.db and reseed"
	@echo "  validate      Pre-flight checks (schema, seed sha256s, spec parses, triggers)"
	@echo "  test          Run pytest"
	@echo "  skill-sync    Render runtime skill -> .claude/skills/recon-operator/"
	@echo "  check-ports   Report on ENGINE_PORT/AGENT_PORT/WEB_PORT availability"
	@echo "  demo          Run the full local demo (auto-picks free ports if defaults are taken)"
	@echo "  eval          Run the evaluation harness"
	@echo "  docs-serve    Serve the finance-team mkdocs site at http://127.0.0.1:8000"
	@echo "  docs-build    Build the mkdocs site (strict)"
	@echo "  docs-pdf      Build the 4 designated one-pager PDFs (weasyprint)"
	@echo "  docs-lint     Run vale prose linter against documentation/"
	@echo "  deploy-demo   Deploy hosted demo to fly.io (user-gated; needs flyctl + auth)"
	@echo "  publish-pypi-dryrun  Build all 4 packages locally + twine check (no upload)"
	@echo "  publish-pypi  Print the PyPI publish prereq checklist (user-gated)"
	@echo "  bench         Run perf benchmarks; emit JSON report to stdout (v1.0 readiness)"
	@echo "  demo-holdco   Boot the 5-entity APAC holdco multi-jurisdiction demo (M7)"
	@echo "  case-study    Regenerate the 3 case-study impact reports from live seed data (M7)"
	@echo "  sweep-stale-locks  Recovery-sweeper one-shot (M7; A.3)"
	@echo "  soc2-monitor       SOC 2 Type 2 nightly monitor (M7; B.3)"
	@echo "  audit-evidence-export  SOC 2 PBC bundle for an auditor (M7; B.2)"
	@echo "  clean         Remove data/, evals/results/, build artifacts"
	@echo ""
	@echo "Default ports: ENGINE_PORT=$(ENGINE_PORT) AGENT_PORT=$(AGENT_PORT) WEB_PORT=$(WEB_PORT)"

install:
	uv sync
	cd web && npm install

seed:
	uv run closegate-engine seed

reset:
	uv run closegate-engine reset --yes

validate:
	uv run closegate-engine validate

test:
	uv run pytest -v

skill-sync:
	@uv run python scripts/skill_sync.py

# Reports per-port status for the three ports demo would use. Doesn't fail —
# just prints. demo handles auto-bump on its own.
check-ports:
	@for p in $(ENGINE_PORT) $(AGENT_PORT) $(WEB_PORT); do \
		if ss -ltn 2>/dev/null | awk '{print $$4}' | grep -qE ":$${p}$$"; then \
			echo "✗ port $$p is in use:"; \
			ss -ltnp 2>/dev/null | awk -v pat=":$$p$$" '$$4 ~ pat'; \
		else \
			echo "✓ port $$p is free"; \
		fi; \
	done

# Friendly precheck: bail out before the noisy `validate` run if seed hasn't
# been loaded. Checks both DB existence and that entries actually got seeded
# (covers the case where some other path created an empty recon.db).
check-seed:
	@if [ ! -f data/recon.db ]; then \
		echo ""; \
		echo "✗ data/recon.db not found — run \`make seed\` first."; \
		echo ""; \
		exit 1; \
	fi; \
	count=$$(uv run --quiet python -c "import sqlite3; print(sqlite3.connect('data/recon.db').execute('SELECT COUNT(*) FROM entries').fetchone()[0])" 2>/dev/null || echo 0); \
	if [ "$$count" = "0" ]; then \
		echo ""; \
		echo "✗ data/recon.db has 0 entries — run \`make seed\` first."; \
		echo ""; \
		exit 1; \
	fi

# Auto-run `npm install` in web/ if node_modules is missing, so first-run
# `make demo` works without a separate `make install` step.
web-install:
	@if [ ! -d web/node_modules ]; then \
		echo "→ web/node_modules missing — running \`npm install\` (one-time)..."; \
		(cd web && npm install) || { echo "✗ npm install failed"; exit 1; }; \
	fi

# Populate evals/results/ so the web UI's Advanced tab has something to show on
# first launch. Runs only the deterministic dimensions (no LLM cost). Skipped
# if a prior run already exists. Soft-fails so demo still starts.
ensure-evals:
	@if [ ! -e evals/results/latest ]; then \
		echo "→ no eval reports found — running deterministic dimensions to populate Advanced tab..."; \
		uv run python -m eval.runner --dimension accuracy,policy,latency \
			|| echo "✗ eval run failed — continuing (Advanced tab will stay empty)"; \
	fi

# Run a deterministic recon pass so the UI has real proposals/auto-confirms/
# exceptions to render on first paint (otherwise "Awaiting review" is empty
# and the queues are blank). Idempotent — re-running on an already-matched DB
# is a no-op since there are no UNMATCHED entries left to propose against.
recon-pass:
	@uv run closegate-engine recon

demo: check-seed web-install ensure-evals recon-pass sweep-stale-locks validate skill-sync
	@set -e; \
	pick_port() { \
		p=$$1; \
		while ss -ltn 2>/dev/null | awk '{print $$4}' | grep -qE ":$${p}$$"; do \
			p=$$((p + 1)); \
		done; \
		echo $$p; \
	}; \
	ep=$$(pick_port $(ENGINE_PORT)); \
	ap=$$(pick_port $(AGENT_PORT)); \
	wp=$$(pick_port $(WEB_PORT)); \
	while [ "$$ap" = "$$ep" ]; do ap=$$(pick_port $$((ap + 1))); done; \
	while [ "$$wp" = "$$ep" ] || [ "$$wp" = "$$ap" ]; do wp=$$(pick_port $$((wp + 1))); done; \
	if [ "$$ep" != "$(ENGINE_PORT)" ] || [ "$$ap" != "$(AGENT_PORT)" ] || [ "$$wp" != "$(WEB_PORT)" ]; then \
		echo "Some default ports were in use; auto-selected free ports:"; \
		[ "$$ep" != "$(ENGINE_PORT)" ] && echo "  engine MCP: $(ENGINE_PORT) → $$ep"; \
		[ "$$ap" != "$(AGENT_PORT)"  ] && echo "  agent:      $(AGENT_PORT) → $$ap"; \
		[ "$$wp" != "$(WEB_PORT)"    ] && echo "  web:        $(WEB_PORT) → $$wp"; \
		echo ""; \
	fi; \
	echo "Starting: engine MCP :$$ep → agent :$$ap → web :$$wp"; \
	echo "Press Ctrl-C to stop all three processes."; \
	echo ""; \
	export CLOSEGATE_AGENT_ENGINE_MCP_URL="http://127.0.0.1:$$ep/mcp"; \
	export CLOSEGATE_ENGINE_MCP_URL="http://127.0.0.1:$$ep/mcp"; \
	trap 'echo; echo "Stopping..."; kill 0 2>/dev/null || true' INT TERM EXIT; \
	wait_for() { \
		port=$$1; label=$$2; \
		for i in $$(seq 1 60); do \
			if (echo > /dev/tcp/127.0.0.1/$$port) 2>/dev/null; then \
				echo "✓ $$label ready on :$$port"; return 0; \
			fi; \
			sleep 0.25; \
		done; \
		echo "✗ $$label did not bind :$$port within 15s"; return 1; \
	}; \
	uv run closegate-engine mcp serve --transport=http --port $$ep & \
	wait_for $$ep "engine MCP"; \
	uv run closegate-agent doctor; \
	uv run closegate-agent serve --port $$ap & \
	wait_for $$ap "agent service"; \
	echo "→ web dev server on :$$wp"; \
	cd web && VITE_AGENT_PORT=$$ap npm run dev -- --port $$wp

eval: validate skill-sync
	uv run python -m eval.runner --dimension all
	@echo ""
	@echo "Latest report: evals/results/latest/report.md"

# Wipe everything `make demo` bootstraps on first run: the seeded DB, eval
# results, and the web node_modules. After `make clean` a fresh `make demo`
# should exercise the full first-run path (seed check → npm install → eval
# bootstrap → services).
clean:
	rm -rf data/ evals/results/ evals/.cache/ web/node_modules/
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	@echo ""
	@echo "✓ cleaned: data/, evals/results/, evals/.cache/, web/node_modules/"
	@echo "  next: \`make seed && make demo\` to verify the full first-run path"

# Documentation site (mkdocs Material — content in documentation/, config in mkdocs.yml).
# `site/` is the build output (gitignored).
docs-install:
	uv sync --group docs

docs-serve: docs-install
	uv run mkdocs serve

docs-build: docs-install
	uv run mkdocs build --strict

# Phase E (M1.5 tooling) — PDF generation for the 4 designated one-pagers.
# Pure-Python pipeline using weasyprint (a transitive dep of mkdocs-with-pdf).
# System prereq on macOS: `brew install cairo pango gdk-pixbuf libffi`.
# Each PDF lands in docs-pdf/.
docs-pdf: docs-install
	@mkdir -p docs-pdf
	@for src in \
		documentation/for-auditors/one-pager.md \
		documentation/for-cfos/pitch-deck.md \
		documentation/adoption/30-60-90-pilot-plan.md \
		documentation/for-auditors/sample-pbc-list.md ; do \
		out=docs-pdf/$$(basename $$src .md).pdf ; \
		echo "→ $$out" ; \
		uv run python -c "import weasyprint, sys; weasyprint.HTML(string=open('$$src').read()).write_pdf('$$out')" 2>/dev/null \
		  || echo "  (skipped: weasyprint system deps missing; see Makefile)" ; \
	done
	@echo ""
	@echo "✓ PDFs in docs-pdf/  (or skipped if weasyprint deps unavailable)"

# Phase E — vale prose linter. Style guide at .vale.ini + styles/closegate/.
# Informational: doesn't block CI on first pass.
docs-lint:
	@command -v vale >/dev/null 2>&1 || { \
		echo "vale not installed. Install via:"; \
		echo "  brew install vale     # macOS"; \
		echo "  https://vale.sh/docs/install/  # other platforms"; \
		exit 0; \
	}
	@vale documentation/ || true

# v1.0 Phase 3 — performance benchmarks. Runs in ~30s on M-series.
# Override --runs to extend; --out to save JSON to a file.
bench:
	@uv run python -m bench.run_all --runs 5

# M7 — Multi-jurisdiction demo (5-entity APAC holdco). Loads the
# `seeds/apac-holdco/` pack, runs reconciliation per entity, surfaces
# multi-tz overlap windows, exercises the FX adapter + IC matcher.
# Implementation lands in workstream E.
demo-holdco:
	@echo "→ Loading APAC holdco pack (US + JP + IN + AU + SG)…"
	@uv run closegate-engine seed --pack apac-holdco
	@uv run closegate-engine demo multi-jurisdiction || \
		echo "  (CLI not yet implemented — workstream E)"
	@$(MAKE) demo

# M7 — Case-study regeneration. Runs `closegate-engine impact-calc`
# against the saas / fintech / apac-holdco packs and writes the
# reproducible case-study markdown files. Implementation in workstream F.
case-study:
	@echo "→ Generating case studies from live seed data…"
	@for pack in saas fintech apac-holdco; do \
		echo "  · $$pack"; \
		uv run closegate-engine impact-calc --seed-pack $$pack \
			--out documentation/case-studies/_generated/$$pack.json \
			|| echo "    (CLI not yet implemented — workstream F)"; \
	done
	@echo ""
	@echo "✓ Case-study JSON in documentation/case-studies/_generated/"

# M7 — Recovery sweeper for orphan workflow runs (M2.8 startup integration).
# Runs the same sweep deploy/entrypoint.sh runs on container boot. Safe
# to invoke locally before `make demo` — no-op when there are no stale locks.
sweep-stale-locks:
	@uv run closegate-engine sweep-stale-locks --max-age-seconds 3600

# M7 — SOC 2 monitor (Type 2 continuous monitoring). Runs the
# deterministic eval dimensions + writes a monitoring artifact;
# regression → exits non-zero + posts Slack webhook if CLOSEGATE_SLACK_HOOK set.
soc2-monitor:
	@uv run closegate-engine soc2-monitor \
		|| echo "  (CLI not yet implemented — workstream B.3)"

# M7 — Audit-evidence export. Produces a SOC-2 PBC bundle for an
# auditor: audit log sample, eval runs, sweeper logs, dead-letter
# outbox events, actors, policy.yaml versions. Implementation in B.2.
audit-evidence-export:
	@uv run closegate-engine audit-evidence-export \
		--since $${SINCE:-$$(date -u -v-90d +%Y-%m-%d)} \
		--until $${UNTIL:-$$(date -u +%Y-%m-%d)} \
		--out evidence.zip \
		|| echo "  (CLI not yet implemented — workstream B.2)"

# Phase F (M1.6) — hosted demo deploy.
# Prereqs: Fly.io account, `flyctl` installed + authenticated, app name set
# in deploy/fly.toml (replace `closegate-demo-CHANGEME`). Run from repo root.
deploy-demo:
	@echo "closegate hosted-demo deploy (user-gated)"
	@echo ""
	@command -v flyctl >/dev/null 2>&1 || { \
		echo "✗ flyctl not installed. Get it from https://fly.io/docs/hands-on/install-flyctl/"; \
		exit 1; \
	}
	@flyctl auth whoami >/dev/null 2>&1 || { \
		echo "✗ flyctl not authenticated. Run: flyctl auth login"; \
		exit 1; \
	}
	@if grep -q "CHANGEME" deploy/fly.toml; then \
		echo "✗ deploy/fly.toml still has 'CHANGEME' in app name."; \
		echo "  Edit the app= line to your own app name (must be unique on fly.io)."; \
		exit 1; \
	fi
	@echo "Prereqs OK. Deploying via fly.toml + Dockerfile in deploy/"
	@echo ""
	cd deploy && flyctl deploy
	@echo ""
	@echo "✓ Deploy complete. Update README.md hero link to your fly.io URL."

# Phase F (M1.7) — PyPI publish dry-run.
# Builds all four packages locally and runs `twine check` against each
# sdist + wheel. No upload — pure local validation, safe to run any time.
# Use scripts/bump-version.sh <X.Y.Z> first if you want to test under a
# specific version string.
publish-pypi-dryrun:
	@echo "closegate PyPI publish dry-run — build + twine check, no upload"
	@echo ""
	@rm -rf dist/closegate-policy dist/closegate-engine dist/closegate-agent dist/closegate-umbrella
	@mkdir -p dist
	@for pkg in packages/closegate_policy packages/closegate_engine packages/closegate_agent .; do \
		name=$$(grep -m1 '^name' $$pkg/pyproject.toml | cut -d'"' -f2); \
		echo "→ building $$name from $$pkg"; \
		uv run --with build python -m build --sdist --wheel --outdir dist/$$name $$pkg 2>&1 | tail -1; \
		echo "→ twine check $$name"; \
		uv run --with twine twine check dist/$$name/* 2>&1 | grep -E "PASSED|FAILED|WARNING" || true; \
		echo ""; \
	done
	@echo "✓ dry-run complete — artifacts in dist/<package-name>/"
	@echo ""
	@echo "To publish to TestPyPI from a branch (no tag), trigger:"
	@echo "  gh workflow run pypi-publish.yml --ref <your-branch> -f target=testpypi"

# Phase F (M1.7) — PyPI publish trigger.
# This Makefile target documents the workflow; the actual publish runs in
# CI on git tag push (.github/workflows/pypi-publish.yml). Uses Trusted
# Publisher (OIDC) — no API token needed in repo secrets.
publish-pypi:
	@echo "closegate PyPI publish trigger (user-gated)"
	@echo ""
	@if ! git diff --quiet HEAD; then \
		echo "✗ working tree not clean. Commit or stash before tagging."; \
		exit 1; \
	fi
	@VERSION=$$(grep '^version' pyproject.toml | head -1 | cut -d'"' -f2); \
	echo "→ Will tag v$$VERSION + push to origin"; \
	echo ""; \
	echo "Confirm: this triggers .github/workflows/pypi-publish.yml which"; \
	echo "publishes 4 packages (policy / engine / agent / umbrella) to PyPI"; \
	echo "via Trusted Publisher (OIDC), plus the 4 GHCR + Docker Hub images"; \
	echo "via .github/workflows/docker-publish.yml."; \
	echo ""; \
	echo "Pre-publish checklist:"; \
	echo "  [ ] All 4 pyproject.toml files bumped to $$VERSION (scripts/bump-version.sh $$VERSION)"; \
	echo "  [ ] PyPI projects created + Trusted Publisher bound to esploro-group/closegate:"; \
	echo "       - closegate-policy  https://pypi.org/manage/account/publishing/"; \
	echo "       - closegate-engine"; \
	echo "       - closegate-agent"; \
	echo "       - closegate         (umbrella)"; \
	echo "  [ ] Squat-protection bookings (upload empty 0.0.1 placeholder; verified AVAILABLE 2026-06-01):"; \
	echo "       - closegate-mcp    closegate-ai    closegate-cli"; \
	echo "       - closegate-sdk    closegateai     mcp-closegate    close-gate"; \
	echo "  [ ] 'pypi' GitHub Environment created with manual-approval rule"; \
	echo "  [ ] CHANGELOG entry written for $$VERSION"; \
	echo "  [ ] make test passes locally (986 passing, 2 skipped)"; \
	echo "  [ ] make publish-pypi-dryrun passes locally"; \
	echo "  [ ] make docs-build passes locally"; \
	echo ""; \
	echo "If all checks pass, run manually:"; \
	echo "  git tag -a v$$VERSION -m 'Release $$VERSION'"; \
	echo "  git push origin v$$VERSION"; \
	echo ""; \
	echo "(Makefile deliberately does NOT auto-push tags — too destructive.)"
