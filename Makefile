.PHONY: setup test lint format demo-plan demo-chat verify e0 check-runs discover lists

setup:            ## install dependencies into .venv
	uv sync

test:             ## run the test suite
	uv run pytest

lint:             ## lint + format check
	uv run ruff check src tests
	uv run ruff format --check src tests

format:           ## auto-format
	uv run ruff format src tests
	uv run ruff check --fix src tests

demo-plan:        ## plan a trip on the SYNTHETIC demo world, with an independent optimality check
	uv run cartroute plan --list weekly-basics --date 2026-11-29 --verify
	uv run cartroute plan --list weekly-basics --date 2026-11-29 --only-chains costco,walmart
	uv run cartroute plan --list indian-pantry --date 2026-11-29 --verify
	uv run cartroute plan --list big-monthly-stockup --date 2026-11-29 --verify

demo-chat:        ## scripted offline chat: intent routing + SQLite-persisted thread
	uv run cartroute demo-chat

verify:           ## solver vs brute force and vs MILP on every demo list
	uv run cartroute verify --date 2026-11-29

e0:               ## baseline experiment. Demo (synthetic) → .cartroute/runs/. Real data: make e0 REAL=1
ifdef REAL
	uv run cartroute e0 --world data --private data/private --chains config/chains.yaml --out runs $(if $(DATE),--date $(DATE),)
else
	uv run cartroute e0 --date 2026-11-29 --out .cartroute/runs
endif

check-runs:       ## fail if any committed run in runs/ is not reportable (fake model or synthetic data)
	uv run cartroute check-runs

discover:         ## live OpenStreetMap store discovery (LAT, LON, RADIUS)
	uv run cartroute discover --lat $(LAT) --lon $(LON) --radius $(or $(RADIUS),5)
