#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: BACKUP_AGE_RECIPIENT=age1... BACKUP_RETENTION=7 $0 BACKUP_DIRECTORY" >&2
    exit 2
fi
: "${BACKUP_AGE_RECIPIENT:?Set the public age recipient for encrypted backups}"

backup_dir=$(realpath -m -- "$1")
retention=${BACKUP_RETENTION:-7}
case "$retention" in
    ''|*[!0-9]*) echo "BACKUP_RETENTION must be an integer >= 2" >&2; exit 2 ;;
esac
if [ "$retention" -lt 2 ]; then
    echo "BACKUP_RETENTION must be at least 2" >&2
    exit 2
fi
command -v docker >/dev/null 2>&1 || { echo "Docker CLI is required." >&2; exit 2; }
command -v age >/dev/null 2>&1 || { echo "age is required to encrypt backups." >&2; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "Python 3 is required." >&2; exit 2; }

umask 077
mkdir -p -- "$backup_dir"
chmod 700 "$backup_dir"
temp_dir=$(mktemp -d "${backup_dir%/}/.sqlite-backup.XXXXXXXX")
remote_path=
worker_id=
cleanup() {
    if [ -n "$remote_path" ] && [ -n "$worker_id" ]; then
        docker exec "$worker_id" python -c 'import pathlib,sys; pathlib.Path(sys.argv[1]).unlink(missing_ok=True)' \
            "$remote_path" >/dev/null 2>&1 || true
    fi
    rm -rf -- "$temp_dir"
}
trap cleanup EXIT HUP INT TERM

container_ids=$(docker compose --env-file /dev/null ps -q worker)
set -- $container_ids
if [ "$#" -ne 1 ]; then
    echo "Expected exactly one Compose worker container; refusing backup." >&2
    exit 2
fi
worker_id=$1
if [ "$(docker inspect --format '{{.State.Running}}' "$worker_id")" != true ]; then
    echo "Compose worker is not running; refusing volume backup." >&2
    exit 2
fi

stamp=$(date -u +%Y%m%dT%H%M%SZ)-$$
remote_path="/data/tmp/sqlite-backup-${stamp}-$$.sqlite3"
docker exec -i -e SQLITE_BACKUP_PATH="$remote_path" "$worker_id" python -c '
import os, sqlite3, sys
source = sqlite3.connect("file:/data/bot.sqlite3?mode=ro", uri=True, timeout=15)
destination = sqlite3.connect(os.environ["SQLITE_BACKUP_PATH"], timeout=15)
try:
    source.backup(destination, pages=256, sleep=0.05)
    destination.commit()
    if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("backup integrity check failed")
    if destination.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("backup foreign key check failed")
finally:
    destination.close()
    source.close()
os.chmod(os.environ["SQLITE_BACKUP_PATH"], 0o600)
print("SQLite Backup API snapshot verified.")
'

plain_path="$temp_dir/source.sqlite3"
docker cp "$worker_id:$remote_path" "$plain_path" >/dev/null
chmod 600 "$plain_path"
python3 scripts/sqlite_ops.py inspect "$plain_path" > "$temp_dir/verification.json"

encrypted_tmp="$temp_dir/backup.sqlite3.age"
final_path="$backup_dir/ai-knowledge-bot-${stamp}.sqlite3.age"
if [ -e "$final_path" ] || [ -L "$final_path" ]; then
    echo "Backup output already exists; refusing to overwrite it." >&2
    exit 2
fi
age --recipient "$BACKUP_AGE_RECIPIENT" --output "$encrypted_tmp" "$plain_path"
test -s "$encrypted_tmp"
mv -- "$encrypted_tmp" "$final_path"
chmod 600 "$final_path"

python3 - "$backup_dir" "$retention" <<'PY'
import pathlib, sys
directory = pathlib.Path(sys.argv[1])
keep = int(sys.argv[2])
backups = sorted(directory.glob("ai-knowledge-bot-*.sqlite3.age"),
                 key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)
for old in backups[keep:]:
    if old.is_file() and not old.is_symlink():
        old.unlink()
PY

printf 'Encrypted SQLite backup created; its plaintext snapshot passed integrity and foreign-key checks: %s\n' "$final_path"
