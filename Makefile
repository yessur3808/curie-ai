SHELL := /bin/bash

.PHONY: install install-optional native-all native-check memory-kernel memory-kernel-check media-transport media-transport-check api-voice-runtime api-voice-runtime-check connector-gateway connector-gateway-check device-resolver device-resolver-check task-engine task-engine-check runtime-kernel runtime-kernel-check presence-check gateway-check rust-core-check run start test migrate migrate-down lint format check install-hooks shell verify help
.PHONY: db-start db-stop db-restart db-status setup-db
.PHONY: run-telegram run-discord run-whatsapp run-api run-all
.PHONY: check-ports test-imports clean sync-env sync-env-add sync-env-clean sync-env-backup restart-clean

# Installation targets
install:  ## Install all dependencies from requirements.txt
	pip install -r requirements.txt

install-optional:  ## Install optional dependencies (voice features, Discord, WhatsApp)
	pip install -r requirements-optional.txt

native-all:  ## Build and install all 7 workspace Rust extensions into .venv
	.venv/bin/pip install -r requirements-rust.txt
	for crate in memory_kernel media_transport api_voice_runtime connector_gateway device_resolver task_engine runtime_kernel; do \
		.venv/bin/maturin develop --release --locked --manifest-path native/$$crate/Cargo.toml || exit 1; \
	done

native-check:  ## Format, lint, and test the entire Rust workspace in one pass
	cargo fmt --manifest-path native/Cargo.toml --all -- --check
	cargo clippy --locked --manifest-path native/Cargo.toml --workspace --all-targets -- -D warnings
	cargo test --locked --manifest-path native/Cargo.toml --workspace

memory-kernel:  ## Build and install Curie's Rust memory ranker into .venv
	.venv/bin/pip install -r requirements-rust.txt
	.venv/bin/maturin develop --release --manifest-path native/memory_kernel/Cargo.toml

memory-kernel-check:  ## Check Rust formatting, lints, tests, and native parity
	cargo fmt --manifest-path native/memory_kernel/Cargo.toml -- --check
	cargo clippy --manifest-path native/memory_kernel/Cargo.toml --all-targets -- -D warnings
	cargo test --manifest-path native/memory_kernel/Cargo.toml
	CURIE_MEMORY_KERNEL=rust .venv/bin/pytest -q tests/test_memory_kernel_native.py tests/test_hierarchical_memory.py tests/test_phase67_response_memory.py

media-transport:  ## Build and install Curie's Rust audio/media transport
	.venv/bin/pip install -r requirements-rust.txt
	.venv/bin/maturin develop --release --manifest-path native/media_transport/Cargo.toml

media-transport-check:  ## Check Rust media formatting, lints, tests, and parity
	cargo fmt --manifest-path native/media_transport/Cargo.toml -- --check
	cargo clippy --locked --manifest-path native/media_transport/Cargo.toml --all-targets -- -D warnings
	cargo test --locked --manifest-path native/media_transport/Cargo.toml
	CURIE_MEDIA_TRANSPORT=rust .venv/bin/pytest -q tests/test_media_transport_native.py tests/test_media_ingestion.py tests/test_voice_delivery.py tests/test_trained_voice_runtime.py tests/test_trained_voice_stream.py

api-voice-runtime:  ## Build and install Curie's Rust API and live-voice runtime
	.venv/bin/pip install -r requirements-rust.txt
	.venv/bin/maturin develop --release --manifest-path native/api_voice_runtime/Cargo.toml

api-voice-runtime-check:  ## Check API admission, live sessions, recognition, and speech runtime
	cargo fmt --manifest-path native/api_voice_runtime/Cargo.toml -- --check
	cargo clippy --locked --manifest-path native/api_voice_runtime/Cargo.toml --all-targets -- -D warnings
	cargo test --locked --manifest-path native/api_voice_runtime/Cargo.toml
	CURIE_API_VOICE_RUNTIME=rust .venv/bin/pytest -q tests/test_api_voice_runtime_native.py tests/test_inference_service.py tests/test_trained_voice_runtime.py tests/test_trained_voice_stream.py

connector-gateway:  ## Build and install Curie's Rust connector delivery gateway
	.venv/bin/pip install -r requirements-rust.txt
	.venv/bin/maturin develop --release --manifest-path native/connector_gateway/Cargo.toml

connector-gateway-check:  ## Check Rust connector formatting, lints, tests, and integration
	cargo fmt --manifest-path native/connector_gateway/Cargo.toml -- --check
	cargo clippy --locked --manifest-path native/connector_gateway/Cargo.toml --all-targets -- -D warnings
	cargo test --locked --manifest-path native/connector_gateway/Cargo.toml
	CURIE_CONNECTOR_GATEWAY=rust .venv/bin/pytest -q tests/test_connector_gateway_native.py tests/test_connector_lifecycle.py

device-resolver:  ## Build and install Curie's Rust device/entity resolver
	.venv/bin/pip install -r requirements-rust.txt
	.venv/bin/maturin develop --release --manifest-path native/device_resolver/Cargo.toml

device-resolver-check:  ## Check Rust resolver formatting, lints, tests, and parity
	cargo fmt --manifest-path native/device_resolver/Cargo.toml -- --check
	cargo clippy --locked --manifest-path native/device_resolver/Cargo.toml --all-targets -- -D warnings
	cargo test --locked --manifest-path native/device_resolver/Cargo.toml
	CURIE_DEVICE_RESOLVER=rust .venv/bin/pytest -q tests/test_device_resolver_native.py tests/test_smart_home.py tests/test_phase345_reasoning.py

task-engine:  ## Build and install Curie's Rust durable task engine
	.venv/bin/pip install -r requirements-rust.txt
	.venv/bin/maturin develop --release --manifest-path native/task_engine/Cargo.toml

task-engine-check:  ## Check Rust task formatting, lints, tests, and recovery
	cargo fmt --manifest-path native/task_engine/Cargo.toml -- --check
	cargo clippy --locked --manifest-path native/task_engine/Cargo.toml --all-targets -- -D warnings
	cargo test --locked --manifest-path native/task_engine/Cargo.toml
	CURIE_TASK_ENGINE=rust .venv/bin/pytest -q tests/test_task_engine_native.py tests/test_task_runtime.py tests/test_planning_execution.py

runtime-kernel:  ## Build and install Curie's unified Rust runtime kernel
	.venv/bin/pip install -r requirements-rust.txt
	.venv/bin/maturin develop --release --manifest-path native/runtime_kernel/Cargo.toml

runtime-kernel-check:  ## Check Rust persistence, ingress, language, telemetry, and document runtime
	cargo fmt --manifest-path native/runtime_kernel/Cargo.toml -- --check
	cargo clippy --locked --manifest-path native/runtime_kernel/Cargo.toml --all-targets -- -D warnings
	cargo test --locked --manifest-path native/runtime_kernel/Cargo.toml
	CURIE_RUNTIME_KERNEL=rust CURIE_TASK_ENGINE=rust .venv/bin/pytest -q tests/test_runtime_kernel_native.py tests/test_task_engine_native.py tests/test_persistence_repositories.py tests/test_media_ingestion.py tests/test_observability.py
	CURIE_TASK_ENGINE=rust .venv/bin/python -m scripts.profile_runtime_kernel --mode rust --iterations 100

presence-check:  ## Format, lint, build, and test the zero-dependency Rust Presence binary and Web HUD
	cargo fmt --manifest-path presence/Cargo.toml -- --check
	cargo clippy --manifest-path presence/Cargo.toml --all-targets -- -D warnings
	cargo test --manifest-path presence/Cargo.toml
	cargo build --release --manifest-path presence/Cargo.toml
	node --test tests/frontend/presence_hud.test.mjs
	.venv/bin/pytest -q tests/test_presence_hud.py

gateway-check:  ## Format, lint, build, test, and benchmark the Rust curie-gateway binary
	cargo fmt --manifest-path gateway/Cargo.toml -- --check
	cargo clippy --manifest-path gateway/Cargo.toml --all-targets -- -D warnings
	cargo test --manifest-path gateway/Cargo.toml
	cargo build --release --manifest-path gateway/Cargo.toml
	.venv/bin/pytest -q tests/test_rust_gateway_parity.py
	.venv/bin/python -m scripts.benchmark_rust_gateway --requests 50

rust-core-check: presence-check gateway-check  ## Verify Rust Presence HUD, Web frontend, and Rust Gateway end-to-end

verify:  ## Verify setup and dependencies
	python scripts/verify_setup.py

# Database management
db-start:  ## Start PostgreSQL and MongoDB with Docker
	docker-compose up -d postgres mongo
	@echo "Waiting for databases to start..."
	@sleep 5
	@echo "Databases started!"

db-stop:  ## Stop database services
	docker-compose down

db-restart:  ## Restart database services
	docker-compose restart postgres mongo

db-status:  ## Check database service status
	docker-compose ps

setup-db:  ## Setup databases and run migrations (run after db-start)
	python scripts/apply_migrations.py
	python scripts/gen_master_id.py
	python scripts/insert_master.py
	@echo "Database setup complete!"

# Application runners
run:  ## Run main application (default connectors from .env)
	python main.py

start: run  ## Alias for 'run'

run-telegram:  ## Run with Telegram connector only
	python main.py --telegram

run-discord:  ## Run with Discord connector only
	python main.py --discord

run-whatsapp:  ## Run with WhatsApp connector only
	python main.py --whatsapp

run-api:  ## Run with API server only
	python main.py --api

run-all:  ## Run with all connectors enabled
	python main.py --all

# Development tools
test:  ## Run all tests
	pytest tests/

lint:  ## Lint code with flake8
	flake8 agent/ cli/ connectors/ contracts/ evaluation/ llm/ memory/ services/ utils/ scripts/ main.py tests/

format:  ## Format code with black
	black agent/ cli/ connectors/ contracts/ evaluation/ llm/ memory/ services/ utils/ scripts/ main.py tests/

check:  ## Run lint + format-check in one shot (non-destructive)
	flake8 agent/ cli/ connectors/ contracts/ evaluation/ llm/ memory/ services/ utils/ scripts/ main.py tests/ \
	    --exclude=__pycache__,migrations
	black --check agent/ cli/ connectors/ contracts/ evaluation/ llm/ memory/ services/ utils/ scripts/ main.py tests/

install-hooks:  ## Install git pre-commit and pre-push hooks via pre-commit
	pre-commit install
	pre-commit install --hook-type pre-push

check-ports:  ## Check if required ports are available
	python scripts/check_ports.py

test-imports:  ## Test that all imports work correctly
	python scripts/test_import.py

shell:  ## Open a Python shell with project imported
	python -i main.py

# Migration management
migrate:  ## Apply all SQL up migrations
	set -a && source .env && set +a && python scripts/apply_migrations.py

migrate-down:  ## Revert all migrations (dangerous!)
	set -a && source .env && set +a && python scripts/down_migrations.py

# Cleanup
clean:  ## Remove Python cache files and logs
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete
	find . -type f -name "*.pyo" -delete
	find . -type f -name "*.log" -delete
	@echo "Cache and log files cleaned!"

restart-clean:  ## Clean cache/logs, restart databases, and restart application
	@echo "Cleaning cache and logs..."
	@$(MAKE) clean
	@echo "Restarting databases..."
	@$(MAKE) db-restart
	@echo "Starting application..."
	@$(MAKE) run

# Environment management
sync-env:  ## Sync .env file with .env.example (check differences)
	python scripts/sync_env.py

sync-env-add:  ## Add missing variables from .env.example to .env
	python scripts/sync_env.py --sync

sync-env-clean:  ## Interactively remove obsolete variables from .env
	python scripts/sync_env.py --clean

sync-env-backup:  ## Sync .env with backup
	python scripts/sync_env.py --sync --backup

# Help
help:  ## Show available commands
	@echo "Available make targets:"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'
	@echo ""
	@echo "Common workflows:"
	@echo "  1. First-time setup:"
	@echo "     make install && make db-start && make setup-db"
	@echo ""
	@echo "  2. Start application:"
	@echo "     make run-telegram  (or run-discord, run-api, run-all)"
	@echo ""
	@echo "  3. Verify installation:"
	@echo "     make verify"
	@echo ""
	@echo "  4. Sync .env file:"
	@echo "     make sync-env          # Check differences"
	@echo "     make sync-env-add      # Add missing variables"
	@echo "     make sync-env-clean    # Remove obsolete variables"
	@echo ""
	@echo "  5. Clean restart:"
	@echo "     make restart-clean     # Clean, restart DB, and run"
	@echo ""
	@echo "  6. Code quality:"
	@echo "     make check             # Run flake8 + black --check (non-destructive)"
	@echo "     make lint              # Run flake8"
	@echo "     make format            # Auto-format with black"
	@echo "     make install-hooks     # Install git pre-commit and pre-push hooks"
	@echo ""
