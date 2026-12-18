"""Seller deposits: required before listing, refundable, forfeitable."""
from __future__ import annotations

import psycopg

from . import accounts, ledger
from .ledger import Posting


class DepositError(Exception):
    pass


def balance(conn: psycopg.Connection, seller_id: int) -> int:
    return ledger.balance(conn, accounts.user(conn, seller_id, "deposit"))


def ensure_min(conn: psycopg.Connection, seller_id: int, min_cents: int) -> None:
    have = balance(conn, seller_id)
    if have < min_cents:
        raise DepositError(
            f"seller deposit below minimum: {have} < {min_cents} cents"
        )


def forfeit(
    conn: psycopg.Connection,
    *,
    seller_id: int,
    to_user_id: int,
    amount_cents: int,
    ref_type: str,
    ref_id: int,
    description: str = "",
) -> None:
    """Move part of a seller's deposit to a buyer's wallet (penalty)."""
    if not isinstance(amount_cents, int) or amount_cents <= 0:
        raise DepositError("penalty must be a positive number of cents")
    deposit = accounts.user(conn, seller_id, "deposit")
    buyer_held = accounts.user(conn, to_user_id, "buyer_held")
    try:
        ledger.post(
            conn,
            txn_type="deposit_forfeit",
            description=description or f"deposit forfeited from seller {seller_id}",
            ref_type=ref_type,
            ref_id=ref_id,
            postings=[
                Posting(deposit, debit_cents=amount_cents),
                Posting(buyer_held, credit_cents=amount_cents),
            ],
        )
    except ledger.InsufficientFundsError:
        raise DepositError("seller deposit cannot cover that amount")


def has_active_listings(conn: psycopg.Connection, seller_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 AS x FROM products WHERE seller_id = %s AND active LIMIT 1",
        (seller_id,),
    ).fetchone()
    return row is not None


def has_open_orders(conn: psycopg.Connection, seller_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 AS x FROM orders WHERE seller_id = %s "
        "AND status IN ('paid', 'shipped', 'completed') LIMIT 1",
        (seller_id,),
    ).fetchone()
    return row is not None


def can_refund(conn: psycopg.Connection, seller_id: int) -> bool:
    """A deposit is refundable once no active listings or open orders remain."""
    return not has_active_listings(conn, seller_id) and not has_open_orders(
        conn, seller_id
    )
