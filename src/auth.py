"""User accounts and login sessions, stored next to the rest of the app data.

Passwords are hashed with scrypt (stdlib, salted per user). Login tokens live only in the
browser cookie; the database keeps their SHA-256 so a leaked DB file can't be replayed.
"""

import hashlib
import hmac
import re
import secrets
import uuid

from psycopg import errors

from src import db

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{3,20}$")
MIN_PASSWORD_LENGTH = 8
SESSION_DAYS = 30
GUEST_PREFIX = "guest_"

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1


class SignupError(ValueError):
    """Signup input was rejected; the message is safe to show to the user."""


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex), n=int(n), r=int(r), p=int(p)
        )
    except ValueError:
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def _check_signup(username: str, password: str) -> None:
    if not USERNAME_PATTERN.match(username):
        raise SignupError("아이디는 영문, 숫자, 밑줄(_)로 3~20자여야 해요.")
    if username.lower().startswith(GUEST_PREFIX):
        raise SignupError(f"{GUEST_PREFIX}로 시작하는 아이디는 쓸 수 없어요.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SignupError(f"비밀번호는 {MIN_PASSWORD_LENGTH}자 이상이어야 해요.")


def create_user(username: str, password: str) -> dict:
    _check_signup(username, password)

    user_id = str(uuid.uuid4())
    password_hash = hash_password(password)
    try:
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash) VALUES (%s, %s, %s)",
                (user_id, username, password_hash),
            )
    except errors.UniqueViolation as exc:
        raise SignupError("이미 사용 중인 아이디예요.") from exc
    return {"id": user_id, "username": username, "is_guest": False}


def create_guest() -> dict:
    """An account with no password, so someone can try the app before signing up."""
    user_id = str(uuid.uuid4())
    username = GUEST_PREFIX + secrets.token_hex(4)
    with db.connect() as conn:
        # "!" never matches a scrypt hash, so nobody can log in to a guest with a password.
        conn.execute(
            "INSERT INTO users (id, username, password_hash, is_guest) VALUES (%s, %s, '!', TRUE)",
            (user_id, username),
        )
    return {"id": user_id, "username": username, "is_guest": True}


def upgrade_guest(user_id: str, username: str, password: str) -> dict:
    """Give a guest a username and password; their subjects and review history stay as they are."""
    _check_signup(username, password)
    password_hash = hash_password(password)
    try:
        with db.connect() as conn:
            cur = conn.execute(
                "UPDATE users SET username = %s, password_hash = %s, is_guest = FALSE WHERE id = %s AND is_guest",
                (username, password_hash, user_id),
            )
    except errors.UniqueViolation as exc:
        raise SignupError("이미 사용 중인 아이디예요.") from exc
    if cur.rowcount == 0:
        raise SignupError("이미 저장된 계정이에요.")
    return {"id": user_id, "username": username, "is_guest": False}


def authenticate(username: str, password: str) -> dict | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id, username, password_hash FROM users WHERE lower(username) = lower(%s)", (username,)
        ).fetchone()
    if row is None:
        # Hash anyway so an unknown username takes as long as a wrong password.
        hash_password(password)
        return None
    if not verify_password(password, row[2]):
        return None
    return {"id": row[0], "username": row[1], "is_guest": False}


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_login(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO logins (token_hash, user_id, expires_at) VALUES (%s, %s, now() + %s * interval '1 day')",
            (_token_hash(token), user_id, SESSION_DAYS),
        )
    return token


def user_for_token(token: str | None) -> dict | None:
    if not token:
        return None
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT users.id, users.username, users.is_guest
            FROM logins JOIN users ON users.id = logins.user_id
            WHERE logins.token_hash = %s AND logins.expires_at > now()
            """,
            (_token_hash(token),),
        ).fetchone()
    return {"id": row[0], "username": row[1], "is_guest": row[2]} if row else None


def delete_login(token: str | None) -> None:
    if not token:
        return
    with db.connect() as conn:
        conn.execute("DELETE FROM logins WHERE token_hash = %s", (_token_hash(token),))


def find_user_id(username: str) -> str | None:
    with db.connect() as conn:
        row = conn.execute("SELECT id FROM users WHERE lower(username) = lower(%s)", (username,)).fetchone()
    return row[0] if row else None


if __name__ == "__main__":
    import sys

    from src.projects import claim_unowned_projects

    if len(sys.argv) != 3 or sys.argv[1] != "claim":
        raise SystemExit("Usage: python -m src.auth claim <username>")
    found = find_user_id(sys.argv[2])
    if found is None:
        raise SystemExit(f"No user named {sys.argv[2]}")
    print(f"Moved {claim_unowned_projects(found)} project(s) to {sys.argv[2]}.")
