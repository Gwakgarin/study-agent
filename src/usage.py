"""Per-user chat counter, so one account can't use up the shared OpenAI budget."""

import hashlib

from src import db


def _hash_ip(ip: str) -> str:
    # Only needed for counting, so the address itself is never stored.
    return hashlib.sha256(ip.encode()).hexdigest()


def guests_today(ip: str) -> int:
    with db.connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM guest_starts WHERE ip_hash = %s AND started_at > now() - interval '1 day'",
            (_hash_ip(ip),),
        ).fetchone()[0]


def record_guest(ip: str) -> None:
    with db.connect() as conn:
        conn.execute("INSERT INTO guest_starts (ip_hash) VALUES (%s)", (_hash_ip(ip),))
        conn.execute("DELETE FROM guest_starts WHERE started_at < now() - interval '1 day'")


def chats_in_last_hour(user_id: str) -> int:
    with db.connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM chat_usage WHERE user_id = %s AND used_at > now() - interval '1 hour'",
            (user_id,),
        ).fetchone()[0]


def record_chat(user_id: str) -> None:
    with db.connect() as conn:
        conn.execute("INSERT INTO chat_usage (user_id) VALUES (%s)", (user_id,))
        # Rows older than a day can never count again.
        conn.execute("DELETE FROM chat_usage WHERE used_at < now() - interval '1 day'")
