"""Buyer/seller disputes and moderator resolution."""
from __future__ import annotations

from datetime import timedelta

import psycopg

from . import accounts, ledger, orders, timebase
from .deposits import DepositError, forfeit as forfeit_deposit
from .ledger import Posting


class DisputeError(Exception):
    pass


def open(
    conn: psycopg.Connection,
    order_id: int,
    user_id: int,
    reason: str,
    now=None,
) -> int:
    """Open a dispute on an order. Only the buyer may open one, only while
    order money is still in escrow (before finalization)."""
    now = now or timebase.now()
    reason = (reason or "").strip()[:2000]
    if not reason:
        raise DisputeError("a dispute needs a reason")
    with conn.transaction():
        row = conn.execute(
            "SELECT buyer_id, status FROM orders WHERE id = %s", (order_id,)
        ).fetchone()
        if row is None:
            raise DisputeError("order not found")
        if row["buyer_id"] != user_id:
            raise DisputeError("only the buyer can open a dispute")
        if row["status"] not in ("paid", "shipped", "completed"):
            raise DisputeError(
                f"order in status {row['status']} cannot be disputed"
            )
        existing = conn.execute(
            "SELECT id FROM disputes WHERE order_id = %s", (order_id,)
        ).fetchone()
        if existing is not None:
            raise DisputeError("a dispute already exists for this order")
        dispute = conn.execute(
            """
            INSERT INTO disputes (order_id, opened_by, reason)
            VALUES (%s, %s, %s)
            RETURNING id
            """,
            (order_id, user_id, reason),
        ).fetchone()
        dispute_id = dispute["id"]
        linked = conn.execute(
            """
            UPDATE orders SET dispute_id = %s
            WHERE id = %s AND dispute_id IS NULL
            RETURNING id
            """,
            (dispute_id, order_id),
        ).fetchone()
        if linked is None:
            raise DisputeError("order already has a dispute")
    return dispute_id


def resolve(
    conn: psycopg.Connection,
    dispute_id: int,
    moderator_id: int,
    *,
    outcome: str,
    split_buyer_pct: int | None = None,
    penalty_from_deposit_cents: int = 0,
    note: str = "",
    now=None,
) -> None:
    """Moderator decision. Final. Outcomes:
    - release_seller: escrow -> seller_pending + fee
    - refund_buyer:   escrow -> buyer_held (stock restored)
    - split:          buyer_pct % of escrow -> buyer_held, rest -> seller
                      (fee charged on the seller share only)
    Optionally a penalty is taken from the seller's deposit and paid to the
    buyer's wallet.
    """
    now = now or timebase.now()
    note = (note or "").strip()[:2000]
    if outcome not in ("release_seller", "refund_buyer", "split"):
        raise DisputeError("unknown outcome")
    if outcome == "split":
        if not isinstance(split_buyer_pct, int) or not 0 <= split_buyer_pct <= 100:
            raise DisputeError("split must be 0-100 percent to the buyer")
    if not isinstance(penalty_from_deposit_cents, int) or penalty_from_deposit_cents < 0:
        raise DisputeError("penalty must be a non-negative integer")

    with conn.transaction():
        claimed = conn.execute(
            """
            UPDATE disputes
            SET status = 'resolved', resolution = %s, split_buyer_pct = %s,
                penalty_from_deposit_cents = %s, resolution_note = %s,
                resolved_by = %s, resolved_at = %s
            WHERE id = %s AND status = 'open'
            RETURNING id, order_id
            """,
            (outcome, split_buyer_pct, penalty_from_deposit_cents, note,
             moderator_id, now, dispute_id),
        ).fetchone()
        if claimed is None:
            raise DisputeError("dispute not found or already resolved")
        order_id = claimed["order_id"]

        order = conn.execute(
            "SELECT buyer_id, seller_id, total_cents, fee_bps, status "
            "FROM orders WHERE id = %s",
            (order_id,),
        ).fetchone()
        if order is None:
            raise DisputeError("order not found")
        if order["status"] not in ("paid", "shipped", "completed"):
            raise DisputeError("order money is no longer in escrow")
        total = order["total_cents"]
        fee_bps = order["fee_bps"]
        buyer_id = order["buyer_id"]
        seller_id = order["seller_id"]

        escrow = accounts.system(conn, "escrow")
        buyer_held = accounts.user(conn, buyer_id, "buyer_held")
        seller_pending = accounts.user(conn, seller_id, "seller_pending")
        fee = accounts.system(conn, "fee")

        if outcome == "release_seller":
            fee_cents = orders._fee_of(total, fee_bps)
            settle = ledger.post(
                conn,
                txn_type="dispute_settlement",
                description=(
                    f"dispute {dispute_id}: released to seller "
                    f"(order {order_id})"
                ),
                ref_type="dispute",
                ref_id=dispute_id,
                postings=[
                    Posting(escrow, debit_cents=total),
                    Posting(seller_pending, credit_cents=total - fee_cents),
                    Posting(fee, credit_cents=fee_cents),
                ],
            )
            conn.execute(
                """
                UPDATE orders SET status = 'finalized', finalized_at = %s,
                                  dispute_id = %s, settle_txn_id = %s,
                                  dispute_deadline = COALESCE(dispute_deadline, %s)
                WHERE id = %s
                """,
                (now, dispute_id, settle, now, order_id),
            )
        elif outcome == "refund_buyer":
            ledger.post(
                conn,
                txn_type="dispute_settlement",
                description=(
                    f"dispute {dispute_id}: refunded to buyer (order {order_id})"
                ),
                ref_type="dispute",
                ref_id=dispute_id,
                postings=[
                    Posting(escrow, debit_cents=total),
                    Posting(buyer_held, credit_cents=total),
                ],
            )
            conn.execute(
                """
                UPDATE orders SET status = 'refunded', refunded_at = %s,
                                  dispute_id = %s
                WHERE id = %s
                """,
                (now, dispute_id, order_id),
            )
            orders.restore_stock(conn, order_id)
        else:  # split
            buyer_share = total * split_buyer_pct // 100
            seller_share = total - buyer_share
            fee_cents = orders._fee_of(seller_share, fee_bps)
            settle = ledger.post(
                conn,
                txn_type="dispute_settlement",
                description=(
                    f"dispute {dispute_id}: {split_buyer_pct}% split "
                    f"(order {order_id})"
                ),
                ref_type="dispute",
                ref_id=dispute_id,
                postings=[
                    Posting(escrow, debit_cents=total),
                    Posting(buyer_held, credit_cents=buyer_share),
                    Posting(seller_pending, credit_cents=seller_share - fee_cents),
                    Posting(fee, credit_cents=fee_cents),
                ],
            )
            conn.execute(
                """
                UPDATE orders SET status = 'finalized', finalized_at = %s,
                                  dispute_id = %s, settle_txn_id = %s
                WHERE id = %s
                """,
                (now, dispute_id, settle, order_id),
            )

        if penalty_from_deposit_cents > 0:
            try:
                forfeit_deposit(
                    conn,
                    seller_id=seller_id,
                    to_user_id=buyer_id,
                    amount_cents=penalty_from_deposit_cents,
                    ref_type="dispute",
                    ref_id=dispute_id,
                    description=(
                        f"dispute {dispute_id}: penalty taken from seller deposit"
                    ),
                )
            except DepositError as exc:
                raise DisputeError(str(exc))


def get(conn: psycopg.Connection, dispute_id: int) -> dict | None:
    return conn.execute(
        "SELECT * FROM disputes WHERE id = %s", (dispute_id,)
    ).fetchone()


def list_open(conn: psycopg.Connection) -> list[dict]:
    return conn.execute(
        """
        SELECT d.*, o.total_cents, o.status AS order_status,
               buyer.username AS buyer_name,
               seller.username AS seller_name
        FROM disputes d
        JOIN orders o ON o.id = d.order_id
        JOIN users buyer ON buyer.id = o.buyer_id
        JOIN users seller ON seller.id = o.seller_id
        WHERE d.status = 'open'
        ORDER BY d.created_at
        """
    ).fetchall()


def list_resolved(conn: psycopg.Connection, limit: int = 25) -> list[dict]:
    return conn.execute(
        """
        SELECT d.*, o.total_cents
        FROM disputes d
        JOIN orders o ON o.id = d.order_id
        WHERE d.status = 'resolved'
        ORDER BY d.resolved_at DESC NULLS LAST
        LIMIT %s
        """,
        (limit,),
    ).fetchall()
