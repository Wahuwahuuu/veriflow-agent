.PHONY: test-rsi test-infra test-chaos bench-pg m3-verify
.PHONY: sync-eval build-manifest bench-docker test-docker
.PHONY: help sync lint typecheck test check check-api serve worker smoke infra-up infra-down sandbox-build bench

UV ?= uv
TRIALS ?= 20

help:
	@echo 'VeriFlow Agent — Engineering commands'
	@echo ''
	@echo 'Setup and checks'
	@echo '  make sync            Install Python 3.12 development dependencies with uv'
	@echo '  make sync-eval       Install locked development and dataset dependencies'
	@echo '  make check           Run lint, formatting checks, mypy and pytest'
	@echo '  make lint            Run Ruff checks and verify formatting'
	@echo '  make typecheck       Run mypy on src'
	@echo '  make test            Run pytest with available integrations'
	@echo ''
	@echo 'Infrastructure and verification'
	@echo '  make infra-up        Start PostgreSQL with pgvector and Redis on loopback'
	@echo '  make infra-down      Stop the Compose services'
	@echo '  make sandbox-build   Build the single-use Python 3.11 sandbox image'
	@echo '  make test-docker     Require the live Docker integration suite'
	@echo '  make test-infra      Check PostgreSQL and Redis contracts'
	@echo '  make test-chaos      Run seven worker recovery scenarios with a local model fixture'
	@echo '  make test-rsi        Run synthetic memory tests and PostgreSQL retrieval checks'
	@echo '  make m3-verify       Start services and run checks, recovery tests and the SQL benchmark'
	@echo ''
	@echo 'Data and benchmarks'
	@echo '  make build-manifest  Verify references in Docker and write the metadata manifest'
	@echo '  make bench-docker    Time cold, steady and burst requests (TRIALS=20 per group)'
	@echo '  make bench-pg        Measure a composite index on 100,000 isolated PostgreSQL rows'
	@echo '  make bench           Run the SQLite query benchmark'
	@echo ''
	@echo 'Service and provider commands'
	@echo '  make serve           Serve FastAPI, /ui and /metrics on 127.0.0.1:8000'
	@echo '  make worker          Run a standalone worker with a configured model provider'
	@echo '  make check-api       Probe live model, embedding and rerank providers (may incur charges)'
	@echo '  make smoke           Run the live model smoke test (may incur charges)'
	@echo ''
	@echo 'Offline example with built-in tasks'
	@echo '  uv run --no-sync veriflow smoke --offline'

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
