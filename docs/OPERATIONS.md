# Эксплуатация

## Требования

Ubuntu, Docker Engine + Compose, `make`, `sops`, `age`, Codex CLI на хосте для login, исходящий доступ Telegram/YouTube/Codex и при необходимости локальный proxy bridge.

## Первый запуск

1. `make setup` создаёт age identity с ограниченными правами и зашифрованный шаблон, если их ещё нет.
2. `make secrets-edit` задаёт BOT_TOKEN, Telegram owner ID, AI_PROVIDER и параметры Codex внутри SOPS редактора. Не передавайте значения в командной строке.
3. `make codex-login` авторизует отдельную Codex-сессию и импортирует её в SOPS.
4. Если VPN даёт доступ через локальный HTTP proxy на хосте, сначала запустить VPN/его proxy, затем в отдельном терминале выполнить `make proxy-bridge` и оставить этот процесс работающим. После перезагрузки компьютера bridge нужно запускать снова; уже работающий worker можно перезапустить командой `make restart` после появления строки `HTTP proxy bridge listening ...`.
5. `make up`, затем `make status` и `make logs`.

Не вставляйте токены в shell history и не присылайте их в чат. Команды/цели Makefile проверять через `make help`.

## Проверки и повседневные операции

- `make test` — unit-тесты без секретов.
- `make smoke-codex` — реальный Codex smoke внутри worker; требует авторизации и сети.
- `make status`, `make logs`, `make resources` — состояние, последние логи, ресурсы.
- `make restart` сохраняет volume; `make stop`/`make down` не удаляют volume.
- Не использовать `docker compose down -v`, если требуется сохранить SQLite и зашифрованную авторизацию.

## Настройки обработки медиа и необязательный ASR

Обычный запуск использует RU/EN manual/auto субтитры. Быстрый режим загружает только текст, глубокий добавляет ограниченное видео, FFmpeg-кадры, OCR и изображения Codex. Whisper по умолчанию отключён, аудио не загружается. Если доступных субтитров нет, бот сообщает об этом и завершает задание без PDF и без кадрового разбора без речи.

Для opt-in Whisper: `ASR_ENABLED=true INSTALL_ASR=true make up`. Это устанавливает отдельный pip extra `asr` (faster-whisper, CTranslate2 и PyAV) при сборке и включает fallback при отсутствии RU/EN субтитров. Включение одного `ASR_ENABLED=true` без установленного extra приводит к ясной ошибке конфигурации. Вернуться к облегчённой сборке: `unset ASR_ENABLED INSTALL_ASR; make up`. Модель при первом ASR-задании загружается в `/data/models`, не включается в image; `WHISPER_MODEL=base` (`tiny`, `base`, `small`) относится только к ASR. `OUTBOUND_PROXY_URL` остаётся в SOPS и используется при загрузке модели.

Лимиты остаются конфигурируемыми: `MAX_VIDEO_DURATION_SEC=3600`, `MAX_VIDEO_SIZE_MB=350`, `MAX_VIDEO_FRAMES=12`, `FRAME_INTERVAL_SEC=30`, `MAX_CODEX_IMAGES=6`, `FRAME_EXTRACTION_TIMEOUT_SEC=180`, `OCR_TIMEOUT_SEC=30`, `MIN_FREE_DISK_MB=1024`. Основной image ставит Python extra `vision` (Pillow + pytesseract); `asr` необязателен; прежний `media` оставлен aggregate для совместимости. FFmpeg и Tesseract остаются системными зависимостями для deep visual analysis.

Текущий yt-dlp требует EJS scripts и JavaScript runtime для полной поддержки YouTube. В приложении включён Node, а зависимость ставится с extra `default`; после изменения Dockerfile/зависимостей нужно пересобрать worker через `make up`.

Для deep visual smoke после `make up` смотрите `make logs`: диагностические строки `visual_video_download`, `visual_frames`, `codex_input`, `codex_complete` и `job_finished` содержат только агрегаты без видео-URL, речи/OCR и секретов. Они позволяют сверить время и число файлов/кадров. Во время задания снимайте нагрузку во втором терминале через `docker stats --no-stream tg-bot-worker-1`; это даёт лишь моментальный CPU/RAM снимок, поэтому для peak CPU/RAM опрашивайте `docker stats` с интервалом, а `/data/tmp` измеряйте до и после задания. После завершения проверьте, что `aikb-*` каталоги исчезли из `/data/tmp`.

## Хранение и резервное копирование

Постоянные данные Compose — named volume `bot-data` (`/data`): SQLite и зашифрованный Codex auth cache; при opt-in ASR модель может храниться в `/data/models`, Hugging Face cache — в `/data/cache`. Этап 4 сохраняет туда SQLite-каталог знаний. Рабочие медиа и кадры хранятся в `/data/tmp` только на время задания; временные текстовые находки хранятся в SQLite до 48 часов. Age private key хранится на хосте отдельно. SOPS-файл остаётся локальным по умолчанию.

Перед переносом/обновлением остановить worker штатно, сделать согласованную резервную копию volume и SOPS-файла в защищённое место отдельно от кода, проверить чтение копии. Перед началом миграции этапа 4 владелец предоставил/проверил pre-migration копии: `защищённая локальная копия (путь не публикуется)` (SHA-256 `хранится локально, не публикуется`) и `bot-stage4-pre-migration.sqlite3` (SQLite integrity `ok`, SHA-256 `хранится локально, не публикуется`). Они фиксируют исходное состояние до текущих изменений и не являются архивом нового кода. Секреты и runtime-данные исключены из архива исходников.

Для долговременной копии исходников на хосте использовать отдельный каталог с закрытыми правами и исключить локальные credentials, SOPS-файл, базы, медиа, модели и окружения. До появления подтверждённой копии не реорганизовывать и не удалять исходники. Архив проверять через `gzip -t`, распаковку в новый временный каталог и SHA-256.

Миграция 003 проверена на временных SQLite базах с существующей историей jobs; production `/data` этим агентом не мигрировался. Текущий исходный архив подготовлен в `/tmp/ai-knowledge-bot-stage4-current.tar.gz` с правами 600; gzip/extraction/exclusion checks прошли. До `make up` скопируйте его в постоянный защищённый каталог и сверяйте checksum из итогового сообщения: так pre-migration архив сохранит исходное состояние, а новый — текущие изменения. Библиотека этапа 4 живёт в том же `bot-data` volume и должна быть включена в будущие volume backup/restore.

Проверка этапа 4 2026-11-24: host test suite — 117 passed, Ruff и compileall clean, Compose config clean. Docker build из изолированной среды не прошёл, потому что Buildx не может писать в read-only `локального Buildx state`. Владелец должен выполнить `make up`/Docker QA в своём терминале и провести живые Telegram/Codex/restart smoke-проверки до приёмки.

### Резервная копия перед миграцией этапа 5

Prerequisite выполнен владельцем до изменения кода/схемы. SQLite backup: `защищённая локальная SQLite-копия`, `PRAGMA integrity_check=ok`, контрольная сумма сохранена локально и не публикуется. Резервная копия исходников: `защищённая локальная копия исходников`, контрольная сумма сохранена локально и не публикуется; владелец подтвердил её проверку. Агент не имеет доступа к Docker socket, поэтому backup verification основана на фактическом выводе владельца. Копии — постоянные точки отката; stage4-копии не заменяют их.

При будущей миграции сначала сохранить эти файлы, не перезаписывать их и убедиться, что `make up` выполняется только после проверки миграции на scratch-копии. Не использовать `docker compose down -v`. Рабочая копия исходного архива находится в локальный каталог резервных копий, исключённый из Git и Docker context и исключена из Git и Docker context.

## AI-чаты и миграция этапа 5.2

Владелец подтвердил включённый Threaded Mode через BotFather Mini App. По §6.2.6 Telegram Bot Developer Terms он даёт 15% удержание с последующих покупок Stars внутри бота; текущий код не реализует такие платежи. Для deployment проверьте `docker compose --env-file /dev/null config --quiet`, затем выполните `make up`. Эта команда пересобирает и пересоздаёт только worker; volume `bot-data` сохраняется, миграция запускается приложением при старте. Не используйте `docker compose down -v`.

При старте `Database.initialize()` автоматически применяет миграцию 004: создаёт `chat_sessions`, `chat_messages`, `chat_message_sources` и индексы, записывает migration version 4. Существующие таблицы и данные не удаляются. Владелец уже применил миграцию: реальные сообщения, переименование, удаление темы и сохранность данных после `make restart` подтвердили её работу. Повторно вручную запускать SQL миграцию не нужно.

### Обновление hybrid RAG 5.3

Миграция 005 уже была применена владельцем. Новый код содержит `006_hybrid_rag.sql`: добавляет per-session `rag_mode` (по умолчанию `auto`) и таблицу `chat_message_web_sources` для snapshot фактически использованных веб-источников. Она не изменяет библиотеку, FTS5 или историю чатов и не очищает данные. `Database.initialize()` применяет миграцию автоматически при старте; SQL вручную не запускать.

Перед первым обновлением worker с migration 006 требуется новая актуальная backup базы. Старые копии до migration 005 не включают последние чаты. Команды ниже не выводят содержимое SQLite и сохраняют закрытую копию вне Docker volume:

```bash
cd ~/Desktop/tg-bot
mkdir -p "$HOME/Backups/ai-knowledge-bot"
chmod 700 "$HOME/Backups/ai-knowledge-bot"
docker compose --env-file /dev/null stop worker
docker compose --env-file /dev/null run --rm --no-deps --user 10001:10001 --entrypoint python worker -c '
import sqlite3,sys
src=sqlite3.connect("file:/data/bot.sqlite3?mode=ro",uri=True)
dst=sqlite3.connect(":memory:")
src.backup(dst)
assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
sys.stdout.buffer.write(dst.serialize())
dst.close(); src.close()
' > "$HOME/Backups/ai-knowledge-bot/bot-stage5-current-pre-006.sqlite3.tmp"
python3 -c 'import sqlite3,sys; db=sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True); print(db.execute("PRAGMA integrity_check").fetchone()[0]); print("foreign keys:",db.execute("PRAGMA foreign_key_check").fetchall()); db.close()' \
  "$HOME/Backups/ai-knowledge-bot/bot-stage5-current-pre-006.sqlite3.tmp"
chmod 600 "$HOME/Backups/ai-knowledge-bot/bot-stage5-current-pre-006.sqlite3.tmp"
mv "$HOME/Backups/ai-knowledge-bot/bot-stage5-current-pre-006.sqlite3.tmp" \
  "$HOME/Backups/ai-knowledge-bot/bot-stage5-current-pre-006.sqlite3"
sha256sum "$HOME/Backups/ai-knowledge-bot/bot-stage5-current-pre-006.sqlite3"
make up
```

`make up` собирает Codex CLI 0.172.0 для встроенного hosted `--search`; новых Python-пакетов и Exa credentials не требуется. После запуска проверьте SQLite и migration 6:

```bash
docker compose --env-file /dev/null exec -T worker python -c '
import sqlite3
db=sqlite3.connect("file:/data/bot.sqlite3?mode=ro",uri=True)
print("integrity:",db.execute("PRAGMA integrity_check").fetchone()[0])
print("foreign keys:",db.execute("PRAGMA foreign_key_check").fetchall())
print("migration 6:",db.execute("SELECT count(*) FROM schema_migrations WHERE version=6").fetchone()[0])
print("rag mode:",db.execute("SELECT rag_mode,count(*) FROM chat_sessions GROUP BY rag_mode").fetchall())
for table in ("knowledge_items","chat_sessions","chat_messages","chat_message_web_sources"):
    print(table+" rows:",db.execute("SELECT count(*) FROM "+table).fetchone()[0])
db.close()
'
docker compose --env-file /dev/null logs --tail=80 worker
```

Не используйте `docker compose down -v`. Убедитесь, что counts старой библиотеки/чатов не уменьшились. Достаточно трёх новых Telegram smoke: (A) вопрос про Compose `up -d` и проверку контейнеров; (B) тема без знаний в библиотеке; (C) переключить чат на «Только библиотека» и задать вопрос без локального источника. Сценарии 1–4 и 5.2 повторно вручную не проходить.

### Развёртывание и проверка миграции 004 владельцем

Этот раздел описывает первоначальное применение миграции. Для уже работающего экземпляра повторный backup и ручной запуск SQL не нужны. Не перезаписывайте сохранённые pre-migration копии. Перед будущими миграциями используйте новую датированную копию. Команда первоначального backup использует SQLite online backup API и проверяет копию:

```bash
set -eu
umask 077
mkdir -p "$HOME/Backups/ai-knowledge-bot"
chmod 700 "$HOME/Backups/ai-knowledge-bot"
docker compose --env-file /dev/null exec -T worker python -c '
import sqlite3
db=sqlite3.connect("file:/data/bot.sqlite3?mode=ro",uri=True)
print({t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("users","jobs","knowledge_items")})
db.close()
'
backup="$HOME/Backups/ai-knowledge-bot/bot-stage5-pre-004-$(date +%Y%m%d-%H%M%S).sqlite3"
tmp="${backup}.tmp"
test ! -e "$backup"
test ! -e "$tmp"
docker compose --env-file /dev/null exec -T worker python -c '
import sqlite3, sys
src = sqlite3.connect("file:/data/bot.sqlite3?mode=ro", uri=True)
dst = sqlite3.connect(":memory:")
src.backup(dst)
assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
sys.stdout.buffer.write(dst.serialize())
src.close()
dst.close()
' > "$tmp"
python3 -c 'import sqlite3,sys; db=sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True); print(db.execute("PRAGMA integrity_check").fetchone()[0]); db.close()' "$tmp"
chmod 600 "$tmp"
mv "$tmp" "$backup"
sha256sum "$backup"
```

После этого выполните `docker compose --env-file /dev/null config --quiet` и `make up`. Запишите counts `users`, `jobs`, `knowledge_items` до сборки и сравните с результатом после неё. Для проверки production схемы, целостности и совместимости aiogram:

```bash
docker compose --env-file /dev/null exec -T worker python -c '
import sqlite3
db=sqlite3.connect("file:/data/bot.sqlite3?mode=ro",uri=True)
print("integrity:", db.execute("PRAGMA integrity_check").fetchone()[0])
print("foreign keys:", db.execute("PRAGMA foreign_key_check").fetchall())
print("migration:", db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0])
print("chat tables:", sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type=\"table\" AND name LIKE \"chat_%\"")))
print("legacy counts:", {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("users","jobs","knowledge_items")})
db.close()
'
docker compose --env-file /dev/null exec -T worker python -c '
import aiogram
from aiogram import Bot
from aiogram.types import Message
print("aiogram:", aiogram.__version__)
print("topic methods:", {n: hasattr(Bot,n) for n in ("create_forum_topic","edit_forum_topic","delete_forum_topic")})
print("message_thread_id:", "message_thread_id" in Message.model_fields)
'
```

Ожидается `integrity: ok`, пустой `foreign keys`, migration `4`, таблицы `chat_message_sources`, `chat_messages`, `chat_sessions`; legacy counts должны совпасть со значениями до сборки. Методы Bot API и поле `message_thread_id` должны быть `True`.

Telegram smoke 5.2 уже выполнен владельцем; новая ручная проверка 5.3 описана выше. На 5.3 нужно проверить ответы по сохранённой библиотеке; длинный контекст, follow-up и проверку официальных страниц не тестировать до отдельных подэтапов.

`deleteForumTopic` удаляет сообщения темы на стороне Telegram. Приложение управляет активными данными SQLite; внешние резервные копии могут сохранять историю до своего истечения или удаления.

## Обновление и восстановление

Сделать резервные копии, обновить исходники, выполнить `make test`, Compose config и собрать/запустить образ; проверить `make status`/логи и smoke. Восстановление: остановить worker, восстановить named volume и SOPS-файл из защищённых копий, сверить age identity, затем поднять контейнер и проверить очередь. Не перегенерировать age identity при наличии старого SOPS-файла.

### Обновление UX AI-чатов после функционального smoke

Функциональный сценарий 5.2 уже выполнен на живом worker. Для установки локальных исправлений темы и клавиатуры используйте в каталоге проекта:

```bash
cd ~/Desktop/tg-bot
docker compose --env-file /dev/null config --quiet
make up
```

Если Docker требует локальный proxy bridge, запустите `make proxy-bridge` в отдельном терминале и оставьте его открытым на время сборки. `make up` пересобирает worker и сохраняет named volume; не используйте `docker compose down -v`. После запуска отправьте `/start` в General: бот удалит старую постоянную клавиатуру и покажет компактное inline-меню. Команды `/menu`, `/chats`, `/newchat`, `/help` доступны через поле ввода или стандартную кнопку Telegram Menu.

Короткая проверка на Desktop и iPhone: (1) `/start` в General убирает старую клавиатуру и показывает меню 2×2; (2) «AI-чаты» открывает список без действий под каждой записью; карточка чата показывает переход/rename/delete; (3) создать чат через меню и убедиться, что тема одна; (4) отправить два обычных текста — без ответов-подтверждений; (5) `/menu` в теме показывает карточку и команда не сохраняется как сообщение; (6) перезапустить worker и проверить историю, темы и библиотеку.

`New Thread` в клиенте может создать implicit topic до отправки текста. Без ограничений BotFather slash-команда не создаёт сессию, первый обычный текст связывает тему и сохраняется. Для предотвращения случайных тем рекомендуется вручную включить BotFather **Disallow users to create new threads**; bot-created topics через Bot API остаются основным потоком. Настройка не менялась автоматически. Подробности: [Telegram Forum Topics](https://core.telegram.org/api/forum). Не удаляйте старые `New Chat` темы автоматически.

Вкладка **All** — агрегат Telegram-клиента. Bot API не предоставляет настройку её скрытия; Sidebar Mode может показывать список тем в боковой панели, но не убирает All. Это вывод из опубликованных возможностей Bot API; см. [Bot API](https://core.telegram.org/bots/api). Настройки BotFather/Sidebar Mode в ходе разработки не менялись. Официальная ссылка для открытия темы формируется как `https://t.me/<bot_username>/<message_thread_id>` ([Bot API changelog](https://core.telegram.org/bots/api-changelog)).

## Будущий VPS

Сначала проверить доступность исходящих Telegram, YouTube и Codex, CPU/RAM/диск, ограничения namespace/bwrap и скорость реальных тестовых видео. Не публиковать inbound HTTP API. Подробности нагрузки этапа 3 фиксировать по измерениям, а не по предположениям.

## Этап 6: подготовка базы к переносу

Для безопасной подготовки копии используйте `scripts/export_worker_sqlite.sh` и `scripts/sqlite_ops.py`; инструменты не требуют новых зависимостей. Export создаёт snapshot активного volume через SQLite Backup API и выгружает его в новый закрытый файл. Затем источник читается только для чтения, а prepare создаёт отдельную полную backup и production-копию. Никогда не запускайте очистку непосредственно на активном файле:

```bash
umask 077
install -d -m 700 "$HOME/Backups/ai-knowledge-bot/stage6"
scripts/export_worker_sqlite.sh "$HOME/Backups/ai-knowledge-bot/stage6/source.sqlite3"
python3 scripts/sqlite_ops.py inspect "$HOME/Backups/ai-knowledge-bot/stage6/source.sqlite3"
python3 scripts/sqlite_ops.py prepare-production \
  "$HOME/Backups/ai-knowledge-bot/stage6/source.sqlite3" \
  "$HOME/Backups/ai-knowledge-bot/stage6/full-before-clean.sqlite3" \
  "$HOME/Backups/ai-knowledge-bot/stage6/production.sqlite3"
python3 scripts/sqlite_ops.py inspect "$HOME/Backups/ai-knowledge-bot/stage6/production.sqlite3"
```

`prepare-production` откажется перезаписывать выходные файлы, сначала создаст полную копию, проверит фактические foreign keys и удалит только дерево, начинающееся с `chat_sessions`, в отдельной production-копии. Исходная база и полная резервная копия сохраняют тестовые чаты. Сверьте integrity/FK, counts и fingerprints категорий, знаний и отчётов. Для активного named volume сначала снимайте snapshot через `Connection.backup()`, например `scripts/backup_worker_sqlite.sh` создаёт зашифрованный архив; для несжатой копии используйте одноразовый snapshot в `/data/tmp`, перенесите его `docker compose cp`, а затем удалите временный файл. Не используйте `cp` на работающей SQLite.

`scripts/sqlite_ops.py restore ENCRYPTED-OR-PLAIN-SQLITE NEW-PATH` создаёт и проверяет новую SQLite-копию; age-файл перед этим расшифровывается во временный закрытый каталог командой `age --decrypt --identity PRIVATE_IDENTITY --output TEMP.sqlite3 BACKUP.sqlite3.age`. Не указывайте приватный ключ в аргументах и не сохраняйте открытый снимок на VPS. Выходной путь должен быть новым. После проверки уничтожьте только временный plaintext согласно принятой на хосте процедуре.

`scripts/backup_worker_sqlite.sh BACKUP_DIRECTORY` проверяет, что запущен ровно один worker, создаёт online snapshot, проверяет SQLite, шифрует публичным age recipient и удерживает заданное число файлов (`BACKUP_RETENTION`, не меньше 2). Он пока хранит копию только в указанном каталоге и не загружает её offsite. До ежедневного запуска на VPS настройте каталог вне volume с mode 700, создайте recipient, приватная identity которого хранится вне VPS, и отдельно проверьте расшифровку и восстановление. Не выдавайте обычному хостовому cron доступ к секретам; скрипт использует только публичный recipient.

Перед реальным переносом требуется получить актуальный snapshot из работающего volume, выполнить `prepare-production`, повторно проверить `production.sqlite3`, затем остановить локальный polling и только после проверки запуска VPS worker. Текущий локальный Docker socket в агентской среде недоступен, поэтому активная база здесь не снята; реальные исходные данные не затронуты.


### Обновление 5.4 и migration 007

Текущая версия добавляет к `chat_sessions` сводку разговора и курсор сжатия. Перед первым `make up` с этим кодом сделайте свежую проверенную SQLite backup тем же способом через SQLite Backup API, что указан выше; существующие копии до 007 не подходят. Остановите worker, создайте копию через `src.backup(dst)`, проверьте `integrity_check=ok` и `foreign_key_check`, задайте права 600, затем пересоберите worker (`make up`). Не запускайте SQL вручную и не используйте `docker compose down -v`. После запуска проверьте migration 7 и целостность в режиме read-only.

Параметры памяти (не секреты): `CHAT_CONTEXT_MAX_MESSAGES` (2–16, default 8), `CHAT_CONTEXT_MAX_CHARS` (1500–6000, default 3600), `CHAT_SUMMARY_TRIGGER_MESSAGES` (4–24, default 8), `CHAT_SUMMARY_TRIGGER_CHARS` (1000–12000, default 6000). Сжатие не удаляет исходные сообщения; при ошибке остаются предыдущая сводка и курсор. Не включайте в отчёты полный текст чата или секреты.

### Подэтап 5.5 и migration 008

Migration `008_knowledge_verifications.sql` автоматически применяется `Database.initialize()` при запуске worker и добавляет новую таблицу проверки актуальности. **Перед первой сборкой/запуском этой версии сделайте новую резервную копию активной SQLite** через Python `sqlite3.Connection.backup()` по образцу выше. SQLite Backup API даёт согласованную копию и при работающем worker; сохраняйте закрытую датированную копию вне volume с mode 600, затем проверяйте на копии `PRAGMA integrity_check` (`ok`) и `PRAGMA foreign_key_check` (пусто). Не используйте обычный `cp` активного файла и не запускайте миграцию вручную. После получения свежей проверенной копии можно выполнить обычный `make up`; затем read-only проверить `schema_migrations` version 8 и целостность. Предыдущая backup до migration 007 не заменяет новую. В этой рабочей сессии migration применялась только на scratch SQLite; активную базу и Docker worker агент не менял.

`KNOWLEDGE_VERIFICATION_CACHE_TTL_SEC` задаёт кэш отчётов (по умолчанию 2592000 секунд, диапазон 3600–7776000). Ручное «Проверить заново» обходит кэш. Фактическая доступность Codex hosted search зависит от worker auth/network; автоматические mock-тесты её не подтверждают.


## Preflight и команды Make

`make skills-check` выполняет диагностическую проверку локальной среды без сетевых запросов и установок. Worker выполняет ту же проверку перед запуском; критическая ошибка останавливает старт до создания базы/Telegram polling. После изменения системных или Python-зависимостей пересоберите образ (`make build`, затем `make up`). `make lint`, `make compose-check`, `make test` запускают соответствующие проверки. `make backup` требует каталог вне проекта и отдельную age identity; не запускайте backup на произвольный путь, проверьте права назначения и сохраните копию вне этого VPS.

Для будущего production VPS пока не существует. Не считать этот preflight или локальный Compose config проверкой реального Telegram/Codex запуска на сервере.
