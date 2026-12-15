"""Uploaded notes and their chunks, stored in Postgres."""

from src import db


def names(project_id: str) -> set[str]:
    with db.connect() as conn:
        rows = conn.execute("SELECT name FROM notes WHERE project_id = %s", (project_id,)).fetchall()
    return {r[0] for r in rows}


def chunk_counts(project_id: str) -> list[dict]:
    """[{"source": note name, "chunks": count}], by name. A note with no readable text is left out."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT notes.name, COUNT(*) FROM chunks JOIN notes ON notes.id = chunks.note_id"
            " WHERE chunks.project_id = %s GROUP BY notes.name",
            (project_id,),
        ).fetchall()
    return [{"source": name, "chunks": count} for name, count in sorted(rows)]


def delete(project_id: str, name: str) -> bool:
    """Remove a note with its chunks and vectors, in one transaction. False if there was none."""
    with db.connect() as conn:
        cursor = conn.execute("DELETE FROM notes WHERE project_id = %s AND name = %s", (project_id, name))
        return cursor.rowcount > 0
