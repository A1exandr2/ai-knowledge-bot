#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 NEW_LOCAL_SQLITE_PATH" >&2
    exit 2
fi

command -v docker >/dev/null 2>&1 || { echo "Docker CLI is required." >&2; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "Python 3 is required." >&2; exit 2; }
command -v realpath >/dev/null 2>&1 || { echo "realpath is required." >&2; exit 2; }
destination=$(realpath -m -- "$1")
if [ -e "$destination" ] || [ -L "$destination" ]; then
    echo "Destination already exists; refusing to overwrite it." >&2
    exit 2
fi

umask 077
mkdir -p -- "$(dirname -- "$destination")"
worker_id=$(docker compose --env-file /dev/null ps -q worker)
set -- $worker_id
if [ "$#" -ne 1 ]; then
    echo "Expected exactly one Compose worker container; refusing export." >&2
    exit 2
fi
worker_id=$1
if [ "$(docker inspect --format '{{.State.Running}}' "$worker_id")" != true ]; then
    echo "Compose worker is not running; refusing export." >&2
    exit 2
fi

stamp=$(date -u +%Y%m%dT%H%M%SZ)-$$
remote_path="/data/tmp/sqlite-export-${stamp}.sqlite3"
temporary="${destination}.tmp.$$"
cleanup() {
    docker exec "$worker_id" python -c 'import pathlib,sys; pathlib.Path(sys.argv[1]).unlink(missing_ok=True)' \
        "$remote_path" >/dev/null 2>&1 || true
    rm -f -- "$temporary"
}
trap cleanup EXIT HUP INT TERM

docker exec -e SQLITE_BACKUP_PATH="$remote_path" "$worker_id" python -c '
import os, sqlite3
source = sqlite3.connect("file:/data/bot.sqlite3?mode=ro", uri=True, timeout=15)
destination = sqlite3.connect(os.environ["SQLITE_BACKUP_PATH"], timeout=15)
try:
    source.backup(destination, pages=256, sleep=0.05)
    destination.commit()
    if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("snapshot integrity check failed")
    if destination.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("snapshot foreign key check failed")
finally:
    destination.close()
    source.close()
os.chmod(os.environ["SQLITE_BACKUP_PATH"], 0o600)
print("SQLite Backup API snapshot verified.")
'
docker cp "$worker_id:$remote_path" "$temporary" >/dev/null
chmod 600 "$temporary"
python3 scripts/sqlite_ops.py inspect "$temporary" >/dev/null
mv -- "$temporary" "$destination"
printf 'Verified SQLite snapshot exported to: %s\n' "$destination"
