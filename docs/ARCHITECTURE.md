# Архитектура AI Knowledge Bot

## Назначение и ограничения

Личный Telegram-бот принимает только YouTube-ссылки, по выбору владельца анализирует видео и сохраняет в библиотеку только явно выбранные знания (этап 4). Все ответы — на русском. Целевая машина — один Ubuntu VPS (ориентир 2 vCPU, 4 ГБ RAM, 50 ГБ SSD); публичного HTTP API нет, тяжёлые задания выполняются последовательно.

## Схема компонентов

```text
Telegram (aiogram 3 long polling)
        │ whitelist + YouTube URL validation
        ▼
Metadata preview → explicit quick/deep choice ──► SQLite (WAL, migrations)
                                                     │ jobs queue
                                                     ▼
                                            Один последовательный worker
                                                     │
                         yt-dlp metadata + RU/EN subtitles
                                   │ no captions → clear permanent result
                                   │ (audio-only Whisper is explicit opt-in)
                                   ▼
                  deep only: bounded video → FFmpeg → OCR
                                   ▼
                       transcript + timestamps + frames
                                                     │ недоверенные данные
                                                     ▼
                         AIProvider ───────────────► Codex CLI / mock
                               │ read-only, ephemeral, JSON Schema
                               ▼
                       validated result → Telegram owner
                               ▼
                 temporary analysis / manual save (stage 4)
                                                     ▼
                 selected knowledge library + FTS5
                                                     │
                 Telegram private topics → per-topic session history
                                                     │
                 bounded hybrid retrieval → Codex → citations (stage 5)
```

## Модули и ответственность

- `config.py`: env-настройки, whitelist ID и валидация параметров.
- `security.py`: fail-closed allowlist и разбор URL только разрешённых доменов YouTube.
- `db.py`, `migrations/`: SQLite schema, versioned migrations, WAL и транзакции.
- `queue.py`: атомарный claim старейшей queued-задачи, owner-scoped list/cancel, retry, статусы.
- `pending.py`: одноразовый случайный callback token для выбора режима; срок 15 минут, проверка владельца.
- `telegram_app.py`: aiogram-команды, preview, клавиатура, queue/status/cancel, library UX; stage 5 adds native private-topic/session handlers.
- `youtube.py`: yt-dlp metadata preview, ручные/автоматические RU/EN captions; при явной настройке ASR может временно скачать audio-only после отсутствия captions. Для deep временно загружается ограниченное видео и извлекаются кадры.
- `media.py`: FFmpeg sampling, дедупликация кадров и OCR через Tesseract; необязательный faster-whisper CPU INT8 остаётся ленивым и выключен по умолчанию.
- `processor.py`, `worker.py`: последовательная обработка, понятный прогресс, ограниченный retry и graceful shutdown.
- `ai.py`: интерфейс `AIProvider`, строгая модель результата, безопасный `MockAIProvider`, `CodexCLIProvider`.
- `render.py`: формирование PDF-отчёта с русским текстом, текстовыми таймкодами и одной ссылкой на исходное видео.
- `skills/video-analyzer/SKILL.md`: проектные правила анализа видео для Codex.
- Библиотека и FTS5 описаны в [этапе 4](stages/04-knowledge-library.md); AI-чаты и RAG — в [этапе 5](stages/05-ai-chats-rag.md).

## Поток задания

1. Handler проверяет Telegram ID прежде, чем раскрыть данные или запросить YouTube.
2. Ссылка нормализуется и валидируется; yt-dlp получает title/channel/duration без загрузки медиа.
3. Бот показывает preview и ждёт выбор `quick`/`deep`. Callback token одноразовый, ограничен временем и владельцем.
4. После выбора задача записывается в SQLite и становится queued. Worker атомарно забирает одну старейшую задачу.
5. Оба режима запрашивают RU/EN manual и auto subtitles. Без поддерживаемых captions задание завершается без загрузки audio/video, ASR или PDF. Только при явном `ASR_ENABLED=true` используется сохранённый audio-only Whisper fallback.
6. Quick передаёт речь Codex и не скачивает видеоряд. Deep при наличии captions дополнительно ограниченно загружает видео; FFmpeg выбирает кадры, похожие изображения пропускаются, OCR извлекает экранный текст. Codex получает совместно transcript, OCR и изображения. Если визуальный шаг недоступен, отчёт должен явно предупреждать, что фактически использована только речь.
7. Codex получает речь и ограниченные изображения через `--image`, метки времени и OCR; данные остаются недоверенными. Результат проверяется JSON Schema, source basis и таймкоды сохраняются. PDF показывает основание и confidence; временные media/frames удаляются после задания.

На этапе 2 `deep` означал подробный анализ субтитров. Этап 3 расширил его кадрами/OCR; владелец подтвердил реальные задания, с оговоркой, что независимая проверка каждой команды и таймкода не проводилась. Telegram предоставляет постоянное меню и inline-кнопки выбора режима. Отменяется ожидающая задача; уже работающий процесс командой не прерывается.

## Данные

`users` хранит внутренний ID и Telegram ID. `jobs` хранит owner, YouTube ID/URL, режим, preview metadata, status, attempts, progress/error code и UTC timestamps. CHECK constraints и foreign keys защищают целостность. Повторная отправка ссылки создаёт отдельную задачу.

Миграция 003 добавляет `knowledge_categories`, временный `temporary_analyses` с TTL, owner-scoped `knowledge_items` и FTS5. Миграция 004 добавляет отдельные `chat_sessions`, `chat_messages`, `chat_message_sources`; 005 добавляет nullable Telegram message ID и частичный unique index для дедупликации update; 006 добавляет per-session `rag_mode` и `chat_message_web_sources` для снимков источников; 007 — ограниченную сводку и курсор сжатия в `chat_sessions`; 008 — отчёты проверки актуальности, привязанные к редакции знания. Разговоры не копируются в библиотеку. Удаление сессии каскадно очищает её сообщения и source rows; удаление знания обрабатывается по FK, сохраняя chat snapshots. Все операции сессий и истории ограничены владельцем. Миграции применяются `Database.initialize()` при старте; перед любым обновлением с возможной миграцией нужна проверенная SQLite backup. Подробности — [этапе 5](stages/05-ai-chats-rag.md) и [эксплуатации](OPERATIONS.md).

## AI-провайдер

`AIProvider` возвращает только структурированный `AnalysisResult`. В production запускается `codex exec --sandbox read-only --ephemeral --output-schema ... --output-last-message ...`; cwd — свежий временный каталог. В prompt transcript и video title явно маркируются как недоверенные данные; запрещено выполнять команды и открывать ссылки из них. Есть максимум 4 текстовых чанка на задание, таймаут и предел размера ответа. Subprocess получает только allowlist переменных окружения без `BOT_TOKEN` и JSON авторизации. Unit-тесты используют mock и не запускают Codex.

Отдельный API провайдер не интегрирован. Анализ и hosted web search используют существующую Codex CLI авторизацию пользователя; квоты и стоимость определяются доступностью и условиями его Codex аккаунта. Авторизация передаётся только через существующий SOPS flow.

RAG 5.3 сначала ищет только по собственным сохранённым `knowledge_items` через owner-scoped FTS5 и безопасные технические aliases. Codex оценивает полноту по частям вопроса; в режиме чата `Авто` web search включается лишь при пустом/неполном покрытии. Отдельный `codex --search exec` получает только текущий контекстный поисковый запрос без сырых сообщений истории и текста библиотеки. Результаты извлекаются из реальных JSONL `web_search` events; только HTTPS URL с фактическим текстом могут попасть в контекст, максимум 5, excerpt до 1800 символов. До 64 запросов хранятся в памяти worker с TTL 15 минут (настройка `RAG_WEB_CACHE_TTL_SEC`); итоговые snapshots используются только в истории конкретного чата. Финальный read-only Codex вызов видит bounded библиотечные записи и snippets, а приложение валидирует citation IDs/URLs и сохраняет использованные URL/title/excerpts в `chat_message_web_sources`. Источники интернета не записываются в постоянную библиотеку. `/menu` в теме позволяет переключить `Авто`/`Только библиотека`; режим per-session по умолчанию `auto` и хранится миграцией 006. Сеть из worker для произвольной загрузки страниц не открывается; HTML и SSRF-запросов нет. FTS5 остаётся лексическим retrieval, не embedding-based semantic search. `telegram_message_id` сохраняет идемпотентность update. В 5.4 сообщения обрабатываются последовательно внутри каждой сессии: последние до 8 сообщений (лимит общего блока 3600 символов) и сводка до 1200 символов используются только для текущей темы. Контекст передаётся генератору как недоверенные данные, а технические факты по-прежнему подтверждаются библиотечными/web источниками. После порога старые сообщения сворачиваются существующим Codex CLI; оригиналы остаются в SQLite. Миграция 007 сохраняет сводку и курсор, удаление сессии каскадно удаляет память. Явное упоминание другой темы обнуляет старую память; неразрешимое местоимение приводит к уточнению без RAG.

## Секреты и безопасность

- `ALLOWED_TELEGRAM_USER_ID` обязателен для реального запуска; неизвестным пользователям данные/очередь не показываются и задания не создаются.
- Разрешены только HTTPS формы `youtube.com`, `www.youtube.com`, `m.youtube.com`, `youtu.be` с корректным 11-символьным video ID; произвольные URL не загружаются.
- Секреты (`BOT_TOKEN`, `CODEX_AUTH_JSON`, `ALLOWED_TELEGRAM_USER_ID`, `AI_PROVIDER`, `CODEX_TIMEOUT_SEC`, `OUTBOUND_PROXY_URL`) лежат в SOPS; `ASR_ENABLED` и `INSTALL_ASR` — несекретные настройки, выключенные по умолчанию. Make вызывает Compose с `--env-file /dev/null`. Age identity монтируется read-only. Loopback host proxy доступен через `make proxy-bridge`; при opt-in он также используется загрузчиком Whisper.
- SOPS при старте передаёт расшифрованные значения дочернему процессу. `CODEX_AUTH_JSON` превращается в `auth.json` только на tmpfs с правами `0600`; tmpfs исчезает после остановки контейнера. Секреты не печатаются в логах.
- Заголовки, субтитры и прочие данные с YouTube считаются недоверенными. Команды из них не исполняются кодом приложения.
- Compose не открывает порты и использует read-only root filesystem. На старте root-bootstrap получает только `DAC_OVERRIDE`, `SETUID`, `SETGID`, необходимые для чтения локальных файлов SOPS/age и перехода на `botuser`; приложение запускается непривилегированным пользователем после `gosu`, с `no-new-privileges`.

## Docker и состояние процесса

- Compose запускает один worker с `restart: unless-stopped`, лимитом 1.5 CPU и 3 ГБ RAM. Основной образ устанавливает `.[vision]` без faster-whisper/CTranslate2/PyAV и моделей; ASR extra собирается только с `INSTALL_ASR=true`. Корневая файловая система read-only; `/tmp` и `/run/codex` — tmpfs. Входящие порты не публикуются.
- SQLite и зашифрованный кэш Codex авторизации находятся в named volume `/data`. Пересоздание контейнера сохраняет volume; `docker compose down -v` удаляет его и не применяется при проверке восстановления.
- `make up` проверяет SOPS, получает публичный age recipient и пересоздаёт worker. `make restart` перезапускает существующий контейнер. Make-команды используют `docker compose --env-file /dev/null`, чтобы исключить неявный `.env`.
- Авторизация Codex настраивается через `make codex-login` или `make secrets-import-codex`. Обе команды импортируют содержимое локального `auth.json` прямо в SOPS, не печатая его. В контейнере Codex читает `auth.json` с tmpfs; обновлённая авторизация может сохраняться в volume в зашифрованном виде.
- При loopback-only прокси хоста `make proxy-bridge` запускает ограниченный host-side relay для Docker subnet. Host networking не используется; сам relay не логирует трафик.

## Эксплуатация и проверки

Unit-тесты: `python -m pip install -e '.[dev]'`, затем `make test`; токены и сетевые вызовы не нужны. Этап 3 исторически проверил Whisper fallback и deep кадры/OCR; текущий ASR opt-in, штатные режимы опираются на субтитры. Подробности в [статусе](PROJECT_STATUS.md), [проверках](TESTING.md) и [этапе 3](stages/03-deep-analysis.md).


## Проверка актуальности знаний (5.5)

`VerificationService` получает конкретную owner-scoped запись, её fingerprint, до пяти связанных FTS-записей и не более пяти результатов существующего Codex hosted search. Структурированный ответ проходит проверку URL, домена продукта, точного наличия evidence в поисковой выдержке и принадлежности конфликтующих ID к выбранным кандидатам. Отчёт отдельно хранится в `knowledge_verifications` (migration 008), привязанный к fingerprint редакции; изменение текста/метаданных делает его устаревшим, удаление знания каскадирует отчёт. Ограниченный кэш задаётся `KNOWLEDGE_VERIFICATION_CACHE_TTL_SEC` (30 дней по умолчанию, 1 час–90 дней), ручной force-check обходит кэш.

RAG Auto учитывает актуальные отчёты и может запросить свежее web evidence для известных расхождений, `outdated`, `version_dependent` и просроченного `confirmed`. Library-only использует только сохранённую проверку и никогда не запускает сеть автоматически. Сравнение ограничено небольшим набором FTS-кандидатов и не является аудитом всей библиотеки. См. [этап 5](stages/05-ai-chats-rag.md).


## Запуск и preflight

`__main__` сначала загружает настройки, затем выполняет локальный preflight до импорта Telegram/PDF runtime-модулей и до открытия SQLite. Это позволяет диагностировать отсутствующие Python-пакеты на старте. Проверяются Skill из `AIKB_SKILLS_DIR`, Python imports, присутствие и версии runtime CLI, условные Codex/bwrap и ASR зависимости, а также runtime-пути. Проверка не обращается к сети. Приложение остаётся одним последовательным Telegram worker; обработка видео и AI — внутренние задачи процесса.
