"""Database connections and the SQL migration runner."""
from __future__ import annotations

import pathlib

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from .config import Settings

MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parent / "migrations"


def connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, autocommit=True, row_factory=dict_row)


_pool = None


def get_pool(dsn: str):
    global _pool
    if _pool is None:
        from psycopg_pool import ConnectionPool

        _pool = ConnectionPool(
            dsn,
            min_size=1,
            max_size=8,
            open=True,
            kwargs={"autocommit": True, "row_factory": dict_row},
        )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def ensure_database(dsn: str, admin_dsn: str) -> None:
    """Create the role and the database if they do not exist."""
    parts = psycopg.conninfo.conninfo_to_dict(dsn)
    dbname = parts.get("dbname", "marketplace")
    role = parts.get("user", "market")
    password = parts.get("password", "")
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        exists = admin.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
        ).fetchone()
        if exists is None:
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}")
                .format(sql.Identifier(role), sql.Literal(password))
            )
        else:
            admin.execute(
                sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}")
                .format(sql.Identifier(role), sql.Literal(password))
            )
        exists = admin.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)
        ).fetchone()
        if exists is None:
            admin.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}")
                .format(sql.Identifier(dbname), sql.Identifier(role))
            )


def migrate(conn: psycopg.Connection) -> list[str]:
    """Apply unapplied *.sql migrations in filename order."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
    )
    applied = {
        r["name"]
        for r in conn.execute("SELECT name FROM schema_migrations").fetchall()
    }
    done = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if path.name in applied:
            continue
        with conn.transaction():
            conn.execute(path.read_text())
            conn.execute(
                "INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,)
            )
        done.append(path.name)
    return done