.PHONY: test-rsi test-infra test-chaos bench-pg m3-verify
.PHONY: sync-eval build-manifest bench-docker test-docker
.PHONY: help sync lint typecheck test check check-api serve worker smoke infra-up infra-down sandbox-build bench

UV ?= uv
TRIALS ?= 20

help:
	@echo '  make test-rsi       Run synthetic RSI and live PostgreSQL retrieval tests'
	@echo '  make test-infra     Require live PostgreSQL + Redis and middleware contract tests'
	@echo '  make test-chaos     Run seven worker fault scenarios with real Docker and no model credentials'
	@echo '  make bench-pg       Benchmark a disposable 100k-row PostgreSQL schema'
	@echo '  make m3-verify      Start Compose services and run all middleware gates'
	@echo '  make sync-eval      Install locked development and evaluation dependencies'
	@echo '  make test-docker    Require the live Docker integration suite'
	@echo '  make build-manifest Verify reference solutions and build the public manifest'
	@echo '  make bench-docker   Measure cold, burst and ready latency (TRIALS=20)'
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

sync-eval:
	$(UV) sync --locked --python 3.12 --extra dev --extra eval

lint:
	$(UV) run ruff check src tests scripts
	$(UV) run ruff format --check src tests scripts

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
	docker compose up -d --wait postgres redis

infra-down:
	docker compose down

sandbox-build:
	docker build --build-arg PIP_INDEX_URL --build-arg SANDBOX_BASE -t veriflow-sandbox:py311 - < Dockerfile.sandbox

test-docker:
	VERIFLOW_REQUIRE_DOCKER=1 $(UV) run --no-sync pytest tests/test_sandbox_docker.py

build-manifest:
	HF_HUB_DISABLE_IMPLICIT_TOKEN=1 $(UV) run --no-sync python scripts/build_dataset_manifest.py

bench-docker:
	$(UV) run --no-sync python scripts/bench_perf.py --mode docker-pool --trials $(TRIALS)

bench:
	$(UV) run --no-sync python scripts/bench_perf.py --mode sqlite-sql

test-infra:
	VERIFLOW_REQUIRE_INFRA=1 $(UV) run --no-sync pytest -vvs --tb=short tests/test_postgres_store.py tests/test_redis_queue.py tests/test_worker.py tests/test_bench_perf.py

test-chaos:
	VERIFLOW_REQUIRE_INFRA=1 $(UV) run --no-sync pytest -vvs --tb=short tests/test_chaos_sigkill.py

bench-pg:
	$(UV) run --no-sync python scripts/bench_perf.py --mode pg-sql --rows 100000 --trials 100

m3-verify: infra-up
	VERIFLOW_REQUIRE_DOCKER=1 $(MAKE) check
	$(MAKE) test-infra
	$(MAKE) test-chaos
	$(MAKE) bench-pg

test-rsi:
	VERIFLOW_REQUIRE_INFRA=1 $(UV) run --no-sync pytest -vv --tb=short tests/test_rsi_*.py tests/test_postgres_retrieval.py tests/test_blind_ablation.py
