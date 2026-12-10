.PHONY: help setup test lint format app monitor stack-env stack-up stack-down stack-logs stack-check stack-local mcp-pin demo-plan demo-chat demo-shop eval-cards security sweep verify e0 check-runs discover lists retrieval-ablation review-labels record-market price-sources price-quality golden e1 e2 e3 e0-snapshot verify-snapshot import-receipts scheduler

setup:            ## install dependencies into .venv (with the store-browser price agent: Playwright, your Chrome)
	uv sync --extra browser

test:             ## run the test suite
	uv run pytest

lint:             ## lint + format check
	uv run ruff check src tests
	uv run ruff format --check src tests

format:           ## auto-format
	uv run ruff format src tests
	uv run ruff check --fix src tests

app:              ## web app at http://localhost:8501
	uv run cartroute app

lists:            ## the demo world's shopping lists
	uv run cartroute lists

demo-plan:        ## plan a trip on the SYNTHETIC demo world, with an independent optimality check
	uv run cartroute plan --list weekly-basics --date 2026-11-29 --verify
	uv run cartroute plan --list weekly-basics --date 2026-11-29 --only-chains costco,walmart
	uv run cartroute plan --list indian-pantry --date 2026-11-29 --verify
	uv run cartroute plan --list big-monthly-stockup --date 2026-11-29 --verify

demo-chat:        ## scripted offline chat: intent routing + SQLite-persisted thread
	uv run cartroute demo-chat

eval-cards:       ## LIVE: card-research agent vs gold in-store rates → runs/ (needs OPENAI_API_KEY)
	uv run cartroute eval-cards

security:         ## LIVE: prompt-injection suite (synthetic attack cases, real models) → runs/synthetic/
	uv run cartroute security $(if $(ENV),--env-file $(ENV),) $(if $(LABEL),--label "$(LABEL)",)

sweep:            ## λ (stop penalty) / μ (mile cost) sweep with the exact solver → runs/synthetic/
	uv run cartroute sweep

retrieval-ablation: ## LIVE: receipt line → canonical item, 7 retrieval arms → runs/ (OFFLINE=1: exact + bm25 only)
	uv run cartroute retrieval-ablation $(if $(OFFLINE),--offline --out .cartroute/runs,)

review-labels:    ## export AI-drafted receipt-line labels to labels_review.csv; IMPORT=1 REVIEWER=<name> to apply
ifdef IMPORT
	uv run cartroute review-labels import labels_review.csv --reviewer "$(REVIEWER)"
else
	uv run cartroute review-labels export labels_review.csv
endif

demo-shop:        ## scripted chat planner: log items, plan, confirm (interrupt), edit and re-plan
	uv run cartroute demo-shop --date 2026-11-29

verify:           ## solver vs brute force and vs MILP on every demo list
	uv run cartroute verify --date 2026-11-29

e0:               ## baseline experiment. Demo (synthetic) → .cartroute/runs/. Real data: make e0 REAL=1
ifdef REAL
	uv run cartroute e0 --world data --private data/private --out runs $(if $(DATE),--date $(DATE),)
else
	uv run cartroute e0 --date 2026-11-29 --out .cartroute/runs
endif

e0-snapshot:      ## E0 baselines vs exact solver on the newest REAL-price snapshot (synthetic lists) → runs/synthetic/
	uv run cartroute e0 --snapshot $(or $(SNAPSHOT),latest)

verify-snapshot:  ## solver vs brute force + MILP on the newest REAL-price snapshot, every list × max_stops → runs/synthetic/
	uv run cartroute verify-snapshot --snapshot $(or $(SNAPSHOT),latest)

check-runs:       ## fail if any committed run in runs/ is not reportable (fake model or synthetic data)
	uv run cartroute check-runs

# ---- deploy mode (ADR-027): edge → app → LLM gateway / MCP gateway → MCP tool server -------------------
stack-env:        ## write deploy/env/*.env from .env with fresh internal keys (ROTATE=1 to regenerate)
	uv run python deploy/make_env.py $(if $(ROTATE),--rotate,)

stack-up:         ## build and start the container stack (needs Docker) → http://localhost
	docker compose -f deploy/compose.yaml up -d --build

stack-down:       ## stop the container stack (volumes kept)
	docker compose -f deploy/compose.yaml down

stack-logs:       ## follow the container logs
	docker compose -f deploy/compose.yaml logs -f --tail 100

stack-check:      ## in the running stack: both gateways reachable, every pinned tool exposed
	docker compose -f deploy/compose.yaml exec app cartroute platform-check

stack-local:      ## deploy mode WITHOUT Docker: same five services as local processes → http://localhost:8502
	uv run python deploy/local_stack.py

mcp-pin:          ## re-pin MCP tool definitions after reviewing a tool change (CI fails until pins match)
	uv run cartroute mcp-pin

monitor:          ## metrics, online evals and alarms from run records (HOURS=24); exit 1 when an alarm fires
	uv run cartroute monitor --hours $(or $(HOURS),24)

discover:         ## live OpenStreetMap store discovery (LAT, LON, RADIUS)
	uv run cartroute discover --lat $(LAT) --lon $(LON) --radius $(or $(RADIUS),5)

import-receipts:  ## load data/receipts/extracted into USER's purchase history (LLM maps lines to items)
	uv run cartroute import-receipts --user $(USER_NAME)

scheduler:        ## refresh planned trips and stale card rates once (LIVE)
	uv run cartroute scheduler --once

e3:               ## LIVE: E3 full history vs compaction + memory → runs/synthetic/
	uv run cartroute e3

record-market:    ## LIVE: record a real-price market snapshot (Bellevue, 5 mi, 10 brands) for E1/E2
	uv run cartroute record-market $(if $(ENV),--env-file "$(ENV)",)

price-sources:    ## LIVE: one production scan (empty cache): each store's price sources and store ties → runs/synthetic/
	uv run cartroute price-sources $(if $(ENV),--env-file "$(ENV)",)

price-quality:    ## error coding, stability and store accuracy over the price-sources runs (offline) → runs/synthetic/
	uv run cartroute price-quality

golden:           ## LIVE: golden request set (message → intent, items, trip) × 3 repeats → runs/synthetic/
	uv run cartroute golden $(if $(ENV),--env-file "$(ENV)",)

e1:               ## LIVE: E1 LLM-only vs exact solver on the newest snapshot → runs/synthetic/
	uv run cartroute e1 $(if $(ENV),--env-file "$(ENV)",)

e2:               ## LIVE: E2 multi-agent vs single agent (+20% fault injection) → runs/synthetic/
	uv run cartroute e2 $(if $(ENV),--env-file "$(ENV)",)

help:             ## list make targets
	@grep -E '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/:[^#]*## /\t/' | expand -t 20
