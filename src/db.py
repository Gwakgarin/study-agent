"""The one Postgres database: accounts, study data, request log, notes and their vectors."""

import atexit
import threading
import time
import weakref
from contextlib import contextmanager

import psycopg
from pgvector.psycopg import register_vector
from psycopg_pool import ConnectionPool

from src.config import settings

# text-embedding-3-small. Changing to a model with another size needs a column change and re-embedding.
EMBEDDING_DIM = 1536

SCHEMA = f"""
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    is_guest BOOLEAN NOT NULL DEFAULT FALSE
);
-- Usernames are unique regardless of case.
CREATE UNIQUE INDEX IF NOT EXISTS users_username_lower ON users (lower(username));

CREATE TABLE IF NOT EXISTS logins (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    messages TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS quiz_answers (
    quiz_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    choice INTEGER NOT NULL,
    correct BOOLEAN NOT NULL,
    answered_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS chat_usage (
    user_id TEXT NOT NULL,
    used_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS chat_usage_user ON chat_usage (user_id, used_at);

CREATE TABLE IF NOT EXISTS guest_starts (
    ip_hash TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS guest_starts_ip ON guest_starts (ip_hash, started_at);

CREATE TABLE IF NOT EXISTS answers (
    id BIGSERIAL PRIMARY KEY,
    project_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    correct BOOLEAN NOT NULL,
    answered_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS answers_project ON answers (project_id);

CREATE TABLE IF NOT EXISTS schedule (
    project_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    repetitions INTEGER NOT NULL DEFAULT 0,
    interval_days DOUBLE PRECISION NOT NULL DEFAULT 0,
    ease_factor DOUBLE PRECISION NOT NULL DEFAULT 2.5,
    next_review_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, topic)
);

CREATE TABLE IF NOT EXISTS request_log (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL,
    user_hash TEXT NOT NULL,
    is_guest BOOLEAN NOT NULL,
    project_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    question TEXT NOT NULL,
    searches TEXT NOT NULL,
    gate TEXT NOT NULL,
    llm_calls TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    cached_input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd DOUBLE PRECISION NOT NULL,
    latency_ms INTEGER NOT NULL,
    first_token_ms INTEGER,
    status TEXT NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS request_log_created ON request_log (created_at);
CREATE INDEX IF NOT EXISTS request_log_user ON request_log (user_hash, created_at);

-- A note's file, and the searchable pieces cut from it. Deleting a note (or its subject)
-- removes its chunks and vectors in the same transaction through the cascades.
CREATE TABLE IF NOT EXISTS notes (
    id BIGSERIAL PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    content BYTEA NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (project_id, name)
);

CREATE TABLE IF NOT EXISTS chunks (
    id BIGSERIAL PRIMARY KEY,
    note_id BIGINT NOT NULL REFERENCES notes (id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    section TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    embedding_key TEXT NOT NULL,
    embedding vector({EMBEDDING_DIM}) NOT NULL
);
-- Search is exact within one subject, so a plain index on the subject is all it needs
-- (see docs/postgres.md for the HNSW comparison).
CREATE INDEX IF NOT EXISTS chunks_project ON chunks (project_id);
CREATE INDEX IF NOT EXISTS chunks_note ON chunks (note_id);
"""

_pool: ConnectionPool | None = None
_lock = threading.Lock()


def _url() -> str:
    if settings.database_url is None:
        raise RuntimeError("DATABASE_URL is not set. Copy .env.example to .env and add your Postgres URL.")
    return settings.database_url.get_secret_value()


def init_schema(url: str) -> None:
    with psycopg.connect(url, prepare_threshold=None) as conn:
        # Two processes starting at once would otherwise race on CREATE ... IF NOT EXISTS.
        conn.execute("SELECT pg_advisory_xact_lock(727004)")
        conn.execute(SCHEMA)


# When each pooled connection was last handed back.
_returned: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
# A connection used this recently is trusted without asking the server.
TRUST_SECONDS = 60


def _mark_returned(conn: psycopg.Connection) -> None:
    _returned[conn] = time.monotonic()


def _check_if_idle(conn: psycopg.Connection) -> None:
    """Neon closes idle connections when it suspends, so those are tested before use.

    Testing every time would add a network round trip to every query.
    """
    if time.monotonic() - _returned.get(conn, 0) > TRUST_SECONDS:
        ConnectionPool.check_connection(conn)


def _get_pool() -> ConnectionPool:
    global _pool
    with _lock:
        if _pool is None:
            url = _url()
            init_schema(url)
            _pool = ConnectionPool(
                url,
                min_size=1,
                max_size=10,
                # Each statement commits on its own, so a single query is a single round trip
                # (no BEGIN or COMMIT). A pooled Neon endpoint cannot keep prepared statements.
                kwargs={"autocommit": True, "prepare_threshold": None},
                configure=register_vector,
                reset=_mark_returned,
                check=_check_if_idle,
                open=True,
            )
        return _pool


@contextmanager
def connect():
    """A pooled connection where each statement commits on its own.

    Use transaction() when several statements must succeed or fail together.
    """
    with _get_pool().connection() as conn:
        yield conn


@contextmanager
def transaction():
    """A pooled connection in one transaction: commits on success, rolls back on an error."""
    with connect() as conn, conn.transaction():
        yield conn


def close() -> None:
    global _pool
    with _lock:
        if _pool is not None:
            _pool.close()
            _pool = None


atexit.register(close)
