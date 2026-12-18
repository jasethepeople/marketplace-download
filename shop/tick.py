"""Background tick: expire payments, auto-complete stale shipments,
finalize orders past their dispute window, settle sent payouts.

Run via `python -m shop.cli tick` on a cron/systemd timer.
"""
from __future__ import annotations

from datetime import timedelta

import psycopg

from . import orders, payments, payouts, timebase
from .adapters import AdapterRegistry


def run(
    conn: psycopg.Connection,
    *,
    adapters: AdapterRegistry,
    ship_auto_complete_hours: int,
    now=None,
) -> dict:
    now = now or timebase.now()
    counts = {
        "payments_expired": 0,
        "payments_confirmed": 0,
        "orders_auto_completed": 0,
        "orders_finalized": 0,
        "payouts_settled": 0,
        "errors": 0,
    }

    counts["payments_expired"] = payments.expire_stale(conn, now=now)

    for row in conn.execute(
        "SELECT id FROM payments WHERE status = 'pending'"
    ).fetchall():
        try:
            result = payments.poll(conn, row["id"], adapters=adapters, now=now)
            if result["status"] == "confirmed":
                counts["payments_confirmed"] += 1
        except Exception:
            counts["errors"] += 1  # daemon down; retry next tick

    cutoff = now - timedelta(hours=ship_auto_complete_hours)
    shipped = conn.execute(
        """
        UPDATE orders
        SET status = 'completed', completed_at = %s,
            dispute_deadline = %s + interval '72 hours'
        WHERE status = 'shipped' AND shipped_at <= %s
        RETURNING id
        """,
        (now, now, cutoff),
    ).fetchall()
    counts["orders_auto_completed"] = len(shipped)

    due = conn.execute(
        """
        SELECT id FROM orders
        WHERE status = 'completed' AND dispute_id IS NULL
          AND dispute_deadline <= %s
        """,
        (now,),
    ).fetchall()
    for row in due:
        try:
            orders.finalize(conn, row["id"], now=now)
            counts["orders_finalized"] += 1
        except orders.OrderError:
            counts["errors"] += 1

    counts["payouts_settled"] = payouts.poll_pending(conn, adapters=adapters, now=now)
    return counts