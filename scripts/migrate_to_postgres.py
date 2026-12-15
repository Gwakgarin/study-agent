"""Copy the old SQLite database, note files and FAISS indexes into Postgres.

The source is only read. The target must be empty, and everything is written and checked
in one transaction, so a failure leaves the target as it was and the script can be rerun.
No embedding is recomputed: vectors come out of the FAISS indexes, so this costs nothing.

    python -m scripts.migrate_to_postgres --data-dir path/to/copy/of/data          # DATABASE_URL from .env
    python -m scripts.migrate_to_postgres --data-dir ... --dry-run                  # check, then roll back

Needs faiss-cpu (requirements-dev.txt).
"""

import argparse
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import faiss
import numpy as np

from src import db
from src.ingest import SUPPORTED_SUFFIXES, embedding_key, embedding_text

# table -> (columns, columns holding a time, columns holding 0/1 flags)
TABLES = {
    "users": (("id", "username", "password_hash", "created_at", "is_guest"), ("created_at",), ("is_guest",)),
    "logins": (("token_hash", "user_id", "expires_at"), ("expires_at",), ()),
    "projects": (("id", "name", "created_at", "user_id"), ("created_at",), ()),
    "sessions": (("session_id", "project_id", "messages", "updated_at"), ("updated_at",), ()),
    "quiz_answers": (("quiz_id", "project_id", "choice", "correct", "answered_at"), ("answered_at",), ("correct",)),
    "chat_usage": (("user_id", "used_at"), ("used_at",), ()),
    "guest_starts": (("ip_hash", "started_at"), ("started_at",), ()),
    "answers": (("id", "project_id", "topic", "correct", "answered_at"), ("answered_at",), ("correct",)),
    "schedule": (
        ("project_id", "topic", "repetitions", "interval_days", "ease_factor", "next_review_at"),
        ("next_review_at",),
        (),
    ),
    "request_log": (
        (
            "id", "created_at", "user_hash", "is_guest", "project_id", "session_id", "endpoint", "question",
            "searches", "gate", "llm_calls", "input_tokens", "cached_input_tokens", "output_tokens",
            "cost_usd", "latency_ms", "first_token_ms", "status", "error",
        ),
        ("created_at",),
        ("is_guest",),
    ),
}  # fmt: skip
SERIAL_TABLES = ("answers", "request_log")
# Columns added to old databases only when the app next opened them.
DEFAULTS = {"is_guest": 0, "user_id": None}


def _time(value: str) -> datetime:
    # SQLite's datetime('now') is UTC without saying so; request_log already carries the offset.
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def read_rows(source: sqlite3.Connection, table: str) -> list[tuple] | None:
    """The table's rows in TABLES' column order and Postgres types, or None if the source has no such table."""
    columns, times, flags = TABLES[table]
    present = {row[1] for row in source.execute(f"PRAGMA table_info({table})")}
    if not present:
        return None
    selected = ", ".join(c if c in present else "NULL" for c in columns)
    rows = []
    for row in source.execute(f"SELECT {selected} FROM {table}"):
        values = []
        for column, value in zip(columns, row):
            if column not in present:
                value = DEFAULTS[column]
            if column in times and value is not None:
                value = _time(value)
            elif column in flags:
                value = bool(value)
            values.append(value)
        rows.append(tuple(values))
    return rows


def read_subject(folder: Path) -> tuple[dict[str, bytes], list[tuple[dict, np.ndarray]]]:
    """One subject's note files, and its indexed chunks with their vectors."""
    notes_dir, index_dir = folder / "notes", folder / "index"
    files = {
        p.name: p.read_bytes()
        for p in sorted(notes_dir.glob("*"))
        if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES
    }
    chunks = []
    if (index_dir / "notes.index").exists():
        metadata = json.loads((index_dir / "metadata.json").read_text())
        index = faiss.read_index(str(index_dir / "notes.index"))
        if index.ntotal != len(metadata):
            raise SystemExit(f"{folder.name}: index has {index.ntotal} vectors but {len(metadata)} chunks")
        if index.d != db.EMBEDDING_DIM:
            raise SystemExit(f"{folder.name}: vectors have {index.d} dimensions, not {db.EMBEDDING_DIM}")
        chunks = [(m, index.reconstruct(i)) for i, m in enumerate(metadata)]
    return files, chunks


def migrate(data_dir: Path, dry_run: bool = False) -> dict:
    database = data_dir / "tracker.db"
    if not database.exists():
        raise SystemExit(f"No database at {database}")
    source = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    report: dict = {"tables": {}, "subjects": 0, "notes": 0, "chunks": 0, "warnings": []}

    class DryRun(Exception):
        pass

    try:
        with db.transaction() as conn:
            targets = (*TABLES, "notes", "chunks")
            occupied = [t for t in targets if conn.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone()]
            if occupied:
                raise SystemExit(f"The target database already has rows in: {', '.join(occupied)}. Use an empty one.")

            for table, (columns, _, _) in TABLES.items():
                rows = read_rows(source, table)
                if rows is None:
                    report["tables"][table] = "not in source"
                    continue
                names, marks = ", ".join(columns), ", ".join(["%s"] * len(columns))
                with conn.cursor() as cursor:
                    cursor.executemany(f"INSERT INTO {table} ({names}) VALUES ({marks})", rows)
                copied = conn.execute(f"SELECT {names} FROM {table}").fetchall()
                if sorted(map(repr, _utc(copied))) != sorted(map(repr, _utc(rows))):
                    raise SystemExit(f"{table}: rows read back differ from the source")
                report["tables"][table] = len(rows)

            for table in SERIAL_TABLES:
                conn.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE(MAX(id), 0) + 1, false)"
                    f" FROM {table}"
                )

            projects = {r[0] for r in conn.execute("SELECT id FROM projects").fetchall()}
            folders = data_dir / "projects"
            for folder in sorted(folders.iterdir()) if folders.is_dir() else []:
                if not folder.is_dir():
                    continue
                if folder.name not in projects:
                    report["warnings"].append(f"{folder.name}: no such subject in the database, folder skipped")
                    continue
                _copy_subject(conn, folder, report)

            if dry_run:
                raise DryRun
    except DryRun:
        report["dry_run"] = True
    finally:
        source.close()
    return report


def _utc(rows: list[tuple]) -> list[tuple]:
    return [tuple(v.astimezone(UTC) if isinstance(v, datetime) else v for v in row) for row in rows]


def _copy_subject(conn, folder: Path, report: dict) -> None:
    files, chunks = read_subject(folder)
    report["subjects"] += 1
    indexed = {m["source"] for m, _ in chunks}
    for name in indexed - files.keys():
        report["warnings"].append(f"{folder.name}: {name} is indexed but its file is missing (stored empty)")
        files[name] = b""
    for name in files.keys() - indexed:
        report["warnings"].append(f"{folder.name}: {name} has no indexed chunks")

    note_ids = {}
    for name, content in files.items():
        note_ids[name] = conn.execute(
            "INSERT INTO notes (project_id, name, content) VALUES (%s, %s, %s) RETURNING id",
            (folder.name, name, content),
        ).fetchone()[0]
    for meta, vector in chunks:
        conn.execute(
            "INSERT INTO chunks (note_id, project_id, chunk_index, section, text, embedding_key, embedding)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                note_ids[meta["source"]],
                folder.name,
                meta["chunk_index"],
                meta.get("section", ""),
                meta["text"],
                embedding_key(embedding_text(meta)),
                vector,
            ),
        )

    stored = conn.execute(
        "SELECT notes.name, chunk_index, text, embedding FROM chunks JOIN notes ON notes.id = note_id"
        " WHERE chunks.project_id = %s",
        (folder.name,),
    ).fetchall()
    by_key = {(name, i): (text, vector.to_numpy()) for name, i, text, vector in stored}
    for meta, vector in chunks:
        text, copied = by_key[(meta["source"], meta["chunk_index"])]
        if text != meta["text"] or not np.array_equal(copied, vector):
            raise SystemExit(f"{folder.name}: chunk {meta['source']}#{meta['chunk_index']} differs from the source")

    for name, content in files.items():
        row = conn.execute("SELECT content FROM notes WHERE id = %s", (note_ids[name],)).fetchone()
        if bytes(row[0]) != content:
            raise SystemExit(f"{folder.name}: {name} differs from the source")
    report["notes"] += len(files)
    report["chunks"] += len(chunks)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, required=True, help="old data folder (tracker.db, projects/)")
    parser.add_argument("--dry-run", action="store_true", help="copy and check, then roll back")
    args = parser.parse_args()
    print(json.dumps(migrate(args.data_dir, args.dry_run), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
