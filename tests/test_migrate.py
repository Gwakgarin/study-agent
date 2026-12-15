import json
import sqlite3

import faiss
import numpy as np
import pytest

from scripts.migrate_to_postgres import migrate
from src import auth, db, notes, projects, search, sessions, tracker
from tests.conftest import FakeOpenAI, pad


def _old_data(root):
    """A data folder in the layout the app used before Postgres."""
    (root / "projects" / "p1" / "notes").mkdir(parents=True)
    (root / "projects" / "p1" / "index").mkdir()
    (root / "projects" / "orphan" / "notes").mkdir(parents=True)
    (root / "projects" / "p1" / "notes" / "a.md").write_text("첫 노트", encoding="utf-8")

    vectors = np.array([pad([1.0, 0.0])], dtype="float32")
    index = faiss.IndexFlatIP(vectors.shape[1])
    index.add(vectors)
    faiss.write_index(index, str(root / "projects" / "p1" / "index" / "notes.index"))
    (root / "projects" / "p1" / "index" / "metadata.json").write_text(
        json.dumps([{"source": "a.md", "chunk_index": 0, "section": "", "text": "첫 노트"}])
    )

    conn = sqlite3.connect(root / "tracker.db")
    with conn:
        conn.executescript(
            """
            CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT, password_hash TEXT, created_at TEXT,
                                is_guest INTEGER);
            CREATE TABLE logins (token_hash TEXT PRIMARY KEY, user_id TEXT, expires_at TEXT);
            CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, created_at TEXT, user_id TEXT);
            CREATE TABLE sessions (session_id TEXT PRIMARY KEY, project_id TEXT, messages TEXT, updated_at TEXT);
            CREATE TABLE answers (id INTEGER PRIMARY KEY, project_id TEXT, topic TEXT, correct INTEGER,
                                  answered_at TEXT);
            """
        )
        conn.execute(
            "INSERT INTO users VALUES ('u1', 'Alice', ?, '2026-11-01 09:00:00', 0)", (auth.hash_password("password1"),)
        )
        conn.execute("INSERT INTO logins VALUES (?, 'u1', '2099-01-01 00:00:00')", (auth._token_hash("tok"),))
        conn.execute("INSERT INTO projects VALUES ('p1', 'SQLD', '2026-11-01 09:00:00', 'u1')")
        conn.execute("""INSERT INTO sessions VALUES ('s1', 'p1', '[{"role": "user", "content": "안녕"}]',
                        '2026-11-01 09:00:00')""")
        conn.execute("INSERT INTO answers VALUES (7, 'p1', '조인', 0, '2026-11-01 09:00:00')")
    conn.close()
    return root


def _snapshot(root):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_migration_carries_accounts_notes_chats_and_vectors(tmp_path, monkeypatch):
    root = _old_data(tmp_path)
    before = _snapshot(root)

    report = migrate(root)

    assert report["tables"]["users"] == 1 and report["tables"]["request_log"] == "not in source"
    assert (report["notes"], report["chunks"]) == (1, 1)
    assert any("orphan" in w for w in report["warnings"])
    assert _snapshot(root) == before  # the source is only read
    assert auth.authenticate("alice", "password1")["id"] == "u1"
    assert auth.user_for_token("tok")["username"] == "Alice"
    assert projects.get_project("p1")["created_at"] == "2026-11-01 09:00:00"
    assert sessions.load_session("s1") == [{"role": "user", "content": "안녕"}]
    assert notes.chunk_counts("p1") == [{"source": "a.md", "chunks": 1}]
    fake = FakeOpenAI(vectors_by_text={"q": [1.0, 0.0]})
    monkeypatch.setattr(search, "get_client", lambda: fake)
    assert search.search_notes("p1", "q")[0]["score"] == pytest.approx(1.0)
    # New ids continue after the copied ones.
    tracker.record_answer("p1", "조인", True)
    with db.connect() as conn:
        assert conn.execute("SELECT MAX(id) FROM answers").fetchone()[0] == 8


def test_migration_refuses_a_target_that_has_data(tmp_path):
    root = _old_data(tmp_path)
    migrate(root)

    with pytest.raises(SystemExit, match="already has rows"):
        migrate(root)


def test_dry_run_and_a_failed_migration_leave_the_target_empty(tmp_path):
    root = _old_data(tmp_path)
    assert migrate(root, dry_run=True)["dry_run"] is True
    assert projects.get_project("p1") is None

    (root / "projects" / "p1" / "index" / "metadata.json").write_text("[]")
    with pytest.raises(SystemExit, match="vectors"):
        migrate(root)
    assert projects.get_project("p1") is None
