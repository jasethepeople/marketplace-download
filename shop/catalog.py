"""Product listings. Creating/reactivating requires a seller deposit."""
from __future__ import annotations

import psycopg

from . import deposits

MAX_TITLE = 140
MAX_DESCRIPTION = 4000


class CatalogError(Exception):
    pass


def create_product(
    conn: psycopg.Connection,
    seller_id: int,
    title: str,
    description: str,
    price_cents: int,
    stock: int,
    *,
    deposit_min_cents: int,
) -> int:
    title = (title or "").strip()
    description = (description or "").strip()
    if not 1 <= len(title) <= MAX_TITLE:
        raise CatalogError("title must be 1-140 characters")
    if len(description) > MAX_DESCRIPTION:
        raise CatalogError("description too long (max 4000)")
    if not isinstance(price_cents, int) or price_cents <= 0:
        raise CatalogError("price must be a positive number of cents")
    if not isinstance(stock, int) or stock < 0:
        raise CatalogError("stock must be a non-negative integer")
    try:
        deposits.ensure_min(conn, seller_id, deposit_min_cents)
    except deposits.DepositError as exc:
        raise CatalogError(str(exc))
    row = conn.execute(
        """
        INSERT INTO products (seller_id, title, description, price_cents, stock)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
        """,
        (seller_id, title, description, price_cents, stock),
    ).fetchone()
    return row["id"]


def set_active(
    conn: psycopg.Connection,
    seller_id: int,
    product_id: int,
    active: bool,
    *,
    deposit_min_cents: int,
) -> None:
    if active:
        try:
            deposits.ensure_min(conn, seller_id, deposit_min_cents)
        except deposits.DepositError as exc:
            raise CatalogError(str(exc))
    row = conn.execute(
        "UPDATE products SET active = %s WHERE id = %s AND seller_id = %s "
        "RETURNING id",
        (active, product_id, seller_id),
    ).fetchone()
    if row is None:
        raise CatalogError("product not found")


def get(conn: psycopg.Connection, product_id: int) -> dict | None:
    return conn.execute(
        """
        SELECT p.id, p.seller_id, p.title, p.description, p.price_cents,
               p.stock, p.active, p.created_at, s.display_name AS seller_name
        FROM products p
        LEFT JOIN seller_profiles s ON s.user_id = p.seller_id
        WHERE p.id = %s
        """,
        (product_id,),
    ).fetchone()


def list_active(conn: psycopg.Connection) -> list[dict]:
    return conn.execute(
        """
        SELECT p.id, p.seller_id, p.title, p.price_cents, p.stock,
               s.display_name AS seller_name
        FROM products p
        JOIN seller_profiles s ON s.user_id = p.seller_id
        WHERE p.active
        ORDER BY p.created_at DESC
        LIMIT 200
        """
    ).fetchall()


def list_by_seller(conn: psycopg.Connection, seller_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT id, title, price_cents, stock, active, created_at
        FROM products WHERE seller_id = %s
        ORDER BY created_at DESC
        """,
        (seller_id,),
    ).fetchall()