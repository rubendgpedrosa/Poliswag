# Makefile for Poliswag Project

# Read environment from .env file
ENV_FILE := .env
ENV := $(shell grep -s '^ENV=' $(ENV_FILE) | cut -d '=' -f2 | tr -d '"' | tr -d "'" | tr -d ' ')
CONTAINER_NAME := poliswag
ifeq ($(ENV),PRODUCTION)
    DOCKER_COMPOSE_FILE := docker-compose.prod.yaml
else
    ENV := dev
    DOCKER_COMPOSE_FILE := docker-compose.yaml
endif

# Database credentials (read from .env so migrate works in any environment)
DB_USER := $(shell grep -s '^DB_USER=' $(ENV_FILE) | cut -d '=' -f2 | tr -d '"' | tr -d "'" | tr -d ' ')
DB_PASSWORD := $(shell grep -s '^DB_PASSWORD=' $(ENV_FILE) | cut -d '=' -f2 | tr -d '"' | tr -d "'" | tr -d ' ')
DB_NAME := $(shell grep -s '^DB_POLISWAG=' $(ENV_FILE) | cut -d '=' -f2 | tr -d '"' | tr -d "'" | tr -d ' ')

# Directory for mock data
MOCK_DATA_DIR := mock_data

.PHONY: all help up down logs run stop test test-local test-sql mock-data watch check migrate deploy reload install-hooks lint format format-check dead-code

all: help

help: ## Display available commands
	@echo "Poliswag Project Commands:"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-15s\033[0m %s\n", $$1, $$2}'
	@echo "\nEnvironment: $(ENV) (from .env file)"

up: ## Start the full application
	@echo "Starting Poliswag in $(ENV) environment..."
	docker compose -f $(DOCKER_COMPOSE_FILE) up -d --build
	@echo "Creating log files..."
	docker compose -f $(DOCKER_COMPOSE_FILE) exec poliswag /bin/bash -c "mkdir -p /app/logs && touch /app/logs/actions.log && touch /app/logs/error.log"
ifneq ($(ENV),PRODUCTION)
	@sleep 5
	$(MAKE) migrate
	docker compose -f $(DOCKER_COMPOSE_FILE) logs -f --tail=20
endif
	@echo "Poliswag started successfully in $(ENV) environment."

down: ## Stop and clean up all containers
	@echo "Stopping and cleaning up Poliswag in $(ENV) environment..."
	docker compose -f $(DOCKER_COMPOSE_FILE) down --volumes --remove-orphans
	@echo "Cleanup complete."

stop: ## Stop all containers without removing them
	@echo "Stopping Poliswag containers in $(ENV) environment..."
	docker compose -f $(DOCKER_COMPOSE_FILE) stop
	@echo "Poliswag containers stopped."

logs: ## View application logs
	docker compose -f $(DOCKER_COMPOSE_FILE) logs -f --tail=50

run: ## Start the app only (without rebuilding)
	@echo "Starting the app only..."
	docker compose -f $(DOCKER_COMPOSE_FILE) up -d poliswag
	@echo "App started."

test: ## Run the tests with pytest inside the poliswag container
	@echo "Running tests in $(CONTAINER_NAME) container..."
	docker compose -f $(DOCKER_COMPOSE_FILE) exec $(CONTAINER_NAME) pytest
	@echo "Tests finished."

format: ## Auto-format Python code with black inside the container
	@echo "Running black inside $(CONTAINER_NAME) container..."
	docker compose -f $(DOCKER_COMPOSE_FILE) exec $(CONTAINER_NAME) black .
	@echo "Formatting finished."

format-check: ## Check Python formatting with black inside the container (CI-equivalent)
	@echo "Checking formatting with black inside $(CONTAINER_NAME) container..."
	docker compose -f $(DOCKER_COMPOSE_FILE) exec $(CONTAINER_NAME) black --check .

dead-code: ## Check for dead code with vulture inside the container (CI-equivalent)
	@echo "Running vulture inside $(CONTAINER_NAME) container..."
	docker compose -f $(DOCKER_COMPOSE_FILE) exec $(CONTAINER_NAME) vulture . --min-confidence 70

deploy: ## Ship this checkout: rebuild the image, restart the bot, wait for its scheduler
	@echo "Deploying Poliswag in $(ENV) environment..."
	docker compose -f $(DOCKER_COMPOSE_FILE) up -d --build --force-recreate --no-deps poliswag
	@scripts/deploy_check.sh $(CONTAINER_NAME)

# A plain `docker compose restart` runs the new code on the old image: the
# code is bind-mounted, the dependencies are not (2026-11-10: a new package in
# requirements.txt, eleven crashes in eighty seconds).
reload: deploy ## Same as deploy

install-hooks: ## Install pre-commit hooks
	python3 -m pip install pre-commit --break-system-packages
	pre-commit install

lint: ## Run pre-commit hooks on all files
	pre-commit run --all-files

test-local: ## Run pytest locally (no Docker required)
	@echo "Running tests locally..."
	pytest
	@echo "Tests finished."

test-sql: ## Run all three SQL suites against disposable local MariaDB containers
	./scripts/test_disposable_sql.sh

mock-data: ## Refresh mock_data/ JSON timestamps (run after long gaps)
	@echo "Refreshing mock data timestamps..."
	python3 mock_data/refresh.py
	@echo "Done. Commit the updated JSON files."

watch: ## Start dev stack with file-watching auto-restart
	@echo "Starting Poliswag in watch mode..."
	docker compose -f $(DOCKER_COMPOSE_FILE) up --build --watch

check: ## Run format, lint and tests (SQL suites require make test-sql)
	@echo "==> Format check"
	docker compose -f $(DOCKER_COMPOSE_FILE) exec $(CONTAINER_NAME) black --check .
	@echo "==> Lint"
	pre-commit run --all-files
	@echo "==> Tests"
	docker compose -f $(DOCKER_COMPOSE_FILE) exec $(CONTAINER_NAME) pytest
	@echo "All checks passed."

# In the environment, not on the command line, where every process can see it.
migrate: export MYSQL_PWD := $(DB_PASSWORD)
migrate: ## Apply all SQL migrations in migrations/ to the database
	@echo "Applying migrations..."
	@for f in migrations/*.sql; do \
	  echo "  applying $$f..."; \
	  docker exec -i -e MYSQL_PWD db \
	    mysql -u$(DB_USER) $(DB_NAME) < $$f; \
	done
	@echo "Migrations applied."
