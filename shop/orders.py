"""Order lifecycle.

paid → shipped → completed → finalized, with refunds/cancels side branch:

  place      buyer_held − total, escrow + total            (status: paid)
  cancel     escrow − total, buyer_held + total            (status: refunded)
  finalize   escrow − total, seller_pending + total−fee,
             fee + fee                                     (status: finalized)

All transitions use guarded UPDATE ... WHERE status = ... claims inside a
transaction, so concurrent transitions cannot double-apply; the ledger's
own guards are the backstop.
"""
from __future__ import annotations

from datetime import timedelta

import psycopg

from . import accounts, ledger, timebase
from .ledger import Posting


class OrderError(Exception):
    pass


def place(
    conn: psycopg.Connection,
    *,
    buyer_id: int,
    product_id: int,
    qty: int,
    fee_bps: int,
    now=None,
) -> int:
    now = now or timebase.now()
    if not isinstance(qty, int) or qty <= 0:
        raise OrderError("quantity must be a positive integer")
    with conn.transaction():
        claimed = conn.execute(
            """
            UPDATE products SET stock = stock - %s
            WHERE id = %s AND active AND stock >= %s AND seller_id <> %s
            RETURNING id, seller_id, price_cents
            """,
            (qty, product_id, qty, buyer_id),
        ).fetchone()
        if claimed is None:
            raise OrderError("product unavailable or out of stock")
        product_id, seller_id, price_cents = (
            claimed["id"], claimed["seller_id"], claimed["price_cents"]
        )
        total = price_cents * qty

        buyer_held = accounts.user(conn, buyer_id, "buyer_held")
        escrow = accounts.system(conn, "escrow")
        if ledger.balance(conn, buyer_held) < total:
            raise OrderError(
                f"insufficient wallet balance ({total} cents needed)"
            )

        order = conn.execute(
            """
            INSERT INTO orders (buyer_id, seller_id, status, total_cents, fee_bps)
            VALUES (%s, %s, 'paid', %s, %s)
            RETURNING id
            """,
            (buyer_id, seller_id, total, fee_bps),
        ).fetchone()
        order_id = order["id"]
        conn.execute(
            "INSERT INTO order_items (order_id, product_id, qty, unit_price_cents) "
            "VALUES (%s, %s, %s, %s)",
            (order_id, product_id, qty, price_cents),
        )
        try:
            txn_id = ledger.post(
                conn,
                txn_type="order_escrow",
                description=f"order {order_id}: funds held until delivery",
                ref_type="order",
                ref_id=order_id,
                postings=[
                    Posting(buyer_held, debit_cents=total),
                    Posting(escrow, credit_cents=total),
                ],
            )
        except ledger.InsufficientFundsError:
            raise OrderError("insufficient wallet balance")
        conn.execute(
            "UPDATE orders SET escrow_txn_id = %s WHERE id = %s",
            (txn_id, order_id),
        )
    return order_id


def mark_shipped(
    conn: psycopg.Connection, order_id: int, seller_id: int, note: str, now=None
) -> None:
    now = now or timebase.now()
    note = (note or "").strip()[:500]
    row = conn.execute(
        """
        UPDATE orders SET status = 'shipped', shipped_at = %s, ship_note = %s
        WHERE id = %s AND seller_id = %s AND status = 'paid'
        RETURNING id
        """,
        (now, note, order_id, seller_id),
    ).fetchone()
    if row is None:
        raise OrderError("order is not in a shippable state")


def confirm_receipt(
    conn: psycopg.Connection,
    order_id: int,
    buyer_id: int,
    now=None,
    dispute_window_hours: int = 72,
) -> None:
    now = now or timebase.now()
    row = conn.execute(
        """
        UPDATE orders
        SET status = 'completed', completed_at = %s,
            dispute_deadline = %s
        WHERE id = %s AND buyer_id = %s AND status = 'shipped'
        RETURNING id
        """,
        (now, now + timedelta(hours=dispute_window_hours), order_id, buyer_id),
    ).fetchone()
    if row is None:
        raise OrderError("order is not awaiting your confirmation")


def cancel(conn: psycopg.Connection, order_id: int, buyer_id: int, now=None) -> None:
    """Buyer cancels before shipment: escrow back to wallet, stock restored."""
    now = now or timebase.now()
    with conn.transaction():
        claimed = conn.execute(
            """
            UPDATE orders SET status = 'refunded', refunded_at = %s
            WHERE id = %s AND buyer_id = %s AND status = 'paid'
            RETURNING id, total_cents
            """,
            (now, order_id, buyer_id),
        ).fetchone()
        if claimed is None:
            raise OrderError("order can no longer be cancelled")
        escrow = accounts.system(conn, "escrow")
        buyer_held = accounts.user(conn, buyer_id, "buyer_held")
        try:
            ledger.post(
                conn,
                txn_type="order_cancelled",
                description=f"order {order_id}: cancelled by buyer",
                ref_type="order",
                ref_id=order_id,
                postings=[
                    Posting(escrow, debit_cents=claimed["total_cents"]),
                    Posting(buyer_held, credit_cents=claimed["total_cents"]),
                ],
            )
        except ledger.InsufficientFundsError:
            raise OrderError("escrow inconsistent for cancellation")
        conn.execute(
            """
            UPDATE products p SET stock = p.stock + it.qty
            FROM order_items it
            WHERE it.order_id = %s AND p.id = it.product_id
            """,
            (order_id,),
        )


def _fee_of(total_cents: int, fee_bps: int) -> int:
    return total_cents * fee_bps // 10_000


def finalize(
    conn: psycopg.Connection, order_id: int, now=None, *, force: bool = False
) -> None:
    """Move escrow to seller_pending + fee. Only after the dispute window
    (or forced by a moderator), and never with an open dispute."""
    now = now or timebase.now()
    with conn.transaction():
        claimed = conn.execute(
            """
            UPDATE orders SET status = 'finalized', finalized_at = %s
            WHERE id = %s AND status = 'completed' AND dispute_id IS NULL
              AND (%s OR dispute_deadline <= %s)
            RETURNING id, seller_id, total_cents, fee_bps
            """,
            (now, order_id, force, now),
        ).fetchone()
        if claimed is None:
            raise OrderError(
                "order is not finalizable (dispute window, dispute, or status)"
            )
        escrow = accounts.system(conn, "escrow")
        seller_pending = accounts.user(conn, claimed["seller_id"], "seller_pending")
        fee_account = accounts.system(conn, "fee")
        fee = _fee_of(claimed["total_cents"], claimed["fee_bps"])
        seller_share = claimed["total_cents"] - fee
        postings = [
            Posting(escrow, debit_cents=claimed["total_cents"]),
        ]
        if seller_share > 0:
            postings.append(Posting(seller_pending, credit_cents=seller_share))
        if fee > 0:
            postings.append(Posting(fee_account, credit_cents=fee))
        try:
            txn_id = ledger.post(
                conn,
                txn_type="order_settled",
                description=f"order {order_id}: released to seller, fee {fee}",
                ref_type="order",
                ref_id=order_id,
                postings=postings,
            )
        except ledger.LedgerError as exc:
            raise OrderError(f"settlement failed: {exc}")
        conn.execute(
            "UPDATE orders SET settle_txn_id = %s WHERE id = %s",
            (txn_id, order_id),
        )


def restore_stock(conn: psycopg.Connection, order_id: int) -> None:
    conn.execute(
        """
        UPDATE products p SET stock = p.stock + it.qty
        FROM order_items it
        WHERE it.order_id = %s AND p.id = it.product_id
        """,
        (order_id,),
    )


def get(conn: psycopg.Connection, order_id: int) -> dict | None:
    order = conn.execute(
        """
        SELECT o.*, b.username AS buyer_name, s.display_name AS seller_name
        FROM orders o
        JOIN users b ON b.id = o.buyer_id
        LEFT JOIN seller_profiles s ON s.user_id = o.seller_id
        WHERE o.id = %s
        """,
        (order_id,),
    ).fetchone()
    if order is None:
        return None
    order["item_rows"] = conn.execute(
        """
        SELECT it.qty, it.unit_price_cents, p.id AS product_id, p.title
        FROM order_items it
        JOIN products p ON p.id = it.product_id
        WHERE it.order_id = %s
        """,
        (order_id,),
    ).fetchall()
    if order["dispute_id"]:
        order["dispute"] = conn.execute(
            "SELECT * FROM disputes WHERE id = %s", (order["dispute_id"],)
        ).fetchone()
    else:
        order["dispute"] = None
    return order


def list_for_buyer(conn: psycopg.Connection, buyer_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT o.id, o.status, o.total_cents, o.created_at, o.dispute_id,
               s.display_name AS seller_name
        FROM orders o
        LEFT JOIN seller_profiles s ON s.user_id = o.seller_id
        WHERE o.buyer_id = %s
        ORDER BY o.created_at DESC
        """,
        (buyer_id,),
    ).fetchall()


def list_for_seller(conn: psycopg.Connection, seller_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT o.id, o.status, o.total_cents, o.created_at, o.dispute_id,
               o.ship_note, u.username AS buyer_name
        FROM orders o
        JOIN users u ON u.id = o.buyer_id
        WHERE o.seller_id = %s
        ORDER BY o.created_at DESC
        """,
        (seller_id,),
    ).fetchall()


def list_completed(conn: psycopg.Connection) -> list[dict]:
    """Orders awaiting the dispute window (moderator view)."""
    return conn.execute(
        """
        SELECT o.id, o.total_cents, o.dispute_deadline, o.completed_at,
               b.username AS buyer_name, s.display_name AS seller_name
        FROM orders o
        JOIN users b ON b.id = o.buyer_id
        LEFT JOIN seller_profiles s ON s.user_id = o.seller_id
        WHERE o.status = 'completed'
        ORDER BY o.completed_at
        """
    ).fetchall()