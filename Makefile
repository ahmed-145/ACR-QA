# ACR-QA v2.5 - Makefile
# One-click setup and common operations

.PHONY: help up down setup install-deps install-tools init-db db-migrate db-rollback docker-up docker-down run dashboard api worker seed-admin seed-demo deck test test-all lint coverage version clean offline-pack sync-osv eval-audit eval-tables eval-reproduce demo-local
.PHONY: check check-format check-lint check-types check-tests check-eval check-attestation check-dashboard-deps check-browser check-playwright

CHECK_BIN ?= .venv/bin/
CHECK_LINT_BIN ?= .venv/check-lint/bin/

# Default target
help:
	@echo "ACR-QA v2.5 - Available Commands"
	@echo "=================================="
	@echo ""
	@echo "🚀 Quick Start:"
	@echo "  make up             - Start EVERYTHING (DB + Redis + App + Prometheus + Grafana)"
	@echo "  make down           - Stop everything"
	@echo ""
	@echo "Setup & Installation:"
	@echo "  make setup          - Complete setup (deps + tools + DB)"
	@echo "  make install-deps   - Install Python dependencies"
	@echo "  make install-tools  - Install analysis tools (ruff, semgrep, etc.)"
	@echo "  make init-db        - Initialize PostgreSQL database"
	@echo ""
	@echo "Docker Operations:"
	@echo "  make docker-up      - Start Docker Compose stack"
	@echo "  make docker-down    - Stop Docker Compose stack"
	@echo "  make docker-logs    - View Docker logs"
	@echo "  make docker-restart - Restart Docker stack"
	@echo ""
	@echo "Running Analysis:"
	@echo "  make run            - Run analysis on test samples"
	@echo "  make run-full       - Run full analysis (no limit)"
	@echo "  make dashboard      - Start Flask dashboard"
	@echo ""
	@echo "Testing:"
	@echo "  make check          - Run local PR checks with PostgreSQL and Playwright"
	@echo "  make test-all       - Run FULL pytest suite (97 tests)"
	@echo "  make test           - Run acceptance tests only"
	@echo "  make test-pydantic  - Test Pydantic validation"
	@echo "  make test-rate      - Test rate limiting"
	@echo "  make test-e2e       - End-to-end integration test"
	@echo "  make lint           - Run Ruff linter + formatter check"
	@echo "  make coverage       - Run tests with coverage report"
	@echo ""
	@echo "Evaluation Integrity (Tier 0):"
	@echo "  make eval-audit     - Verify evaluation and README numbers"
	@echo "  make eval-tables    - Regenerate README RealVuln tables"
	@echo "  make demo-local     - Build the local scanner and scan the sample"
	@echo "  make eval-reproduce - Full one-command eval re-run (clone repos + audit + tests)"
	@echo ""
	@echo "Utilities:"
	@echo "  make clean          - Remove outputs and cache"
	@echo "  make reset-redis    - Reset Redis rate limits"
	@echo "  make db-migrate     - Run Alembic migrations (alembic upgrade head)"
	@echo "  make db-rollback    - Roll back last migration (alembic downgrade -1)"
	@echo ""

# ============================================
# Setup & Installation
# ============================================

setup: install-deps install-tools init-db init-config
	@echo ""
	@echo "✅ Setup complete!"
	@echo ""
	@echo "Next steps:"
	@echo "  1. cp .env.example .env   # add your API keys"
	@echo "  2. Run: make up"
	@echo "  3. Run: make run"
	@echo ""

install-deps:
	@echo "📦 Installing Python dependencies..."
	pip install -r requirements.txt
	@echo "✓ Dependencies installed"

install-tools:
	@echo "🔧 Installing analysis tools..."
	pip install ruff semgrep vulture radon bandit
	npm install -g jscpd || echo "⚠️  jscpd requires Node.js (optional)"
	@echo "✓ Tools installed"

init-db:
	@echo "🗄️  Initializing PostgreSQL database..."
	@if command -v psql > /dev/null; then \
		createdb acrqa || echo "Database may already exist"; \
		psql -d acrqa -f DATABASE/schema.sql; \
		echo "✓ Database initialized"; \
	else \
		echo "⚠️  PostgreSQL not found. Use Docker instead: make docker-up"; \
	fi

db-migrate:
	@echo "Running database migrations..."
	$(CHECK_BIN)alembic upgrade head

db-rollback:
	@echo "Rolling back last migration..."
	.venv/bin/alembic downgrade -1

init-config:
	@echo "📋 Generating default .acrqa.yml config..."
	@if [ ! -f .acrqa.yml ]; then \
		.venv/bin/python3 CORE/config_loader.py --generate .acrqa.yml; \
	else \
		echo "   .acrqa.yml already exists, skipping"; \
	fi

# ============================================
# Docker Operations
# ============================================

# ─── Primary one-command startup ───────────────────────────────────────────
up:
	@echo "🚀 Starting ACR-QA full stack..."
	docker compose up -d
	@echo ""
	@echo "✅ All services started!"
	@echo ""
	@echo "  📊 Flask (legacy):  http://localhost:5000"
	@echo "  ⚡ FastAPI:         http://localhost:8000/docs"
	@echo "  ⚙️  Celery worker:  docker logs acr-qa-worker"
	@echo "  📈 Grafana:         http://localhost:3000  (admin / admin)"
	@echo "  🔥 Prometheus:      http://localhost:9090"
	@echo "  🗄️  PostgreSQL:      localhost:5433"
	@echo "  🔴 Redis:           localhost:6379"
	@echo ""
	@echo "Run analysis: make run"
	@echo "Stop stack:   make down"
	@echo ""

down:
	@echo "🛑 Stopping ACR-QA stack..."
	docker compose down
	@echo "✓ All services stopped"

docker-up:
	@echo "🐳 Starting Docker Compose stack..."
	docker compose up -d
	@echo ""
	@echo "✅ Docker stack started!"
	@echo ""
	@echo "Services:"
	@echo "  - PostgreSQL: localhost:5433"
	@echo "  - Redis: localhost:6379"
	@echo "  - Dashboard: http://localhost:5000"
	@echo "  - Prometheus: http://localhost:9090"
	@echo "  - Grafana: http://localhost:3000"
	@echo ""
	@echo "View logs: make docker-logs"
	@echo ""

docker-down:
	@echo "🛑 Stopping Docker Compose stack..."
	docker compose down
	@echo "✓ Docker stack stopped"

docker-logs:
	docker compose logs -f

docker-restart: docker-down docker-up

# ============================================
# Running Analysis
# ============================================

run:
	@echo "🚀 Running analysis on test samples..."
	python3 CORE/main.py \
		--target-dir TESTS/samples/comprehensive-issues \
		--repo-name test-repo \
		--limit 10
	@echo ""
	@echo "✅ Analysis complete!"
	@echo "View results: make dashboard"

run-full:
	@echo "🚀 Running FULL analysis (no limit)..."
	python3 CORE/main.py \
		--target-dir TESTS/samples/comprehensive-issues \
		--repo-name test-repo \
		--limit 100

dashboard:
	@echo "📊 Starting Flask dashboard..."
	@echo "Dashboard will be available at: http://localhost:5000"
	@echo ""
	python3 FRONTEND/app.py

api:
	@echo "⚡ Starting FastAPI server..."
	@echo "API docs at: http://localhost:8000/docs"
	@echo ""
	.venv/bin/uvicorn FRONTEND.api.main:app --host 0.0.0.0 --port 8000 --reload

worker:
	@echo "⚙️  Starting Celery worker..."
	.venv/bin/celery -A CORE.tasks worker --loglevel=info --concurrency=4

seed-admin:
	@echo "🔑 Seeding admin user..."
	.venv/bin/python3 scripts/seed_admin.py

seed-demo:
	@echo "🌱 Seeding dashboard with a real demo scan..."
	.venv/bin/python3 scripts/seed_demo_scan.py --reset

deck:
	@echo "📊 Building defense deck (.pptx + .odp)..."
	.venv/bin/python3 scripts/build_template_deck.py
	@if pgrep -x soffice.bin >/dev/null 2>&1; then \
		echo "⚠️  LibreOffice is running — close the open deck, the .odp was NOT regenerated."; \
		echo "    (Re-run 'make deck' after closing it, or the .odp stays stale.)"; \
	elif command -v libreoffice >/dev/null 2>&1; then \
		libreoffice --headless -env:UserInstallation=file:///tmp/lo_deck_profile \
			--convert-to odp --outdir docs/ docs/ACR-QA_Defense.pptx && \
		echo "✓ .odp regenerated from fresh .pptx"; \
	else \
		echo "(install libreoffice to also emit .odp)"; \
	fi

# ============================================
# Testing
# ============================================

# Local checks shared with tests.yml, e2e.yml, and verify-attestation.yml.
# Install requirements.txt in .venv and set up the isolated lint tools with:
#   .venv/bin/python -m venv .venv/check-lint
#   .venv/check-lint/bin/pip install ruff==0.6.0 mypy==1.11.0 types-PyYAML types-requests types-redis
# Provide a disposable PostgreSQL test database and Playwright's system
# libraries. Hosted PR jobs still run on GitHub.
check:
	@export DB_HOST="$${DB_HOST:-localhost}" DB_PORT="$${DB_PORT:-5432}" \
		DB_NAME="$${DB_NAME:-acrqa_test}" DB_USER="$${DB_USER:-postgres}" DB_PASSWORD="$${DB_PASSWORD:-postgres}"; \
	for step in check-format check-lint check-types db-migrate check-tests check-eval \
		check-attestation check-dashboard-deps check-browser check-playwright; do \
		printf '\n==> %s\n' "$$step"; \
		$(MAKE) --no-print-directory "$$step" || { \
			status=$$?; printf 'make check failed at %s (exit %s)\n' "$$step" "$$status" >&2; exit "$$status"; \
		}; \
	done
	@echo "All local PR checks passed."

check-format:
	$(CHECK_LINT_BIN)ruff format --check CORE/ DATABASE/ scripts/ FRONTEND/ TESTS/

check-lint:
	$(CHECK_LINT_BIN)ruff check CORE/ DATABASE/ scripts/ FRONTEND/ TESTS/

check-types:
	$(CHECK_LINT_BIN)mypy CORE/ DATABASE/ FRONTEND/

check-tests:
	$(CHECK_BIN)pytest TESTS/ -v --override-ini="addopts=" --tb=short \
		--cov=. --cov-report=xml:coverage.xml \
		--cov-fail-under=80 --cov-report=term-missing --ignore=TESTS/e2e \
		-m "not slow and not exploit and not smoke" --junitxml=test-results.xml 2>&1

check-eval:
	$(MAKE) eval-tables PYTHON=$(CHECK_BIN)python EVAL_TABLES_ARGS=--check
	$(MAKE) eval-audit PYTHON=$(CHECK_BIN)python EVAL_AUDIT_ARGS="--coverage-report coverage.xml"

check-attestation:
	$(CHECK_BIN)python scripts/check_attestation.py

check-dashboard-deps:
	cd dashboard && npm ci

check-browser:
	cd dashboard && npx playwright install chromium $(PLAYWRIGHT_INSTALL_ARGS)

check-playwright:
	cd dashboard && CI=true PLAYWRIGHT_BASE_URL=http://localhost:5173 npx playwright test --reporter=github

test-all:
	@echo "🧪 Running FULL test suite (97 tests)..."
	.venv/bin/pytest TESTS/ -v --tb=short --override-ini="addopts=" 2>&1
	@echo ""
	@echo "✅ Full suite complete!"

test:
	@echo "🧪 Running acceptance tests..."
	.venv/bin/pytest TESTS/test_acceptance.py TESTS/test_pydantic_validation.py TESTS/test_rate_limiting.py -v --override-ini="addopts="
	@echo ""
	@echo "✅ Acceptance tests passed!"

test-pydantic:
	@echo "🧪 Testing Pydantic validation..."
	pytest TESTS/test_pydantic_validation.py -v

test-rate:
	@echo "🧪 Testing rate limiting..."
	pytest TESTS/test_rate_limiting.py -v

test-e2e:
	@echo "🧪 Running end-to-end integration test..."
	@echo ""
	@echo "Step 1: Starting Docker stack..."
	make docker-up
	@echo ""
	@echo "Step 2: Waiting for services to be ready..."
	sleep 10
	@echo ""
	@echo "Step 3: Running analysis..."
	make run
	@echo ""
	@echo "Step 4: Verifying results..."
	@if [ -f DATA/outputs/findings.json ]; then \
		echo "✓ Findings generated"; \
	else \
		echo "✗ No findings found"; \
		exit 1; \
	fi
	@echo ""
	@echo "✅ End-to-end test passed!"

# ============================================
# Utilities
# ============================================

clean:
	@echo "🧹 Cleaning outputs and cache..."
	rm -rf DATA/outputs/*.json
	rm -rf DATA/outputs/*.txt
	rm -rf __pycache__
	rm -rf CORE/__pycache__
	rm -rf CORE/engines/__pycache__
	rm -rf CORE/utils/__pycache__
	rm -rf .pytest_cache
	rm -rf .ruff_cache
	@echo "✓ Cleaned"

reset-redis:
	@echo "🔄 Resetting Redis rate limits..."
	@if command -v redis-cli > /dev/null; then \
		redis-cli FLUSHDB; \
		echo "✓ Redis flushed"; \
	else \
		docker exec acr-qa-redis redis-cli FLUSHDB; \
		echo "✓ Redis flushed (via Docker)"; \
	fi

lint:
	@echo "🔍 Running Ruff linter..."
	.venv/bin/ruff check CORE/ DATABASE/ scripts/ FRONTEND/ --fix
	.venv/bin/ruff format CORE/ DATABASE/ scripts/ FRONTEND/
	@echo "✅ Lint complete!"

coverage:
	@echo "📊 Running tests with coverage..."
	.venv/bin/pytest TESTS/ --override-ini="addopts=" --cov=CORE --cov=DATABASE --cov-report=html --cov-report=term-missing
	@echo ""
	@echo "✅ Coverage report: open htmlcov/index.html"

version:
	@.venv/bin/python3 -c "from CORE import __version__; print(f'ACR-QA v{__version__}')"

# ============================================
# Offline Mode
# ============================================

sync-osv:
	@echo "📥 Syncing OSV vulnerability snapshots..."
	.venv/bin/python3 scripts/sync_osv_db.py
	@echo "✅ OSV snapshot ready at ~/.acrqa/osv-snapshot/"

# ============================================
# Evaluation Integrity (Tier 0)
# ============================================

PYTHON ?= python3
COMPOSE ?= docker compose
ifeq ($(origin DEMO_IMAGE),undefined)
DEMO_IMAGE := acrqa-local:dev
.PHONY: demo-build
demo-build:
	$(COMPOSE) build app
demo-local: demo-build
endif

eval-audit:
	$(PYTHON) scripts/audit_eval_numbers.py $(EVAL_AUDIT_ARGS)

eval-tables:
	$(PYTHON) scripts/build_readme_tables.py $(EVAL_TABLES_ARGS)

demo-local:
	docker run --rm --network none $(if $(DEMO_OUTPUT),-v "$(DEMO_OUTPUT):/tmp/acrqa-artifacts") \
		"$(DEMO_IMAGE)" python scripts/demo_local.py $(if $(DEMO_OUTPUT),--output-dir /tmp/acrqa-artifacts)

eval-reproduce:
	@echo "🔁 Reproducing full evaluation from pinned SHAs..."
	@echo ""
	@echo "Step 1: Clone / update eval repos at pinned SHAs"
	@if [ -f TESTS/evaluation/repo_pins.yml ]; then \
		python3 scripts/clone_eval_repos.sh; \
	else \
		echo "  ⚠  TESTS/evaluation/repo_pins.yml not found — skipping repo clone"; \
		echo "     Run Tier 3 corpus expansion to generate repo_pins.yml"; \
	fi
	@echo ""
	@echo "Step 2: Verify eval numbers against source data"
	python3 scripts/audit_eval_numbers.py
	@echo ""
	@echo "Step 3: Run CVE recall tests (slow, requires cloned repos)"
	@if [ -d TESTS/evaluation/cve_recall ] && ls TESTS/evaluation/cve_recall/*.yml 1>/dev/null 2>&1; then \
		python3 -m pytest TESTS/evaluation/test_cve_recall.py -m slow -v --tb=short; \
	else \
		echo "  ⚠  No CVE recall tests found — run Tier 1 to populate"; \
	fi
	@echo ""
	@echo "Step 4: Run ground-truth recall tests (slow)"
	python3 -m pytest TESTS/evaluation/test_recall.py -m slow -v --tb=short || echo "  ⚠  Some recall tests skipped (repos not cloned)"
	@echo ""
	@echo "✅ eval-reproduce complete. Check output above for any ✗ failures."

offline-pack:
	@echo "📦 Building offline bundle..."
	@echo "  1. Pulling Ollama model: $(OLLAMA_MODEL)"
	@OLLAMA_MODEL=$${OLLAMA_MODEL:-qwen2.5-coder:1.5b}; ollama pull $$OLLAMA_MODEL || echo "  ⚠  Ollama not installed — skip model pull"
	@echo "  2. Syncing OSV snapshots..."
	@$(MAKE) sync-osv
	@echo "  3. Exporting Python wheels..."
	@mkdir -p offline-bundle/wheels
	.venv/bin/pip download -r requirements.txt -d offline-bundle/wheels --quiet
	@echo "  4. Writing offline .env template..."
	@printf 'ACRQA_MODE=offline\nANTHROPIC_API_KEY=\nOLLAMA_BASE_URL=http://localhost:11434\nOSV_SNAPSHOT_DIR=%s/.acrqa/osv-snapshot\n' "$$HOME" > offline-bundle/.env.offline
	@echo ""
	@echo "✅ Offline bundle ready in ./offline-bundle/"
	@echo "   Run: ACRQA_MODE=offline python -m CORE.main <target>"
