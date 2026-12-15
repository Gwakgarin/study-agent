"""Persistence for chat session history, so restarts don't lose in-progress chats."""

import json

from src import db


def save_session(session_id: str, project_id: str, messages: list[dict]) -> None:
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO sessions (session_id, project_id, messages, updated_at)
            VALUES (%s, %s, %s, now())
            ON CONFLICT (session_id) DO UPDATE SET
                project_id = excluded.project_id,
                messages = excluded.messages,
                updated_at = excluded.updated_at
            """,
            (session_id, project_id, json.dumps(messages, ensure_ascii=False)),
        )


def get_project_id(session_id: str) -> str | None:
    with db.connect() as conn:
        row = conn.execute("SELECT project_id FROM sessions WHERE session_id = %s", (session_id,)).fetchone()
    return row[0] if row else None


def load_session(session_id: str) -> list[dict] | None:
    with db.connect() as conn:
        row = conn.execute("SELECT messages FROM sessions WHERE session_id = %s", (session_id,)).fetchone()
    return None if row is None else json.loads(row[0])


def delete_session(session_id: str) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE session_id = %s", (session_id,))
