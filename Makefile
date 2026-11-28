.DEFAULT_GOAL := help

AGE_KEY_FILE ?= $(HOME)/.config/sops/age/keys.txt
SECRETS_FILE ?= $(CURDIR)/secrets.enc.yaml
COMPOSE_PROJECT_NAME ?= $(notdir $(CURDIR))
SOPS_EDITOR ?= nano --ignorerc
COMPOSE ?= docker compose --env-file /dev/null
export COMPOSE_PROJECT_NAME
export SOPS_AGE_KEY_HOST_PATH := $(AGE_KEY_FILE)
export SOPS_SECRETS_HOST_PATH := $(SECRETS_FILE)

.PHONY: help setup secrets-init secrets-edit secrets-check secrets-import-codex codex-login proxy-bridge build up stop down restart status logs resources smoke-codex test lint compose-check skills-check backup check

help: ## Показать команды
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  make %-16s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

setup: secrets-init ## Создать age identity и зашифрованный шаблон, если их ещё нет

secrets-init:
	@set -eu; \
	key="$(AGE_KEY_FILE)"; secrets="$(SECRETS_FILE)"; \
	mkdir -p "$$(dirname "$$key")"; \
	if [ -e "$$secrets" ] && [ ! -s "$$key" ]; then echo "SOPS-файл есть, но age identity отсутствует; восстановите прежний ключ." >&2; exit 2; fi; \
	if [ ! -s "$$key" ]; then umask 077; age-keygen -o "$$key"; fi; \
	chmod 600 "$$key"; \
	if [ -e "$$secrets" ]; then echo "SOPS-файл уже существует; оставлен без изменений."; exit 0; fi; \
	recipient="$$(age-keygen -y "$$key")"; \
	tmp="$$(mktemp)"; trap 'rm -f "$$tmp"' EXIT HUP INT TERM; \
	printf '%s\n' 'BOT_TOKEN: ""' 'CODEX_AUTH_JSON: ""' 'ALLOWED_TELEGRAM_USER_ID: ""' 'AI_PROVIDER: mock' 'CODEX_TIMEOUT_SEC: "240"' 'OUTBOUND_PROXY_URL: ""' | SOPS_AGE_RECIPIENTS="$$recipient" sops --encrypt --input-type yaml --output-type yaml /dev/stdin > "$$tmp"; \
	chmod 600 "$$tmp"; mv "$$tmp" "$$secrets"; \
	echo "Создан зашифрованный шаблон: $(SECRETS_FILE)"

secrets-edit: ## Локально отредактировать конфигурацию; SOPS зашифрует её после сохранения
	@test -r "$(AGE_KEY_FILE)" || { echo "Не найден age identity: $(AGE_KEY_FILE)" >&2; exit 2; }
	@test -f "$(SECRETS_FILE)" || { echo "Не найден $(SECRETS_FILE); выполните make setup." >&2; exit 2; }
	@TMPDIR=/dev/shm EDITOR="$(SOPS_EDITOR)" SOPS_EDITOR="$(SOPS_EDITOR)" SOPS_AGE_KEY_FILE="$(AGE_KEY_FILE)" sops "$(SECRETS_FILE)"

secrets-check: ## Проверить доступность age identity и расшифровку, не выводя значения
	@test -r "$(AGE_KEY_FILE)" || { echo "Не найден age identity: $(AGE_KEY_FILE)" >&2; exit 2; }
	@test -r "$(SECRETS_FILE)" || { echo "Не найден $(SECRETS_FILE); выполните make setup." >&2; exit 2; }
	@missing=0; \
	for key in BOT_TOKEN CODEX_AUTH_JSON ALLOWED_TELEGRAM_USER_ID AI_PROVIDER CODEX_TIMEOUT_SEC OUTBOUND_PROXY_URL; do \
	  if ! grep -q "^$$key:" "$(SECRETS_FILE)"; then echo "В SOPS отсутствует обязательное поле $$key." >&2; missing=1; fi; \
	done; \
	if [ "$$missing" -ne 0 ]; then echo "Добавьте поля через make secrets-edit." >&2; exit 2; fi
	@SOPS_AGE_KEY_FILE="$(AGE_KEY_FILE)" sops --decrypt "$(SECRETS_FILE)" >/dev/null
	@echo "SOPS-файл расшифровывается; значения не выводились."

secrets-import-codex: ## Импортировать локальную Codex CLI авторизацию сразу в SOPS
	@test -s "$(HOME)/.codex/auth.json" || { echo "Не найден локальный Codex auth.json." >&2; exit 2; }
	@test -r "$(AGE_KEY_FILE)" || { echo "Не найден age identity: $(AGE_KEY_FILE)" >&2; exit 2; }
	@test -r "$(SECRETS_FILE)" || { echo "Не найден $(SECRETS_FILE); выполните make setup." >&2; exit 2; }
	@python3 scripts/import_codex_auth.py --auth-file "$(HOME)/.codex/auth.json" --secrets-file "$(SECRETS_FILE)" --age-key-file "$(AGE_KEY_FILE)"

codex-login: secrets-check ## Войти в Codex отдельно для бота и сохранить сессию в SOPS
	@set -eu; \
	login_dir="$$(mktemp -d /dev/shm/tg-bot-codex-XXXXXXXX)"; \
	trap 'rm -rf -- "$$login_dir"' EXIT; \
	trap 'exit 1' HUP INT TERM; \
	env CODEX_HOME="$$login_dir" codex -c cli_auth_credentials_store=file login; \
	python3 scripts/import_codex_auth.py --auth-file "$$login_dir/auth.json" --secrets-file "$(SECRETS_FILE)" --age-key-file "$(AGE_KEY_FILE)"

build: ## Собрать Docker-образ
	@$(COMPOSE) build

proxy-bridge: ## Дать Docker-сети безопасный доступ к loopback HTTP-прокси хоста
	@$(COMPOSE) up --no-start --build worker
	@python3 scripts/proxy_bridge.py

up: secrets-check ## Собрать и запустить worker в фоне
	@set -eu; \
	recipient="$$(age-keygen -y "$(AGE_KEY_FILE)")"; \
	CODEX_AUTH_AGE_RECIPIENT="$$recipient" $(COMPOSE) up --build -d --force-recreate worker

stop: ## Остановить контейнеры, сохранив SQLite volume
	@$(COMPOSE) stop

down: ## Остановить и удалить контейнеры/сеть, сохранив SQLite volume
	@$(COMPOSE) down

restart: ## Перезапустить worker
	@$(COMPOSE) restart worker

status: ## Показать состояние контейнеров
	@$(COMPOSE) ps -a

logs: ## Смотреть последние логи worker в реальном времени
	@$(COMPOSE) logs -f --tail=100 worker

resources: ## Показать CPU/RAM контейнера worker
	@set -eu; \
	if ! container_id="$$($(COMPOSE) ps -q worker)"; then echo "Не удалось получить состояние Docker." >&2; exit 2; fi; \
	if [ -z "$$container_id" ]; then echo "Контейнер worker не запущен."; \
	else docker stats --no-stream "$$container_id"; fi

# SMOKE_CODEX_SOURCE=1 runs the current adapter source as a one-off check in the existing worker.
smoke-codex: ## Проверить реальный Codex внутри worker (SMOKE_CODEX_SOURCE=1 без сборки)
	@$(COMPOSE) exec -T --user 10001:10001 \
		-e HOME=/home/botuser \
		-e OUTBOUND_PROXY_URL=http://host.docker.internal:10809 \
		worker python -c 'import asyncio, sys, tempfile; from ai_knowledge_bot import ai; \
	exec(compile(sys.stdin.read(), ai.__file__, "exec"), vars(ai)) if sys.argv[1] == "source" else None; \
	work = tempfile.TemporaryDirectory(prefix="codex-smoke-", dir="/data/tmp"); \
	result = asyncio.run(ai.CodexCLIProvider(work.name, 120).analyze("[00:01] Тест: сначала определить задачу, затем проверить решение.", "Проверка Codex", "quick")); \
	assert result.summary.strip(); work.cleanup(); print("Codex smoke: OK")' \
		$(if $(filter 1,$(SMOKE_CODEX_SOURCE)),source < src/ai_knowledge_bot/ai.py,installed < /dev/null)

test: ## Запустить unit-тесты без Telegram/Codex секретов
	@python3 -m pytest -q

lint: ## Проверить Python-код Ruff
	@ruff check src tests scripts/sqlite_ops.py

compose-check: ## Проверить compose.yaml без запуска контейнеров
	@$(COMPOSE) config --quiet

skills-check: ## Проверить локальные Skills и зависимости без сети
	@PYTHONPATH=src python3 -m ai_knowledge_bot.preflight

backup: ## Создать зашифрованную SQLite-копию (BACKUP_DIR=... BACKUP_AGE_IDENTITY=...)
	@set -eu; \
	test -n "$(BACKUP_DIR)" || { echo "Укажите BACKUP_DIR=/путь/вне/проекта." >&2; exit 2; }; \
	test -n "$(BACKUP_AGE_IDENTITY)" || { echo "Укажите отдельный BACKUP_AGE_IDENTITY; приватный ключ не передавайте в аргументах." >&2; exit 2; }; \
	test -r "$(BACKUP_AGE_IDENTITY)" || { echo "Backup age identity недоступна для чтения." >&2; exit 2; }; \
	recipient="$$(age-keygen -y "$(BACKUP_AGE_IDENTITY)")"; \
	BACKUP_AGE_RECIPIENT="$$recipient" BACKUP_RETENTION="$${BACKUP_RETENTION:-7}" scripts/backup_worker_sqlite.sh "$(BACKUP_DIR)"

check: secrets-check compose-check lint test ## Проверить секреты, Compose, Ruff и тесты
