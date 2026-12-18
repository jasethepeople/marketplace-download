"""Outbound crypto payouts.

request: source account −, payout_clearing +, then adapter.send(). On send
failure the payout is reversed (payout_clearing −, source +) and marked
failed. On success the payout is 'sent' and later settled (payout_clearing
−, platform_wallet −) by poll_pending/tick — except Lightning, which
settles synchronously at send time.
"""
from __future__ import annotations

import psycopg

from . import accounts, ledger, rates, timebase
from .adapters import AdapterError, AdapterRegistry
from .crypto.base import CryptoAdapter
from .ledger import Posting


class PayoutError(Exception):
    pass


WITHDRAWABLE_SOURCES = ("buyer_held", "seller_available", "deposit", "fee")


def _atomic_for(adapter: CryptoAdapter, conn: psycopg.Connection, currency: str,
                usd_cents: int) -> int:
    rate = rates.require(conn, currency)
    atomic = rates.usd_to_atomic(
        usd_cents, rate, adapter.atomic_per_unit, rounding="down"
    )
    if atomic <= 0:
        raise PayoutError("amount is too small for this currency")
    return atomic


def request(
    conn: psycopg.Connection,
    *,
    user_id: int,
    source_type: str,
    usd_cents: int,
    currency: str,
    destination: str,
    adapters: AdapterRegistry,
    now=None,
    moderator: bool = False,
) -> dict:
    now = now or timebase.now()
    if source_type not in WITHDRAWABLE_SOURCES:
        raise PayoutError(f"cannot withdraw from {source_type}")
    if source_type == "fee" and not moderator:
        raise PayoutError("only a moderator can withdraw fee income")
    if not isinstance(usd_cents, int) or usd_cents <= 0:
        raise PayoutError("amount must be a positive number of cents")
    try:
        adapter = adapters.for_currency(currency)
    except AdapterError as exc:
        raise PayoutError(str(exc))
    if not adapter.validate_destination(destination or ""):
        raise PayoutError(f"invalid {currency} destination address")
    try:
        atomic = _atomic_for(adapter, conn, currency, usd_cents)
    except rates.RateError as exc:
        raise PayoutError(str(exc))

    if source_type == "fee":
        source_account = accounts.system(conn, "fee")
    else:
        source_account = accounts.user(conn, user_id, source_type)
    clearing = accounts.system(conn, "payout_clearing")

    payout = conn.execute(
        """
        INSERT INTO payouts (user_id, source_account_id, currency, usd_cents,
                             atomic_amount, destination, adapter)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (user_id, source_account, currency, usd_cents, atomic, destination,
         adapter.currency),
    ).fetchone()
    payout_id = payout["id"]
    try:
        ledger.post(
            conn,
            txn_type="payout_requested",
            description=(
                f"payout {payout_id}: {usd_cents} cents from {source_type} "
                f"in {currency}"
            ),
            ref_type="payout",
            ref_id=payout_id,
            postings=[
                Posting(source_account, debit_cents=usd_cents),
                Posting(clearing, credit_cents=usd_cents),
            ],
        )
    except ledger.InsufficientFundsError:
        conn.execute(
            "UPDATE payouts SET status = 'failed', error = %s WHERE id = %s",
            ("insufficient balance", payout_id),
        )
        raise PayoutError("insufficient balance")
    except ledger.LedgerError as exc:
        conn.execute(
            "UPDATE payouts SET status = 'failed', error = %s WHERE id = %s",
            (str(exc), payout_id),
        )
        raise PayoutError(str(exc))

    conn.execute(
        "UPDATE payouts SET request_txn_id = ("
        "  SELECT ref_id FROM transactions WHERE id = ("
        "    SELECT MAX(id) FROM transactions WHERE txn_type = 'payout_requested'"
        "  )) WHERE id = %s AND request_txn_id IS NULL",
        (payout_id,),
    )

    try:
        result = adapter.send(destination, atomic)
    except AdapterError as exc:
        _reverse(conn, payout_id, source_account, clearing, usd_cents, str(exc))
        raise PayoutError(f"send failed: {exc}")

    conn.execute(
        "UPDATE payouts SET status = 'sent', txid = %s WHERE id = %s",
        (result.txid, payout_id),
    )
    if result.confirmed:
        _settle(conn, payout_id)
    return get(conn, payout_id)


def _reverse(conn, payout_id, source_account, clearing, usd_cents, error) -> None:
    with conn.transaction():
        conn.execute(
            "UPDATE payouts SET status = 'failed', error = %s WHERE id = %s "
            "AND status IN ('requested', 'sent')",
            (error, payout_id),
        )
        ledger.post(
            conn,
            txn_type="payout_reversed",
            description=f"payout {payout_id}: send failed, funds returned",
            ref_type="payout",
            ref_id=payout_id,
            postings=[
                Posting(clearing, debit_cents=usd_cents),
                Posting(source_account, credit_cents=usd_cents),
            ],
        )


def _settle(conn: psycopg.Connection, payout_id: int) -> None:
    with conn.transaction():
        claimed = conn.execute(
            """
            UPDATE payouts SET status = 'confirmed', confirmed_at = %s
            WHERE id = %s AND status = 'sent'
            RETURNING usd_cents
            """,
            (timebase.now(), payout_id),
        ).fetchone()
        if claimed is None:
            return
        txn_id = ledger.post(
            conn,
            txn_type="payout_settled",
            description=f"payout {payout_id}: settled on chain",
            ref_type="payout",
            ref_id=payout_id,
            postings=[
                Posting(accounts.system(conn, "payout_clearing"),
                        debit_cents=claimed["usd_cents"]),
                Posting(accounts.system(conn, "platform_wallet"),
                        credit_cents=claimed["usd_cents"]),
            ],
        )
        conn.execute(
            "UPDATE payouts SET settle_txn_id = %s WHERE id = %s",
            (txn_id, payout_id),
        )


def poll_pending(conn: psycopg.Connection, *, adapters: AdapterRegistry, now=None) -> int:
    """Settle 'sent' payouts whose on-chain transaction has confirmed."""
    now = now or timebase.now()
    settled = 0
    rows = conn.execute(
        "SELECT id, currency, txid FROM payouts WHERE status = 'sent'"
    ).fetchall()
    for row in rows:
        try:
            adapter = adapters.for_currency(row["currency"])
            if adapter.poll_send(row["txid"]):
                _settle(conn, row["id"])
                settled += 1
        except AdapterError:
            continue  # daemon unreachable; try again next tick
    return settled


def move_pending_to_available(
    conn: psycopg.Connection, seller_id: int, amount_cents: int
) -> None:
    if not isinstance(amount_cents, int) or amount_cents <= 0:
        raise PayoutError("amount must be a positive number of cents")
    pending = accounts.user(conn, seller_id, "seller_pending")
    available = accounts.user(conn, seller_id, "seller_available")
    try:
        ledger.post(
            conn,
            txn_type="pending_to_available",
            description=f"seller {seller_id}: funds made withdrawable",
            ref_type="user",
            ref_id=seller_id,
            postings=[
                Posting(pending, debit_cents=amount_cents),
                Posting(available, credit_cents=amount_cents),
            ],
        )
    except ledger.InsufficientFundsError:
        raise PayoutError("insufficient pending balance")


def get(conn: psycopg.Connection, payout_id: int) -> dict | None:
    return conn.execute(
        "SELECT * FROM payouts WHERE id = %s", (payout_id,)
    ).fetchone()


def list_for_user(conn: psycopg.Connection, user_id: int) -> list[dict]:
    return conn.execute(
        "SELECT * FROM payouts WHERE user_id = %s ORDER BY created_at DESC LIMIT 50",
        (user_id,),
    ).fetchall()