"""Cookie-token sessions with a per-session CSRF token."""
from __future__ import annotations

import secrets
from datetime import timedelta

import psycopg

from . import timebase, users


class AuthError(Exception):
    pass


def login(
    conn: psycopg.Connection, username: str, password: str, ttl_hours: int = 720
) -> dict | None:
    user = users.get_by_username(conn, username or "")
    if user is None or not users.verify_password(password or "", user["password_hash"]):
        return None
    now = timebase.now()
    session = conn.execute(
        """
        INSERT INTO sessions (token, user_id, csrf_token, expires_at)
        VALUES (%s, %s, %s, %s)
        RETURNING token, csrf_token, expires_at
        """,
        (
            secrets.token_urlsafe(32),
            user["id"],
            secrets.token_urlsafe(16),
            now + timedelta(hours=ttl_hours),
        ),
    ).fetchone()
    session["user"] = user
    return session


def user_for_token(conn: psycopg.Connection, token: str) -> dict | None:
    if not token:
        return None
    row = conn.execute(
        """
        SELECT u.*, s.csrf_token, s.expires_at AS session_expires_at
        FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.token = %s
        """,
        (token,),
    ).fetchone()
    if row is None or row["session_expires_at"] <= timebase.now():
        return None
    return {"user": row, "csrf_token": row["csrf_token"]}


def logout(conn: psycopg.Connection, token: str) -> None:
    if token:
        conn.execute("DELETE FROM sessions WHERE token = %s", (token,))