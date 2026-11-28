#!/usr/bin/env python3
"""Safe SQLite backup, verification, production-copy preparation, and restore."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

PRESERVED_TABLES = ("knowledge_categories", "knowledge_items", "knowledge_verifications", "knowledge_fts")
CHAT_ROOT = "chat_sessions"


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _database_path(path: str | Path, *, must_exist: bool) -> Path:
    database = Path(path).expanduser()
    if database.is_symlink():
        raise ValueError("database path must not be a symbolic link")
    resolved = database.resolve(strict=must_exist)
    if must_exist and not resolved.is_file():
        raise ValueError("database path is not a regular file")
    return resolved


def _connect_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _user_tables(connection: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    ))


def _integrity(connection: sqlite3.Connection) -> tuple[str, list[tuple]]:
    integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    foreign_keys = [tuple(row) for row in connection.execute("PRAGMA foreign_key_check")]
    return integrity, foreign_keys


def _primary_key_columns(connection: sqlite3.Connection, table: str) -> tuple[str, ...]:
    columns = connection.execute(f"PRAGMA table_info({_identifier(table)})").fetchall()
    return tuple(row[1] for row in sorted((row for row in columns if row[5]), key=lambda row: row[5]))


def _json_value(value):
    if isinstance(value, bytes):
        return {"blob_hex": value.hex()}
    return value


def _table_fingerprint(connection: sqlite3.Connection, table: str) -> str:
    columns = tuple(row[1] for row in connection.execute(f"PRAGMA table_info({_identifier(table)})"))
    primary_key = _primary_key_columns(connection, table)
    order = primary_key or columns
    query = f"SELECT * FROM {_identifier(table)} ORDER BY " + ",".join(_identifier(col) for col in order)
    digest = hashlib.sha256()
    for row in connection.execute(query):
        packed = json.dumps([_json_value(value) for value in row], ensure_ascii=False,
                            sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest.update(packed.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _counts(connection: sqlite3.Connection, tables: tuple[str, ...] | list[str]) -> dict[str, int]:
    existing = set(_user_tables(connection))
    return {
        table: int(connection.execute(f"SELECT count(*) FROM {_identifier(table)}").fetchone()[0])
        for table in tables if table in existing
    }


def _preserved_snapshot(connection: sqlite3.Connection) -> dict:
    tables = set(_user_tables(connection))
    required = {"knowledge_categories", "knowledge_items"}
    missing = required - tables
    if missing:
        raise ValueError("SQLite database is missing required knowledge tables")
    preserve = [table for table in PRESERVED_TABLES if table in tables]
    schema_version = None
    if "schema_migrations" in tables:
        schema_version = connection.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
    return {
        "counts": _counts(connection, preserve),
        "fingerprints": {table: _table_fingerprint(connection, table) for table in preserve},
        "schema_version": schema_version,
    }


def _chat_deletion_tree(connection: sqlite3.Connection) -> tuple[str, ...]:
    tables = _user_tables(connection)
    if CHAT_ROOT not in tables:
        raise ValueError("SQLite schema has no AI chat session root table")
    removal = {CHAT_ROOT}
    edges = []
    changed = True
    while changed:
        changed = False
        for child in tables:
            for fk in connection.execute(f"PRAGMA foreign_key_list({_identifier(child)})"):
                parent = fk[2]
                if parent not in removal:
                    continue
                if str(fk[6]).upper() != "CASCADE":
                    raise ValueError("AI chat dependent table does not cascade on delete")
                edges.append((parent, child))
                if child not in removal:
                    removal.add(child)
                    changed = True
    return tuple(sorted(removal))


def _metadata(connection: sqlite3.Connection) -> dict:
    tables = _user_tables(connection)
    integrity, foreign_keys = _integrity(connection)
    return {
        "integrity_check": integrity,
        "foreign_key_check": foreign_keys,
        "schema_version": (
            connection.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
            if "schema_migrations" in tables else None
        ),
        "table_counts": _counts(connection, tables),
        "preserved": _preserved_snapshot(connection),
    }


def verify_database(path: str | Path) -> dict:
    database = _database_path(path, must_exist=True)
    with _connect_readonly(database) as connection:
        metadata = _metadata(connection)
    if metadata["integrity_check"] != "ok":
        raise ValueError("SQLite integrity_check failed")
    if metadata["foreign_key_check"]:
        raise ValueError("SQLite foreign key check found violations")
    return metadata


def _create_backup(source: Path, destination: Path) -> None:
    if source == destination:
        raise ValueError("source and destination must be different")
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        with _connect_readonly(source) as source_connection:
            destination_connection = sqlite3.connect(destination, timeout=15)
            try:
                source_connection.backup(destination_connection, pages=256, sleep=0.05)
                destination_connection.commit()
            finally:
                destination_connection.close()
        os.chmod(destination, 0o600)
        verify_database(destination)
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def backup_database(source: str | Path, destination: str | Path) -> dict:
    source_path = _database_path(source, must_exist=True)
    destination_path = _database_path(destination, must_exist=False)
    if source_path == destination_path:
        raise ValueError("backup source and destination must be different")
    if destination_path.exists():
        raise FileExistsError("backup destination already exists")
    source_snapshot = verify_database(source_path)["preserved"]
    _create_backup(source_path, destination_path)
    destination_snapshot = verify_database(destination_path)["preserved"]
    if source_snapshot != destination_snapshot:
        destination_path.unlink(missing_ok=True)
        raise ValueError("backup verification does not match source knowledge data")
    return {"backup": str(destination_path), "checks": verify_database(destination_path)}


def prepare_production(source: str | Path, backup: str | Path, production: str | Path) -> dict:
    source_path = _database_path(source, must_exist=True)
    backup_path = _database_path(backup, must_exist=False)
    production_path = _database_path(production, must_exist=False)
    if len({source_path, backup_path, production_path}) != 3:
        raise ValueError("source, backup, and production database paths must be different")
    if backup_path.exists() or production_path.exists():
        raise FileExistsError("backup and production outputs must be new paths")

    original = verify_database(source_path)
    backup_database(source_path, backup_path)
    try:
        _create_backup(backup_path, production_path)
        with sqlite3.connect(production_path, timeout=15) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            chat_tables = _chat_deletion_tree(connection)
            before_chat_counts = _counts(connection, chat_tables)
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(f"DELETE FROM {_identifier(CHAT_ROOT)}")
            after_chat_counts = _counts(connection, chat_tables)
            if any(after_chat_counts.get(table, 0) != 0 for table in chat_tables):
                raise ValueError("chat-owned rows remain after cascade deletion")
            if _integrity(connection)[1]:
                raise ValueError("foreign key check failed after chat cleanup")
            if _preserved_snapshot(connection) != original["preserved"]:
                raise ValueError("production preparation changed knowledge or verification reports")
            connection.commit()
        production_check = verify_database(production_path)
        if production_check["preserved"] != original["preserved"]:
            raise ValueError("production copy does not preserve knowledge data")
        return {
            "source": str(source_path), "verified_backup": str(backup_path),
            "production_copy": str(production_path),
            "before": original["table_counts"],
            "after": production_check["table_counts"],
            "before_chat_tables": before_chat_counts,
            "preserved_counts": production_check["preserved"]["counts"],
            "after_chat_tables": after_chat_counts,
            "removed_chat_tables": list(chat_tables),
            "preserved_sha256": original["preserved"]["fingerprints"],
            "checks": {
                "integrity_check": production_check["integrity_check"],
                "foreign_key_check": production_check["foreign_key_check"],
                "schema_version": production_check["schema_version"],
            },
        }
    except Exception:
        production_path.unlink(missing_ok=True)
        raise


def restore_database(source: str | Path, destination: str | Path) -> dict:
    source_path = _database_path(source, must_exist=True)
    destination_path = _database_path(destination, must_exist=False)
    if source_path == destination_path:
        raise ValueError("restore source and destination must be different")
    if destination_path.exists():
        raise FileExistsError("restore destination already exists")
    source_snapshot = verify_database(source_path)["preserved"]
    _create_backup(source_path, destination_path)
    restored = verify_database(destination_path)
    if restored["preserved"] != source_snapshot:
        destination_path.unlink(missing_ok=True)
        raise ValueError("restored database does not match backup")
    return {"restored": str(destination_path), "checks": restored}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect", help="inspect schema, integrity, and row counts")
    inspect.add_argument("database")
    backup = commands.add_parser("backup", help="create and verify a new SQLite backup")
    backup.add_argument("source")
    backup.add_argument("destination")
    prepare = commands.add_parser("prepare-production", help="backup source, clone it, and remove only AI chat data in the clone")
    prepare.add_argument("source")
    prepare.add_argument("backup")
    prepare.add_argument("production")
    restore = commands.add_parser("restore", help="restore a verified backup to a new SQLite file")
    restore.add_argument("source")
    restore.add_argument("destination")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "inspect":
            result = verify_database(args.database)
        elif args.command == "backup":
            result = backup_database(args.source, args.destination)
        elif args.command == "prepare-production":
            result = prepare_production(args.source, args.backup, args.production)
        else:
            result = restore_database(args.source, args.destination)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"sqlite_ops: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
