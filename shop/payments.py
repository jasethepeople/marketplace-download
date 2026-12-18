"""Inbound crypto payments (site wallet funding and seller deposits).

A payment row records the expected atomic amount at the current rate. The
ledger move happens once, at confirmation: platform_wallet (asset) up,
target account up. Confirmation is claimed with a guarded UPDATE so the web
poller and tick cannot double-post.
"""
from __future__ import annotations

from datetime import timedelta

import psycopg

from . import accounts, ledger, rates, timebase
from .adapters import AdapterError, AdapterRegistry
from .ledger import Posting


class PaymentError(Exception):
    pass


def create(
    conn: psycopg.Connection,
    *,
    user_id: int,
    target_type: str,
    currency: str,
    usd_cents: int,
    adapters: AdapterRegistry,
    ttl_hours: int,
    now=None,
) -> int:
    now = now or timebase.now()
    if target_type not in ("buyer_held", "deposit"):
        raise PaymentError(f"unsupported payment target {target_type!r}")
    if not isinstance(usd_cents, int) or usd_cents <= 0:
        raise PaymentError("amount must be a positive number of cents")
    try:
        adapter = adapters.for_currency(currency)
    except AdapterError as exc:
        raise PaymentError(str(exc))
    rate = rates.require(conn, currency)
    atomic = rates.usd_to_atomic(usd_cents, rate, adapter.atomic_per_unit)
    if atomic <= 0:
        raise PaymentError("amount too small for this currency")
    if target_type == "deposit":
        # For deposit funding, the payment owner IS the seller receiving it,
        # but target_type 'deposit' is a per-user account type, so user() is
        # correct; keep explicit for clarity and future targets.
        target_account = accounts.user(conn, user_id, target_type)
    else:
        target_account = accounts.user(conn, user_id, target_type)
    request = adapter.create_request(
        atomic_amount=atomic, label=f"{target_type}:{user_id}"
    )
    row = conn.execute(
        """
        INSERT INTO payments (user_id, target_type, target_account_id, currency,
                              usd_cents, atomic_amount, address, external_ref,
                              adapter, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            user_id, target_type, target_account, currency, usd_cents, atomic,
            request.address, request.external_ref, adapter.currency,
            now + timedelta(hours=ttl_hours),
        ),
    ).fetchone()
    return row["id"]


def poll(
    conn: psycopg.Connection, payment_id: int, *, adapters: AdapterRegistry, now=None
) -> dict:
    """Check one payment; confirms and posts the ledger move when settled."""
    now = now or timebase.now()
    payment = get(conn, payment_id)
    if payment is None:
        raise PaymentError("payment not found")
    if payment["status"] == "pending" and now >= payment["expires_at"]:
        conn.execute(
            "UPDATE payments SET status = 'expired' "
            "WHERE id = %s AND status = 'pending'",
            (payment_id,),
        )
        payment = get(conn, payment_id)
    if payment["status"] != "pending":
        return payment

    adapter = adapters.for_currency(payment["currency"])
    poll_result = adapter.poll(
        payment["external_ref"], payment["address"], payment["atomic_amount"]
    )
    if not poll_result.confirmed:
        return get(conn, payment_id)

    claimed = conn.execute(
        """
        UPDATE payments SET status = 'confirmed', confirmed_at = %s, txid = %s
        WHERE id = %s AND status = 'pending'
        RETURNING id, usd_cents, target_account_id
        """,
        (now, poll_result.txid, payment_id),
    ).fetchone()
    if claimed is None:
        return get(conn, payment_id)  # someone else confirmed it first
    txn_id = ledger.post(
        conn,
        txn_type="payment_received",
        description=(
            f"{payment['currency']} deposit of {payment['usd_cents']} cents "
            f"to {payment['target_type']}"
        ),
        ref_type="payment",
        ref_id=payment_id,
        postings=[
            Posting(accounts.system(conn, "platform_wallet"), debit_cents=claimed["usd_cents"]),
            Posting(claimed["target_account_id"], credit_cents=claimed["usd_cents"]),
        ],
    )
    conn.execute(
        "UPDATE payments SET confirm_txn_id = %s WHERE id = %s",
        (txn_id, payment_id),
    )
    return get(conn, payment_id)


def get(conn: psycopg.Connection, payment_id: int) -> dict | None:
    return conn.execute(
        "SELECT * FROM payments WHERE id = %s", (payment_id,)
    ).fetchone()


def list_for_user(conn: psycopg.Connection, user_id: int) -> list[dict]:
    return conn.execute(
        "SELECT * FROM payments WHERE user_id = %s ORDER BY created_at DESC LIMIT 50",
        (user_id,),
    ).fetchall()


def expire_stale(conn: psycopg.Connection, now=None) -> int:
    now = now or timebase.now()
    row = conn.execute(
        """
        WITH expired AS (
            UPDATE payments SET status = 'expired'
            WHERE status = 'pending' AND expires_at <= %s
            RETURNING id
        )
        SELECT COUNT(*) AS n FROM expired
        """,
        (now,),
    ).fetchone()
    return row["n"]