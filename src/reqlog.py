"""One row per chat request: what was asked, what search found, what the gate decided,
which models ran, how many tokens they used, what it cost and how long it took.

The trace is passed down explicitly (not a context variable) because the streaming
answer is produced by a generator that FastAPI advances in separate threadpool calls.
Timestamps are ISO UTC strings and nested data is JSON text, so the table moves to
another database without changes.
"""

import hashlib
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from src.config import settings

DB_PATH = settings.db_path
log = logging.getLogger(__name__)


def get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS request_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            user_hash TEXT NOT NULL,
            is_guest INTEGER NOT NULL,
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
            cost_usd REAL NOT NULL,
            latency_ms INTEGER NOT NULL,
            first_token_ms INTEGER,
            status TEXT NOT NULL,
            error TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS request_log_created ON request_log (created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS request_log_user ON request_log (user_hash, created_at)")
    return conn


def chunk_id(source: str, index: int, text: str) -> str:
    # The index changes whenever a note upload rebuilds the index; the text hash still finds the chunk.
    return f"{source}#{index}:{hashlib.sha1(text.encode()).hexdigest()[:8]}"


def hash_user(user_id: str) -> str:
    return hashlib.sha256(user_id.encode()).hexdigest()[:16]


def _now() -> datetime:
    return datetime.now(UTC)


def cost_of(model: str, input_tokens: int, output_tokens: int, cached_input_tokens: int = 0) -> float:
    """USD for one call, from the per-million-token prices in settings.

    input_tokens includes the cached ones, so the cached part is billed at the cached price and
    the rest at the input price. A model missing from the table is billed at the highest input,
    cached and output price in it, so a wrong model name cannot slip under the daily cost cap;
    add_usage marks it priced=false. The API reports cached reads only: cache writes are not
    billed separately for these models and have no token count in the response, so none is added.
    """
    prices = settings.model_prices_per_million
    price = prices.get(model)
    if price is None:
        price = tuple(max(p[i] for p in prices.values()) for i in range(3))
    cached = min(max(cached_input_tokens, 0), input_tokens)
    return ((input_tokens - cached) * price[0] + cached * price[1] + output_tokens * price[2]) / 1_000_000


@dataclass
class Trace:
    user_id: str
    is_guest: bool
    project_id: str
    session_id: str
    endpoint: str
    question: str
    started: float = field(default_factory=time.perf_counter)
    first_token_ms: int | None = None
    searches: list[dict] = field(default_factory=list)
    gate: list[dict] = field(default_factory=list)
    llm_calls: list[dict] = field(default_factory=list)
    status: str = "ok"
    error: str | None = None

    def add_usage(self, kind: str, model: str, usage) -> None:
        """Record one model call. usage is the SDK's usage object (or None when the response had none)."""
        input_tokens = getattr(usage, "prompt_tokens", 0) or 0
        output_tokens = getattr(usage, "completion_tokens", 0) or 0
        # Part of input_tokens that OpenAI served from its prompt cache (billed at the cached price).
        cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0) or 0
        self.llm_calls.append(
            {
                "kind": kind,
                "model": model,
                "input_tokens": input_tokens,
                "cached_input_tokens": cached,
                "output_tokens": output_tokens,
                "cost_usd": cost_of(model, input_tokens, output_tokens, cached),
                "priced": model in settings.model_prices_per_million,
                "usage_missing": usage is None,
            }
        )

    def add_search(self, query: str, chunks: list[dict]) -> None:
        """chunks: [{"id": "<note file>#<chunk index>:<text hash>", "score": cosine}] in ranked order."""
        self.searches.append({"query": query, "chunks": chunks})

    def add_gate(self, stage: str, query: str, answerable: bool, concept: str | None, error: str | None = None) -> None:
        self.gate.append(
            {"stage": stage, "query": query, "answerable": answerable, "concept": concept, "error": error}
        )

    def mark_first_token(self) -> None:
        if self.first_token_ms is None:
            self.first_token_ms = int((time.perf_counter() - self.started) * 1000)

    def fail(self, exc: BaseException) -> None:
        self.status = "error"
        self.error = f"{type(exc).__name__}: {exc}"[:500]

    def save(self) -> None:
        """Write the row. A failed write is logged and swallowed: the answer matters more than its record."""
        try:
            self._write()
        except Exception:
            log.exception("could not write request_log row")

    def _write(self) -> None:
        input_tokens = sum(c["input_tokens"] for c in self.llm_calls)
        cached_input_tokens = sum(c["cached_input_tokens"] for c in self.llm_calls)
        output_tokens = sum(c["output_tokens"] for c in self.llm_calls)
        cost = sum(c["cost_usd"] for c in self.llm_calls)
        now = _now()
        conn = get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO request_log (
                    created_at, user_hash, is_guest, project_id, session_id, endpoint, question,
                    searches, gate, llm_calls, input_tokens, cached_input_tokens, output_tokens,
                    cost_usd, latency_ms, first_token_ms, status, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now.isoformat(),
                    hash_user(self.user_id),
                    int(self.is_guest),
                    self.project_id,
                    self.session_id,
                    self.endpoint,
                    self.question,
                    json.dumps(self.searches, ensure_ascii=False),
                    json.dumps(self.gate, ensure_ascii=False),
                    json.dumps(self.llm_calls, ensure_ascii=False),
                    input_tokens,
                    cached_input_tokens,
                    output_tokens,
                    cost,
                    int((time.perf_counter() - self.started) * 1000),
                    self.first_token_ms,
                    self.status,
                    self.error,
                ),
            )
            _purge(conn, now)
        conn.close()


def _purge(conn: sqlite3.Connection, now: datetime) -> int:
    cutoff = now - timedelta(days=settings.request_log_retention_days)
    return conn.execute("DELETE FROM request_log WHERE created_at < ?", (cutoff.isoformat(),)).rowcount


def purge_expired() -> int:
    """Delete rows past the retention period. Runs at server start and on every new row,
    so old rows go even on a day nobody chats once the server wakes up."""
    conn = get_connection()
    with conn:
        removed = _purge(conn, _now())
    conn.close()
    return removed


def delete_user(user_id: str) -> int:
    """Delete every logged request of one account, for a deletion request."""
    conn = get_connection()
    with conn:
        removed = conn.execute("DELETE FROM request_log WHERE user_hash = ?", (hash_user(user_id),)).rowcount
    conn.close()
    return removed


def _day_ago() -> str:
    # A rolling 24 hours, like the other limits in src/usage.py, so no time zone decides when it resets.
    return (_now() - timedelta(days=1)).isoformat()


def requests_today(user_id: str) -> int:
    conn = get_connection()
    count = conn.execute(
        "SELECT COUNT(*) FROM request_log WHERE user_hash = ? AND created_at >= ?",
        (hash_user(user_id), _day_ago()),
    ).fetchone()[0]
    conn.close()
    return count


def cost_today() -> float:
    conn = get_connection()
    total = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM request_log WHERE created_at >= ?",
        (_day_ago(),),
    ).fetchone()[0]
    conn.close()
    return float(total)


if __name__ == "__main__":
    import sys

    from src import auth

    if len(sys.argv) != 3 or sys.argv[1] != "delete":
        raise SystemExit("Usage: python -m src.reqlog delete <username>")
    conn = auth.get_connection()
    row = conn.execute("SELECT id FROM users WHERE username = ?", (sys.argv[2],)).fetchone()
    conn.close()
    if row is None:
        raise SystemExit(f"No user named {sys.argv[2]}")
    print(f"Deleted {delete_user(row[0])} logged request(s) of {sys.argv[2]}.")
