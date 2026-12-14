"""Projects (subjects): each belongs to one user and owns its own notes."""

import uuid

from src import db

_COLUMNS = "id, name, to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'), user_id"


def _to_dict(row) -> dict:
    return {"id": row[0], "name": row[1], "created_at": row[2], "user_id": row[3]}


def create_project(name: str, user_id: str) -> dict:
    with db.connect() as conn:
        row = conn.execute(
            f"INSERT INTO projects (id, name, user_id) VALUES (%s, %s, %s) RETURNING {_COLUMNS}",
            (str(uuid.uuid4()), name, user_id),
        ).fetchone()
    return _to_dict(row)


def list_projects(user_id: str) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM projects WHERE user_id = %s ORDER BY projects.created_at ASC",
            (user_id,),
        ).fetchall()
    return [_to_dict(r) for r in rows]


def get_project(project_id: str) -> dict | None:
    with db.connect() as conn:
        row = conn.execute(f"SELECT {_COLUMNS} FROM projects WHERE id = %s", (project_id,)).fetchone()
    return _to_dict(row) if row else None


def claim_unowned_projects(user_id: str) -> int:
    """Give projects created before accounts existed to one user. Returns how many moved."""
    with db.connect() as conn:
        return conn.execute("UPDATE projects SET user_id = %s WHERE user_id IS NULL", (user_id,)).rowcount
