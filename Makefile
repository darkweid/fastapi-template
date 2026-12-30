# Docker settings
COMPOSE_BASE = infra/docker-compose.yml
COMPOSE_DEV = infra/docker-compose.override.yml
# On a deployed box .env names its resource profile, and every target built on
# DOCKER_COMPOSE carries that overlay, so `make run` there keeps the box's sizing
# the way infra/deploy/deploy.sh does. Locally RESOURCE_PROFILE is empty (or .env
# is missing) and the base file alone applies; the dev stack never takes one.
RESOURCE_PROFILE = $(shell python3 scripts/ops/check_env.py --get RESOURCE_PROFILE 2>/dev/null)
DOCKER_COMPOSE = docker compose --env-file .env -f $(COMPOSE_BASE)$(if $(RESOURCE_PROFILE), -f infra/resources/$(RESOURCE_PROFILE)/compose.yml)
DOCKER_COMPOSE_DEV = docker compose --env-file .env -f $(COMPOSE_BASE) -f $(COMPOSE_DEV)
DOCKER_COMPOSE_EXEC = $(DOCKER_COMPOSE) exec
# On Linux a mounted file keeps its owner, and the image's own user can neither read the
# 0600 .env nor write a migration. Root of a rootless daemon is the user who runs it.
DEV_USER = $(shell if [ "$$(uname)" != Linux ]; then echo appuser; \
	elif docker info --format '{{.SecurityOptions}}' 2>/dev/null | grep -q rootless; then echo 0:0; \
	else echo "$$(id -u):$$(id -g)"; fi)

# Throwaway PostgreSQL and Redis for the integration suite. Every invocation gets its own compose
# project name and ephemeral host ports so it can never touch the dev stack; all of them are
# built inside the test-integration recipe, which is why there is no shared variable here.
COMPOSE_TEST = infra/docker-compose.test.yml

# `make test n=8` (or `n=auto`) spreads a suite over that many pytest-xdist workers;
# without it the suite runs in one process.
PYTEST_WORKERS = $(if $(value n),-n $(call shell_quote,n))

# Container names
APP_CONTAINER = app

# Requirements management
REQ_DIR = infra/requirements
REQ_NAMES = ansible base dev prod security
REQ_DEV_TXT = $(REQ_DIR)/dev.txt
REQ_PROD_TXT = $(REQ_DIR)/prod.txt
REQ_COMPILE_IMAGE ?= python:3.14-slim-trixie
REQ_COMPILE_PLATFORM ?= linux/amd64
REQ_COMPILE_USER = $(shell id -u):$(shell id -g)
REQ_COMPILE_FLAGS ?=

# Server provisioning (infra/ansible). Ansible lives in its own virtualenv:
# `make req-sync-dev` would uninstall it from the dev one.
ANSIBLE_DIR = infra/ansible
ANSIBLE_VENV = $(ANSIBLE_DIR)/.venv
ANSIBLE_BIN = $(ANSIBLE_VENV)/bin
ANSIBLE_PLAYBOOK = ANSIBLE_CONFIG=$(ANSIBLE_DIR)/ansible.cfg $(ANSIBLE_BIN)/ansible-playbook -i $(ANSIBLE_DIR)/inventory/$(ENV)
BOOTSTRAP_USER ?= root

.DEFAULT_GOAL := help

##@ Setup

# Single-quotes a variable's raw text for the shell: `$(value)` keeps make
# from expanding a `$` in it, and each `'` becomes `'\''`.
shell_quote = '$(subst ','\'',$(value $(1)))'

.PHONY: init-project
init-project: ## Rename the template and write .env: make init-project NAME=myapp [TITLE="My API"] [SUBNET=10.20.30.0/24] [DRY_RUN=1]
# The host python3, not .venv: a fresh fork runs this before the virtualenv exists.
	@python3 scripts/ops/init_project.py --name $(call shell_quote,NAME) \
		$(if $(value TITLE),--title $(call shell_quote,TITLE)) \
		$(if $(value SUBNET),--subnet $(call shell_quote,SUBNET)) \
		$(if $(value DRY_RUN),--dry-run)

##@ Stack

.PHONY: build
build: ## Build the images
	$(DOCKER_COMPOSE) build

.PHONY: up
up: ## Start the containers
	$(DOCKER_COMPOSE) up -d

.PHONY: run
run: ## Build and start the prod-like stack
	$(DOCKER_COMPOSE) up --build -d

.PHONY: run-dev
run-dev: ## Build and start the dev stack with autoreload
	DEV_USER=$(DEV_USER) $(DOCKER_COMPOSE_DEV) up --build -d

.PHONY: down
down: ## Stop and remove the containers
	$(DOCKER_COMPOSE) --profile backup down

.PHONY: shell
shell: ## Open a bash shell inside the app container
	$(DOCKER_COMPOSE_EXEC) $(APP_CONTAINER) /bin/bash

##@ Deploy

.PHONY: deploy-prod
deploy-prod: ## Deploy on the server, building the image locally
	bash infra/deploy/deploy.sh

.PHONY: deploy-image
deploy-image: ## Deploy a registry image: make deploy-image APP_IMAGE=ghcr.io/owner/repo:sha-abc123
	@test -n "$(APP_IMAGE)" || { echo "APP_IMAGE is required"; exit 1; }
	BUILD=0 APP_IMAGE=$(APP_IMAGE) bash infra/deploy/deploy.sh

##@ Cleanup

.PHONY: clean
clean: ## Remove the stack together with its volumes, local images and orphans
	$(DOCKER_COMPOSE) --profile backup down -v --rmi local --remove-orphans

.PHONY: clean-resources
clean-resources: ## Remove unused Docker resources, keeping build cache and reusable images
	docker image prune -f
	docker container prune -f
	docker builder prune -f

.PHONY: clean-resources-hard
clean-resources-hard: ## Remove all unused images and build cache, forcing full rebuilds next time
	docker image prune -a -f
	docker container prune -f
	docker builder prune -a -f

##@ Database

.PHONY: migrate
migrate: ## Apply Alembic migrations
	$(DOCKER_COMPOSE_EXEC) $(APP_CONTAINER) alembic upgrade head

.PHONY: migration
migration: ## Create an Alembic revision: make migration m="add users table"
	@MSG="$(m)"; \
	if [ -z "$$MSG" ]; then printf 'Enter migration message: '; read -r MSG; fi; \
	if [ -z "$$MSG" ]; then echo "Migration message cannot be empty"; exit 1; fi; \
	$(DOCKER_COMPOSE_EXEC) $(APP_CONTAINER) alembic revision --autogenerate --message "$$MSG"

.PHONY: backup
backup: ## Dump the database to backups/<UTC timestamp>.dump
	@mkdir -p backups
	file=backups/$$(date -u +%Y%m%d-%H%M%S).dump; \
	$(DOCKER_COMPOSE_EXEC) -T postgres sh -c 'pg_dump -U $$POSTGRES_USER -Fc $$POSTGRES_DB' > $$file.part && mv $$file.part $$file \
	  || { rm -f $$file.part; exit 1; }

.PHONY: restore
restore: ## Restore the database from f=<backups/file.dump>
	@test -n "$(f)" || { echo "Usage: make restore f=backups/<file>.dump"; exit 1; }
	$(DOCKER_COMPOSE_EXEC) -T postgres sh -c 'pg_restore --clean --if-exists -U $$POSTGRES_USER -d $$POSTGRES_DB' < $(f)

.PHONY: backup-bucket
backup-bucket: ## Apply object lock and lifecycle to the backup bucket: make backup-bucket BUCKET=... REGION=...
	@test -n "$(BUCKET)" && test -n "$(REGION)" || { echo "Usage: make backup-bucket BUCKET=<bucket> REGION=<fsn1|nbg1|hel1>"; exit 1; }
	scripts/ops/backup_bucket.sh apply $(BUCKET) $(REGION)

# The backup targets start containers of their own: backup-info and backup-now
# run the sidecar's service definition, backup-restore the postgres service
# (`run --rm --no-deps` both), backup-verify a plain `docker run` on a throwaway
# volume. So they work whether or not BACKUP_ENABLED started the sidecar, and
# before the first deploy. Restore and verification: docs/readme/backups.md.
#
# The refusals are read while the Makefile is parsed, before any prerequisite
# builds or any container stops; even `make -n` refuses.
ifneq ($(filter backup-restore,$(MAKECMDGOALS)),)
ifneq ($(CONFIRM),1)
$(error backup-restore overwrites the live database; run again with CONFIRM=1)
endif
endif
ifneq ($(filter backup-now,$(MAKECMDGOALS)),)
ifeq ($(filter full diff,$(type)),)
$(error Usage: make backup-now type=full|diff)
endif
endif

# Every backup target runs the postgres image, which is built on the box and
# never pulled (`pull_policy: never` on the sidecar). Built with the box's
# resource profile, as deploy.sh builds it; a cache hit when it is current.
.PHONY: backup-image
backup-image: ## Build the postgres image the backup targets run, with this box's resource profile
	$(DOCKER_COMPOSE) build postgres

.PHONY: backup-info
backup-info: backup-image ## List the backups and the WAL range in the pgBackRest repository
	$(DOCKER_COMPOSE) --profile backup run --rm --no-deps backup pgbackrest --stanza=main info

# The heartbeat stays the scheduled jobs' signal: a manual run neither pings it
# nor, when it fails, pages anyone.
.PHONY: backup-now
backup-now: backup-image ## Take a pgBackRest backup now, reported to no heartbeat: make backup-now type=full|diff
	$(DOCKER_COMPOSE) --profile backup run --rm --no-deps -e BACKUP_HEARTBEAT_URL= -e BACKUP_RETRY_PAUSES= backup run-backup $(type)

.PHONY: backup-verify
backup-verify: backup-image ## Restore into a throwaway container and report: make backup-verify [target="2026-10-30 14:03:00+00"] [timeline=N] [backup=LABEL]
	scripts/ops/backup_verify.sh $(if $(value target),--target $(call shell_quote,target)) $(if $(value timeline),--timeline $(call shell_quote,timeline)) $(if $(value backup),--backup $(call shell_quote,backup))

# Works on a fresh box before its first deploy. Without target it restores to
# the end of the archived WAL. The steps and the reasons: backup_restore.sh.
.PHONY: backup-restore
backup-restore: backup-image ## Restore the live database from the repository: make backup-restore [target="2026-10-30 14:03:00+00"] [timeline=N] [backup=LABEL] CONFIRM=1
	CONFIRM=1 RESTORE_TARGET=$(call shell_quote,target) RESTORE_TIMELINE=$(call shell_quote,timeline) RESTORE_BACKUP=$(call shell_quote,backup) scripts/ops/backup_restore.sh $(DOCKER_COMPOSE)

.PHONY: psql
psql: ## Open psql inside the postgres container
	$(DOCKER_COMPOSE_EXEC) postgres sh -c 'psql -U $$POSTGRES_USER $$POSTGRES_DB'

.PHONY: redis-cli
redis-cli: ## Open redis-cli inside the redis container
	$(DOCKER_COMPOSE_EXEC) redis redis-cli

.PHONY: create-admin
create-admin: ## Bootstrap the first admin (env: ADMIN_EMAIL, ADMIN_PASSWORD)
# docker compose exec does not forward the caller's shell environment on its own; each
# -e without a value re-requests it from the host process running this recipe.
	$(DOCKER_COMPOSE_EXEC) -e ADMIN_EMAIL -e ADMIN_PASSWORD -e ADMIN_FIRST_NAME -e ADMIN_LAST_NAME -e ADMIN_USERNAME -e ADMIN_PHONE $(APP_CONTAINER) python -m scripts.app.create_admin

##@ Logs

.PHONY: logs
logs: ## Follow logs for every service, or one: make logs s=app
	$(DOCKER_COMPOSE) logs -f $(s)

##@ Quality

.PHONY: lint
lint: ## Run every pre-commit hook
	pre-commit run --all-files

.PHONY: test
test: ## Run the tests, excluding the integration suite (no Docker needed)
	TESTING=true pytest $(PYTEST_WORKERS)

.PHONY: test-cov
test-cov: ## Run the tests with a coverage report
	TESTING=true pytest $(PYTEST_WORKERS) --cov=src --cov-report=term-missing --cov-report=xml

.PHONY: test-integration
test-integration: ## Run the integration suite against a throwaway PostgreSQL and Redis
	@set -e; \
	COMPOSE="docker compose -p template-test-$$$$ --env-file .env.test -f $(COMPOSE_TEST)"; \
	export POSTGRES_PORT= REDIS_PORT=; \
	trap "$$COMPOSE down -v --remove-orphans >/dev/null 2>&1" EXIT INT TERM; \
	$$COMPOSE up -d --build --wait --wait-timeout 120; \
	PG_PORT="$$($$COMPOSE port postgres 5432 | sed 's/.*://')"; \
	REDIS_TEST_PORT="$$($$COMPOSE port redis 6379 | sed 's/.*://')"; \
	TESTING=true \
	POSTGRES_HOST=127.0.0.1 \
	POSTGRES_PORT="$$PG_PORT" \
	REDIS_HOST=127.0.0.1 \
	REDIS_PORT="$$REDIS_TEST_PORT" \
	REDIS_TEST_INSTANCE="127.0.0.1:$$REDIS_TEST_PORT" \
	pytest $(PYTEST_WORKERS) tests/integration tests/contract -m integration -v

.PHONY: test-backup
test-backup: ## Back up to a local MinIO and restore from it, end to end (needs Docker)
	bash scripts/ops/backup_smoke.sh

.PHONY: test-all
test-all: test test-integration ## Run the unit suite and then the integration suite

.PHONY: count-code-lines
count-code-lines: SHELL := /bin/bash
count-code-lines: ## Count lines in tracked Python files, per top-level directory
	@set -o pipefail; git ls-files -z -- '*.py' | python3 scripts/ops/count_code_lines.py

##@ Dependencies

.PHONY: req-compile
req-compile: ## Recompile the lockfiles inside a Linux container
	docker run --rm --platform=$(REQ_COMPILE_PLATFORM) \
		-e HOME=/tmp \
		-u $(REQ_COMPILE_USER) \
		-v $(CURDIR):/app \
		-w /app \
		$(REQ_COMPILE_IMAGE) \
		sh -lc 'set -e; python -m pip install --user --no-cache-dir --upgrade pip pip-tools && python scripts/ops/sort_requirements_in.py $(addprefix $(REQ_DIR)/,$(addsuffix .in,$(REQ_NAMES))) && cd $(REQ_DIR) && for name in $(REQ_NAMES); do python -m piptools compile $(REQ_COMPILE_FLAGS) "$${name}.in" -o "$${name}.txt"; done'

.PHONY: req-upgrade
req-upgrade: ## Recompile the lockfiles, bumping every pin to its newest allowed release
	$(MAKE) req-compile REQ_COMPILE_FLAGS=--upgrade

.PHONY: req-sync-dev
req-sync-dev: ## Install the dev lockfile into the active environment
	python -m piptools sync $(REQ_DEV_TXT)

.PHONY: req-sync-prod
req-sync-prod: ## Install the prod lockfile into the active environment
	python -m piptools sync $(REQ_PROD_TXT)

##@ Server

.PHONY: ansible-deps
ansible-deps: ## Create the Ansible virtualenv and install the pinned collections
	python3 -m venv $(ANSIBLE_VENV)
	$(ANSIBLE_BIN)/python -m pip install --quiet --upgrade pip
	$(ANSIBLE_BIN)/python -m pip install --quiet -r $(REQ_DIR)/ansible.txt
	@# Galaxy drops connections now and then; three tries before giving up.
	cd $(ANSIBLE_DIR) && for attempt in 1 2 3; do \
		.venv/bin/ansible-galaxy collection install -r requirements.yml && exit 0; sleep 10; \
	done; exit 1

.PHONY: ansible-lint
ansible-lint: ## Lint the playbooks and roles (profile: production)
	cd $(ANSIBLE_DIR) && PATH="$$PWD/.venv/bin:$$PATH" ansible-lint

.PHONY: server-bootstrap
server-bootstrap: ## Prepare a fresh server: make server-bootstrap ENV=production [BOOTSTRAP_USER=root] [BOOTSTRAP_PORT=22022] [ASK_PASS=1] [ASK_BECOME=1]
	@test -n "$(ENV)" || { echo "ENV is required: make server-bootstrap ENV=production"; exit 1; }
	@test -d $(ANSIBLE_DIR)/inventory/$(ENV) || { echo "No inventory at $(ANSIBLE_DIR)/inventory/$(ENV)"; exit 1; }
	$(ANSIBLE_PLAYBOOK) $(ANSIBLE_DIR)/playbooks/bootstrap.yml \
		-e bootstrap_user=$(BOOTSTRAP_USER) \
		$(if $(BOOTSTRAP_PORT),-e bootstrap_port=$(BOOTSTRAP_PORT)) \
		$(if $(ASK_PASS),--ask-pass) \
		$(if $(ASK_BECOME),--ask-become-pass)

.PHONY: server-provision
server-provision: ## Converge a server: make server-provision ENV=production [CURRENT_SSH_PORT=22022] [CHECK=1]
	@test -n "$(ENV)" || { echo "ENV is required: make server-provision ENV=production"; exit 1; }
	@test -d $(ANSIBLE_DIR)/inventory/$(ENV) || { echo "No inventory at $(ANSIBLE_DIR)/inventory/$(ENV)"; exit 1; }
	$(ANSIBLE_PLAYBOOK) $(ANSIBLE_DIR)/playbooks/site.yml \
		$(if $(CURRENT_SSH_PORT),-e bootstrap_port=$(CURRENT_SSH_PORT)) \
		$(if $(CHECK),--check --diff)

.PHONY: server-reboot
server-reboot: ## Reboot a server and wait for the stack: make server-reboot ENV=production
	@test -n "$(ENV)" || { echo "ENV is required: make server-reboot ENV=production"; exit 1; }
	@test -d $(ANSIBLE_DIR)/inventory/$(ENV) || { echo "No inventory at $(ANSIBLE_DIR)/inventory/$(ENV)"; exit 1; }
	$(ANSIBLE_PLAYBOOK) $(ANSIBLE_DIR)/playbooks/reboot.yml

##@ Help

.PHONY: help
help: ## Show this help
	@awk 'BEGIN {FS = ":.*##"} \
		/^##@/ {printf "\n\033[1m%s\033[0m\n", substr($$0, 5)} \
		/^[a-zA-Z0-9_-]+:.*##/ {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)
