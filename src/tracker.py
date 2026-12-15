"""Tracking of quiz answers and a spaced-repetition review schedule."""

from src import db

# Simplified SM-2: no manual quality rating, just correct/incorrect.
MIN_EASE_FACTOR = 1.3
DEFAULT_EASE_FACTOR = 2.5


def _next_schedule(repetitions: int, interval_days: float, ease_factor: float, correct: bool):
    if correct:
        repetitions += 1
        if repetitions == 1:
            interval_days = 1
        elif repetitions == 2:
            interval_days = 6
        else:
            interval_days = round(interval_days * ease_factor)
        ease_factor = min(3.0, ease_factor + 0.1)
    else:
        repetitions = 0
        interval_days = 1
        ease_factor = max(MIN_EASE_FACTOR, ease_factor - 0.2)
    return repetitions, interval_days, ease_factor


def record_answer(project_id: str, topic: str, correct: bool) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO answers (project_id, topic, correct) VALUES (%s, %s, %s)",
            (project_id, topic, bool(correct)),
        )

        # Make sure the row exists, then lock it, so two answers at once can't overwrite each other.
        conn.execute(
            "INSERT INTO schedule (project_id, topic, ease_factor) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (project_id, topic, DEFAULT_EASE_FACTOR),
        )
        row = conn.execute(
            "SELECT repetitions, interval_days, ease_factor FROM schedule"
            " WHERE project_id = %s AND topic = %s FOR UPDATE",
            (project_id, topic),
        ).fetchone()

        repetitions, interval_days, ease_factor = _next_schedule(*row, correct)

        conn.execute(
            """
            UPDATE schedule SET repetitions = %s, interval_days = %s, ease_factor = %s,
                next_review_at = now() + %s * interval '1 day'
            WHERE project_id = %s AND topic = %s
            """,
            (repetitions, interval_days, ease_factor, float(interval_days), project_id, topic),
        )


def _adjusted_wrong_rate(wrong: int, attempts: int) -> float:
    """Laplace (add-one) smoothed wrong rate.

    Raw wrong_rate treats a single miss (1/1 = 100%) as a stronger signal
    than 9 misses out of 10 (90%), even though the second has far more
    evidence behind it. Adding one hypothetical right and one hypothetical
    wrong answer before any real data pulls low-attempt topics toward 50%,
    so a topic needs more attempts behind it to rank as a top weak spot.
    wrong_rate itself is left untouched for display — only ranking uses this.
    """
    return (wrong + 1) / (attempts + 2)


def get_weak_topics(project_id: str, limit: int = 5) -> list[dict]:
    """Return topics ranked by adjusted_wrong_rate, worst first.

    Topics answered only once are included so a single miss on a new
    topic still surfaces, but the ranking discounts topics with few
    attempts so they don't outrank topics with more, worse, evidence.
    See _adjusted_wrong_rate for the smoothing this relies on.
    """
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT
                topic,
                COUNT(*) AS attempts,
                COUNT(*) FILTER (WHERE NOT correct) AS wrong,
                (COUNT(*) FILTER (WHERE NOT correct))::float8 / COUNT(*) AS wrong_rate
            FROM answers
            WHERE project_id = %s
            GROUP BY topic
            HAVING COUNT(*) FILTER (WHERE NOT correct) > 0
            """,
            (project_id,),
        ).fetchall()

    topics = [
        {
            "topic": r[0],
            "attempts": r[1],
            "wrong": r[2],
            "wrong_rate": r[3],
            "adjusted_wrong_rate": _adjusted_wrong_rate(r[2], r[1]),
        }
        for r in rows
    ]
    topics.sort(key=lambda t: (-t["adjusted_wrong_rate"], -t["attempts"], t["topic"]))
    return topics[:limit]


def get_due_topics(project_id: str) -> list[dict]:
    """Topics whose spaced-repetition schedule says they're due for review now."""
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT topic, to_char(next_review_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            FROM schedule
            WHERE project_id = %s AND next_review_at <= now()
            ORDER BY schedule.next_review_at ASC
            """,
            (project_id,),
        ).fetchall()

    return [{"topic": r[0], "next_review_at": r[1]} for r in rows]


def project_stats(project_id: str) -> dict:
    """Numbers for a project card: how much was practised, how well, and what's due."""
    with db.connect() as conn:
        attempts, correct = conn.execute(
            "SELECT COUNT(*), COUNT(*) FILTER (WHERE correct) FROM answers WHERE project_id = %s", (project_id,)
        ).fetchone()
        due = conn.execute(
            "SELECT COUNT(*) FROM schedule WHERE project_id = %s AND next_review_at <= now()",
            (project_id,),
        ).fetchone()[0]
    return {
        "attempts": attempts,
        "accuracy": correct / attempts if attempts else None,
        "due": due,
    }
