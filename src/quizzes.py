"""Answers picked on quiz cards. One answer per quiz, so a card can't be re-rolled."""

from src import db


def save_answer(quiz_id: str, project_id: str, choice: int, correct: bool) -> bool:
    """Store the answer. Returns False if this quiz was already answered."""
    with db.connect() as conn:
        cursor = conn.execute(
            "INSERT INTO quiz_answers (quiz_id, project_id, choice, correct) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (quiz_id) DO NOTHING",
            (quiz_id, project_id, choice, bool(correct)),
        )
        return cursor.rowcount == 1


def answers_for(quiz_ids: list[str]) -> dict[str, dict]:
    if not quiz_ids:
        return {}
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT quiz_id, choice, correct FROM quiz_answers WHERE quiz_id = ANY(%s)", (list(quiz_ids),)
        ).fetchall()
    return {r[0]: {"choice": r[1], "correct": r[2]} for r in rows}
