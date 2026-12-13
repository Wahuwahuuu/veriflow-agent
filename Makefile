.PHONY: help sync lint typecheck test check check-api serve worker smoke infra-up infra-down sandbox-build bench

UV ?= uv

help:
	@echo "VeriFlow Agent — Standard Engineering Commands"
	@echo "  make sync           Install/sync dependencies with uv (Python 3.12)"
	@echo "  make lint           Run ruff linter and format check"
	@echo "  make typecheck      Run mypy static type checker"
	@echo "  make test           Run pytest unit & integration tests"
	@echo "  make check          Run lint + typecheck + test"
	@echo "  make check-api      Verify migrated LLM / Embedding / Rerank APIs (no secrets printed)"
	@echo "  make smoke          Run offline or live mini end-to-end harness smoke run"
	@echo "  make serve          Start FastAPI API + /metrics + /ui Trace Viewer on :8000"
	@echo "  make worker         Start standalone async task worker"
	@echo "  make infra-up       Start PostgreSQL (pgvector) + Redis via docker compose"
	@echo "  make infra-down     Stop local docker compose infrastructure"
	@echo "  make sandbox-build  Build hardened Python 3.11 Docker sandbox image"
	@echo "  make bench          Run performance benchmarks (sandbox pool + slow SQL index)"

sync:
	$(UV) sync --python 3.12 --extra dev

lint:
	$(UV) run ruff check src tests scripts

typecheck:
	$(UV) run mypy src

test:
	$(UV) run pytest

check: lint typecheck test

check-api:
	bash scripts/with_env.sh $(UV) run python scripts/check_api.py

smoke:
	bash scripts/with_env.sh $(UV) run veriflow smoke --use-live-llm

serve:
	bash scripts/with_env.sh $(UV) run veriflow serve --host 127.0.0.1 --port 8000

worker:
	bash scripts/with_env.sh $(UV) run veriflow worker

infra-up:
	docker compose up -d postgres redis

infra-down:
	docker compose down

sandbox-build:
	docker build -f Dockerfile.sandbox -t veriflow-sandbox:py311 .

bench:
	bash scripts/with_env.sh $(UV) run python scripts/bench_perf.py --mode sqlite-sql
