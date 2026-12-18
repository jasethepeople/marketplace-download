"""Account lookups/creation for the fixed account types."""
from __future__ import annotations

import psycopg

# direction: which posting side increases the account's balance.
DIRECTIONS = {
    "platform_wallet": "debit",   # asset: coins actually held
    "escrow": "credit",           # funds held per order until resolution
    "buyer_held": "credit",       # buyer's site wallet balance
    "seller_pending": "credit",   # settled sales, not yet withdrawable
    "seller_available": "credit", # withdrawable sales
    "deposit": "credit",          # refundable seller deposit
    "fee": "credit",              # shop fee income
    "payout_clearing": "credit",  # payouts in flight on chain
}

USER_ACCOUNT_TYPES = ("buyer_held", "seller_pending", "seller_available", "deposit")
WITHDRAWABLE_SOURCES = ("buyer_held", "seller_available", "deposit")


class AccountError(Exception):
    pass


def get_or_create(
    conn: psycopg.Connection, type_: str, owner_user_id: int | None = None
) -> int:
    if type_ not in DIRECTIONS:
        raise AccountError(f"unknown account type {type_!r}")
    if owner_user_id is None:
        row = conn.execute(
            "SELECT id FROM accounts WHERE type = %s AND owner_user_id IS NULL",
            (type_,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM accounts WHERE type = %s AND owner_user_id = %s",
            (type_, owner_user_id),
        ).fetchone()
    if row is not None:
        return row["id"]
    if owner_user_id is None:
        arbiter = "ON CONFLICT (type) WHERE owner_user_id IS NULL DO NOTHING"
        row = conn.execute(
            f"""
            INSERT INTO accounts (type, owner_user_id, direction)
            VALUES (%s, NULL, %s) {arbiter}
            RETURNING id
            """,
            (type_, DIRECTIONS[type_]),
        ).fetchone()
    else:
        arbiter = (
            "ON CONFLICT (type, owner_user_id) "
            "WHERE owner_user_id IS NOT NULL DO NOTHING"
        )
        row = conn.execute(
            f"""
            INSERT INTO accounts (type, owner_user_id, direction)
            VALUES (%s, %s, %s) {arbiter}
            RETURNING id
            """,
            (type_, owner_user_id, DIRECTIONS[type_]),
        ).fetchone()
    if row is not None:
        return row["id"]
    if owner_user_id is None:
        row = conn.execute(
            "SELECT id FROM accounts WHERE type = %s AND owner_user_id IS NULL",
            (type_,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM accounts WHERE type = %s AND owner_user_id = %s",
            (type_, owner_user_id),
        ).fetchone()
    return row["id"]


def system(conn: psycopg.Connection, type_: str) -> int:
    return get_or_create(conn, type_, None)


def user(conn: psycopg.Connection, user_id: int, type_: str) -> int:
    if type_ not in USER_ACCOUNT_TYPES:
        raise AccountError(f"{type_} is not a per-user account type")
    return get_or_create(conn, type_, user_id)


def get(conn: psycopg.Connection, account_id: int) -> dict | None:
    return conn.execute(
        "SELECT * FROM accounts WHERE id = %s", (account_id,)
    ).fetchone()


def balances_for_user(conn: psycopg.Connection, user_id: int) -> dict[str, int]:
    from . import ledger

    for type_ in USER_ACCOUNT_TYPES:
        get_or_create(conn, type_, user_id)

    rows = conn.execute(
        """
        SELECT a.type,
               COALESCE(CASE a.direction WHEN 'debit'
                    THEN SUM(p.debit_cents) - SUM(p.credit_cents)
                    ELSE SUM(p.credit_cents) - SUM(p.debit_cents) END, 0) AS net
        FROM accounts a
        LEFT JOIN postings p ON p.account_id = a.id
        WHERE a.owner_user_id = %s AND a.type = ANY(%s)
        GROUP BY a.type, a.direction
        """,
        (user_id, list(USER_ACCOUNT_TYPES)),
    ).fetchall()
    return {row["type"]: row["net"] for row in rows}


def recent_activity(
    conn: psycopg.Connection, user_id: int, limit: int = 25
) -> list[dict]:
    return conn.execute(
        """
        SELECT p.id, p.transaction_id, t.txn_type, t.description, t.ref_type,
               t.ref_id, t.created_at, a.type AS account_type,
               p.debit_cents, p.credit_cents
        FROM postings p
        JOIN accounts a ON a.id = p.account_id
        JOIN transactions t ON t.id = p.transaction_id
        WHERE a.owner_user_id = %s
        ORDER BY p.transaction_id DESC, p.seq
        LIMIT %s
        """,
        (user_id, limit),
    ).fetchall()