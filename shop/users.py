"""Users: registration, scrypt password hashing, seller profiles."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets

import psycopg
from psycopg.errors import UniqueViolation

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_-]{3,32}$")
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1


class UserError(Exception):
    pass


def hash_password(password: str) -> str:
    if len(password) < 8:
        raise UserError("password must be at least 8 characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
        dklen=32,
    )
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}"
        f"${salt.hex()}${digest.hex()}"
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, hash_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(),
            salt=bytes.fromhex(salt_hex),
            n=int(n), r=int(r), p=int(p),
            dklen=len(bytes.fromhex(hash_hex)),
        )
        return hmac.compare_digest(digest, bytes.fromhex(hash_hex))
    except (ValueError, TypeError):
        return False


def register(
    conn: psycopg.Connection,
    username: str,
    password: str,
    *,
    is_seller: bool = False,
    is_moderator: bool = False,
) -> int:
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        raise UserError(
            "username must be 3-32 characters of a-z A-Z 0-9 _ -"
        )
    try:
        row = conn.execute(
            """
            INSERT INTO users (username, password_hash, is_seller, is_moderator)
            VALUES (%s, %s, %s, %s)
            RETURNING id
            """,
            (username, hash_password(password), is_seller, is_moderator),
        ).fetchone()
    except UniqueViolation:
        raise UserError("username is already taken")
    return row["id"]


def get(conn: psycopg.Connection, user_id: int) -> dict | None:
    return conn.execute(
        "SELECT * FROM users WHERE id = %s", (user_id,)
    ).fetchone()


def get_by_username(conn: psycopg.Connection, username: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM users WHERE username = %s", (username,)
    ).fetchone()


def become_seller(conn: psycopg.Connection, user_id: int, display_name: str) -> None:
    display_name = (display_name or "").strip()
    if not 3 <= len(display_name) <= 60:
        raise UserError("shop name must be 3-60 characters")
    try:
        conn.execute(
            "UPDATE users SET is_seller = TRUE WHERE id = %s", (user_id,)
        )
        conn.execute(
            "INSERT INTO seller_profiles (user_id, display_name) VALUES (%s, %s)",
            (user_id, display_name),
        )
    except UniqueViolation:
        raise UserError("that shop name is already taken")