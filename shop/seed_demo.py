"""Seed a demo marketplace (moderator, sellers, buyer, products, orders)."""
from __future__ import annotations

import argparse

from . import accounts, catalog, disputes, ledger, orders, payments, payouts, users
from . import rates as rates_mod
from .adapters import build_default_registry
from .config import settings
from .db import connect, migrate
from . import tick

APP_TABLES = (
    "postings, transactions, accounts, payouts, payments, disputes, "
    "order_items, orders, products, seller_profiles, sessions, users, rates"
)

MOD_USERNAME = "moderator"
MOD_PASSWORD = "modpass123"

PRODUCTS = [
    ("alice", "Hand-knitted wool scarf", "Soft merino, 180cm.", 4_500, 10),
    ("alice", "Beeswax candle set (6)", "Local beeswax, 40h each.", 3_200, 25),
    ("alice", "Leather journal", "A5, vegetable-tanned cover.", 6_800, 8),
    ("bob", "Ceramic coffee dripper", "Stoneware, fits #2 filters.", 5_500, 12),
    ("bob", "Hot sauce trio", "Fermented, medium/hot/insane.", 2_400, 30),
    ("bob", "Copper bookmark", "Hand-stamped.", 1_500, 50),
]


def _truncate(conn):
    conn.execute(f"TRUNCATE {APP_TABLES} RESTART IDENTITY CASCADE")


def _rates(conn):
    for cur, val in (("FAKE", "100"), ("XMR", "20000"), ("BTC", "2000000000"),
                     ("LN-BTC", "2000000000")):
        if rates_mod.get(conn, cur) is None:
            rates_mod.set_rate(conn, cur, val)


def _confirm(conn, adapters, pid):
    row = payments.get(conn, pid)
    adapter = adapters.for_currency(row["adapter"])
    adapter.simulate_incoming(row["address"])
    for _ in range(12):
        row = payments.poll(conn, pid, adapters=adapters)
        if row["status"] != "pending":
            return row["status"]
    raise RuntimeError(f"demo payment {pid} never confirmed")


def _user(conn, username, password, seller=False, moderator=False, display=None):
    row = users.get_by_username(conn, username)
    if row is None:
        uid = users.register(conn, username, password, is_seller=seller,
                             is_moderator=moderator)
    else:
        uid = row["id"]
    if seller and display:
        try:
            users.become_seller(conn, uid, display)
        except users.UserError:
            pass
    return uid


def seed(*, force: bool = False) -> None:
    adapters = build_default_registry(settings)
    conn = connect(settings.database_url)
    migrate(conn)
    if force:
        _truncate(conn)
    else:
        row = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
        if row is not None:
            print("demo data already present; pass --force to wipe and reseed")
            return
    _rates(conn)

    _user(conn, MOD_USERNAME, MOD_PASSWORD, moderator=True)
    alice = _user(conn, "alice", "alicepass123", seller=True, display="Alice's Attic")
    bob = _user(conn, "bob", "bobpass1234", seller=True, display="Bob's Workshop")
    carol = _user(conn, "carol", "carolpass12")

    for seller, _title, _d, _p, _s in PRODUCTS:
        pid = payments.create(
            conn, user_id={"alice": alice, "bob": bob}[seller],
            target_type="deposit", currency="FAKE",
            usd_cents=settings.deposit_min_cents,
            adapters=adapters, ttl_hours=settings.payment_ttl_hours)
        assert _confirm(conn, adapters, pid) == "confirmed"

    deposit_paid = payments.create(
        conn, user_id=carol, target_type="buyer_held", currency="FAKE",
        usd_cents=60_000, adapters=adapters,
        ttl_hours=settings.payment_ttl_hours)
    assert _confirm(conn, adapters, deposit_paid) == "confirmed"

    product_ids = {}
    for seller, title, desc, price, stock in PRODUCTS:
        product_ids[title] = catalog.create_product(
            conn, {"alice": alice, "bob": bob}[seller], title, desc, price,
            stock, deposit_min_cents=settings.deposit_min_cents)

    # order 1: paid, awaiting shipment
    orders.place(conn, buyer_id=carol,
                 product_id=product_ids[PRODUCTS[0][0]], qty=1,
                 fee_bps=settings.fee_bps)
    # order 2: shipped
    shipped = orders.place(conn, buyer_id=carol,
                           product_id=product_ids[PRODUCTS[3][0]], qty=1,
                           fee_bps=settings.fee_bps)
    orders.mark_shipped(conn, shipped, bob, "Post office drop, tracking TB-0091")
    # order 3: completed, inside dispute window
    completed = orders.place(conn, buyer_id=carol,
                             product_id=product_ids[PRODUCTS[1][0]], qty=2,
                             fee_bps=settings.fee_bps)
    orders.mark_shipped(conn, completed, alice, "Left with the doorman")
    orders.confirm_receipt(conn, completed, carol,
                           dispute_window_hours=settings.dispute_window_hours)
    # settle it so alice has pending + available balances
    orders.finalize(conn, completed, force=True)
    pending = accounts.balances_for_user(conn, alice)["seller_pending"]
    if pending > 0:
        payouts.move_pending_to_available(conn, alice, pending)
    payout = payouts.request(
        conn, user_id=alice, source_type="seller_available",
        usd_cents=min(4_000, accounts.balances_for_user(conn, alice)["seller_available"]),
        currency="FAKE", destination="FAKEDEST-alice",
        adapters=adapters)
    payouts.poll_pending(conn, adapters=adapters)

    # order 4: open dispute for the moderator to settle in the UI
    disputed = orders.place(conn, buyer_id=carol,
                            product_id=product_ids[PRODUCTS[4][0]], qty=1,
                            fee_bps=settings.fee_bps)
    orders.mark_shipped(conn, disputed, bob, "Courier")
    disputes.open(conn, disputed, carol, "jar leaked in transit")

    mod_id = users.get_by_username(conn, MOD_USERNAME)["id"]
    print("seeded:")
    print(f"  moderator: {MOD_USERNAME} / {MOD_PASSWORD}")
    print("  sellers:   alice / alicepass1234, bob / bobpass1234")
    print("  buyer:     carol / carolpass12")
    print(f"  open dispute: #{disputed} (moderator id {mod_id})")
    print(f"  payout #{payout['id']} status {payout['status']}")
    print(ledger.audit(conn) and "  ledger audit: ok")
    conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true",
                        help="wipe existing demo data and reseed")
    args = parser.parse_args(argv)
    seed(force=args.force)


if __name__ == "__main__":
    main()
