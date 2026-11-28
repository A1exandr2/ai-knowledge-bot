# Skills и зависимости

## Локальный Skill

| Компонент | Назначение | Где используется | Обязательность и проверка | Восстановление |
|---|---|---|---|---|
| `skills/video-analyzer/SKILL.md` | Инструкции анализа видео, включаемые в prompt | Runtime приложения; это файл проекта, не установленная программа | Обязателен; preflight проверяет путь, YAML-подобный frontmatter, имя, описание и тело | Восстановить файл из проверенного исходного кода и пересобрать образ |

Docker образ помещает Skill в `/app/skills`, а `AIKB_SKILLS_DIR` указывает это расположение. Анализ загружает тот же файл через общий resolver, что и preflight.

## Runtime-компоненты

| Компонент | Назначение | Обязательность | Установка / проверка / восстановление |
|---|---|---|---|
| Python 3.12, aiogram, aiohttp-socks, ReportLab, yt-dlp | Telegram worker, сеть через proxy, PDF и загрузка метаданных/медиа | Обязательны | Python 3.12 задаёт базовый образ; пакеты описаны в `pyproject.toml`; import checks при старте; восстановить пересборкой образа |
| Pillow, pytesseract | Изображения и OCR-интеграция | Обязательны для текущего образа с `.[vision]` | pip extra `[vision]`; preflight import checks; пересобрать образ |
| Codex CLI 0.172.0 и Node 24 | AI-обработка и hosted web search при `AI_PROVIDER=codex` | Codex нужен в Codex-режиме; Node поставляется в образе | Codex закреплён в Dockerfile для amd64/arm64; preflight проверяет CLI версию. Auth отдельно подаётся через SOPS |
| FFmpeg, Tesseract (rus/eng) | Кадры и OCR | Обязательны в текущем runtime образе | apt пакеты в Dockerfile; preflight проверяет бинарники/версии; восстановление — rebuild |
| SOPS 3.13.3, age tooling, gosu, bubblewrap | Расшифрование при запуске, смена пользователя, sandbox Codex | SOPS/gosu обязательны; bubblewrap при Codex режиме; age-keygen нужен на хосте для управления ключами | SOPS закреплён в Dockerfile; age устанавливается на хосте; версии/наличие проверяются без сетевых вызовов |
| `faster-whisper`, CTranslate2, PyAV | Локальный ASR fallback | Опциональны, выключены по умолчанию; обязательны только при включённом ASR | Устанавливаются build arg `INSTALL_ASR=true`; preflight сверяет настройку и imports |

## Инструменты разработки

`pytest` и Ruff устанавливаются через `.[dev]`. Shell используется обслуживающими скриптами. Docker Compose V2 нужен для локального/production запуска. Terraform, Ansible, GitHub Actions, MCP/Exa и другие внешние инструменты не являются runtime-зависимостями приложения и сейчас не поставляются проектом.

## Startup preflight

Перед импортом Telegram, PDF и остальных тяжёлых модулей worker проверяет конфигурацию, Skill, обязательные Python imports, безопасные `--version` для системных CLI и доступность runtime-путей. Codex и bubblewrap обязательны только для Codex provider; ASR-пакеты — только если ASR включён. Проверка не делает сетевых запросов, платных AI-вызовов или установок.

`make skills-check` выполняет локальную проверку. Критическое отсутствие приводит к явной ошибке запуска; автоматическое скачивание/установка запрещены. Пересоберите образ после изменения зависимостей. Полный перечень версий установки — `Dockerfile`, `pyproject.toml`, `scripts/container-entrypoint.sh`.
