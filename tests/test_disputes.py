"""Disputes: opening, blocking finalize, moderator outcomes, penalties."""
from __future__ import annotations

from datetime import timedelta

import pytest

from shop import accounts, disputes, ledger, orders, tick
from shop.disputes import DisputeError


def _order_delivered(shop, buyer, seller, price=10_000):
    c = shop
    c.fund(buyer, price)
    pid = c.mkproduct(seller, "Disputed", price, stock=3)
    oid = orders.place(c.conn, buyer_id=buyer, product_id=pid, qty=1,
                       fee_bps=500)
    orders.mark_shipped(c.conn, oid, seller, "")
    orders.confirm_receipt(c.conn, oid, buyer)
    return oid


def test_buyer_only_and_state_checks(shop):
    c = shop
    buyer = c.mkuser("dbuyer")
    seller = c.mkuser("dseller", seller=True)
    other = c.mkuser("dother")
    oid = _order_delivered(c, buyer, seller)
    with pytest.raises(DisputeError):
        disputes.open(c.conn, oid, other, "not mine")
    did = disputes.open(c.conn, oid, buyer, "item looks wrong")
    with pytest.raises(DisputeError):
        disputes.open(c.conn, oid, buyer, "second dispute")
    assert disputes.get(c.conn, did)["status"] == "open"
    # open dispute blocks both tick-finalize and force finalize
    with pytest.raises(orders.OrderError):
        orders.finalize(c.conn, oid, force=True)
    counts = tick.run(c.conn, adapters=c.adapters,
                      ship_auto_complete_hours=336,
                      now=c.now + timedelta(hours=1000))
    assert counts["orders_finalized"] == 0
    assert orders.get(c.conn, oid)["status"] == "completed"


def test_resolve_release_seller(shop):
    c = shop
    buyer = c.mkuser("rbuyer")
    seller = c.mkuser("rseller", seller=True)
    mod = c.mkuser("rmod", moderator=True)
    oid = _order_delivered(c, buyer, seller)
    did = disputes.open(c.conn, oid, buyer, "never arrived")
    disputes.resolve(c.conn, did, mod, outcome="release_seller")
    assert orders.get(c.conn, oid)["status"] == "finalized"
    assert disputes.get(c.conn, did)["status"] == "resolved"
    assert accounts.balances_for_user(c.conn, seller)["seller_pending"] == 9_500
    assert ledger.balance(c.conn, accounts.system(c.conn, "fee")) == 500
    assert ledger.balance(c.conn, accounts.system(c.conn, "escrow")) == 0
    with pytest.raises(DisputeError):
        disputes.resolve(c.conn, did, mod, outcome="refund_buyer")
    ledger.audit(c.conn)


def test_resolve_refund_buyer_restores_stock(shop):
    c = shop
    buyer = c.mkuser("fbuyer")
    seller = c.mkuser("fseller", seller=True)
    mod = c.mkuser("fmod", moderator=True)
    oid = _order_delivered(c, buyer, seller)
    stock_before = c.conn.execute(
        "SELECT stock FROM products WHERE id = "
        "(SELECT product_id FROM order_items WHERE order_id = %s)",
        (oid,)).fetchone()["stock"]
    did = disputes.open(c.conn, oid, buyer, "wrong item")
    disputes.resolve(c.conn, did, mod, outcome="refund_buyer")
    order = orders.get(c.conn, oid)
    assert order["status"] == "refunded"
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 10_000
    assert ledger.balance(c.conn, accounts.system(c.conn, "escrow")) == 0
    stock_after = c.conn.execute(
        "SELECT stock FROM products WHERE id = "
        "(SELECT product_id FROM order_items WHERE order_id = %s)",
        (oid,)).fetchone()["stock"]
    assert stock_after == stock_before + 1
    ledger.audit(c.conn)


def test_resolve_split_math(shop):
    c = shop
    buyer = c.mkuser("sbuyer")
    seller = c.mkuser("sseller", seller=True)
    mod = c.mkuser("smod", moderator=True)
    oid = _order_delivered(c, buyer, seller, price=10_000)
    did = disputes.open(c.conn, oid, buyer, "partial")
    disputes.resolve(c.conn, did, mod, outcome="split", split_buyer_pct=40)
    # buyer 4000; seller share 6000 -> fee 300 -> pending 5700
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 4_000
    assert accounts.balances_for_user(c.conn, seller)["seller_pending"] == 5_700
    assert ledger.balance(c.conn, accounts.system(c.conn, "fee")) == 300
    ledger.audit(c.conn)


def test_penalty_from_deposit(shop):
    c = shop
    buyer = c.mkuser("pbuyer")
    seller = c.mkuser("pseller", seller=True)
    mod = c.mkuser("pmod", moderator=True)
    c.pay_deposit(seller, c.settings.deposit_min_cents)  # 10000
    oid = _order_delivered(c, buyer, seller)
    did = disputes.open(c.conn, oid, buyer, "fraud")
    disputes.resolve(c.conn, did, mod, outcome="refund_buyer",
                     penalty_from_deposit_cents=2_000)
    # deposit dropped 10000 -> 8000, buyer got the penalty on top of the refund
    assert accounts.balances_for_user(c.conn, seller)["deposit"] == 8_000
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 12_000
    ledger.audit(c.conn)


def test_penalty_cannot_exceed_deposit(shop):
    c = shop
    buyer = c.mkuser("qbuyer")
    seller = c.mkuser("qseller", seller=True)
    mod = c.mkuser("qmod", moderator=True)
    oid = _order_delivered(c, buyer, seller)
    did = disputes.open(c.conn, oid, buyer, "fraud")
    with pytest.raises(DisputeError):
        disputes.resolve(c.conn, did, mod, outcome="refund_buyer",
                         penalty_from_deposit_cents=10_001)
    # resolution rolled back: dispute still open, order untouched
    assert disputes.get(c.conn, did)["status"] == "open"
    assert orders.get(c.conn, oid)["status"] == "completed"
    ledger.audit(c.conn)
