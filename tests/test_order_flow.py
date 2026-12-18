"""Order lifecycle: escrow, ship, confirm, finalize, cancel."""
from __future__ import annotations

from datetime import timedelta

import pytest

from shop import accounts, catalog, disputes, ledger, orders, payments
from shop.orders import OrderError


def test_place_order_moves_wallet_to_escrow(shop):
    c = shop
    buyer = c.mkuser("dora")
    seller = c.mkuser("sal", seller=True)
    c.fund(buyer, 50_000)
    pid = c.mkproduct(seller, "Thing", 10_000, stock=5)
    oid = orders.place(c.conn, buyer_id=buyer, product_id=pid, qty=2,
                       fee_bps=c.settings.fee_bps)
    order = orders.get(c.conn, oid)
    assert order["status"] == "paid"
    assert order["total_cents"] == 20_000
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 30_000
    assert ledger.balance(c.conn, accounts.system(c.conn, "escrow")) == 20_000
    row = c.conn.execute("SELECT stock FROM products WHERE id = %s",
                         (pid,)).fetchone()
    assert row["stock"] == 3


def test_place_order_insufficient_wallet_leaves_stock(shop):
    c = shop
    buyer = c.mkuser("broke")
    seller = c.mkuser("seller2", seller=True)
    c.fund(buyer, 1_000)
    pid = c.mkproduct(seller, "Costly", 10_000, stock=5)
    with pytest.raises(OrderError):
        orders.place(c.conn, buyer_id=buyer, product_id=pid, qty=1,
                     fee_bps=c.settings.fee_bps)
    stock = c.conn.execute("SELECT stock FROM products WHERE id = %s",
                           (pid,)).fetchone()["stock"]
    assert stock == 5
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 1_000
    ledger.audit(c.conn)


def test_ship_confirm_finalize_math(shop):
    c = shop
    buyer = c.mkuser("buyer3")
    seller = c.mkuser("seller3", seller=True)
    c.fund(buyer, 20_000)
    pid = c.mkproduct(seller, "Gizmo", 20_000, stock=1)
    oid = orders.place(c.conn, buyer_id=buyer, product_id=pid, qty=1,
                       fee_bps=500, now=c.now)
    orders.mark_shipped(c.conn, oid, seller, "tracking 123", now=c.now)
    assert orders.get(c.conn, oid)["status"] == "shipped"
    with pytest.raises(OrderError):
        orders.finalize(c.conn, oid)  # buyer has not confirmed yet
    orders.confirm_receipt(c.conn, oid, buyer, now=c.now, dispute_window_hours=72)
    assert orders.get(c.conn, oid)["status"] == "completed"
    # finalize before the dispute window opens is refused
    with pytest.raises(OrderError):
        orders.finalize(c.conn, oid)
    # after the window has passed, finalize splits escrow: 95% seller, 5% fee
    later = c.now + timedelta(hours=73)
    orders.finalize(c.conn, oid, now=later)
    order = orders.get(c.conn, oid)
    assert order["status"] == "finalized"
    escrow_id = accounts.system(c.conn, "escrow")
    assert ledger.balance(c.conn, escrow_id) == 0
    assert accounts.balances_for_user(c.conn, seller)["seller_pending"] == 19_000
    assert ledger.balance(c.conn, accounts.system(c.conn, "fee")) == 1_000
    ledger.audit(c.conn)


def test_finalize_force_skips_deadline(shop):
    c = shop
    buyer = c.mkuser("buyer4")
    seller = c.mkuser("seller4", seller=True)
    c.fund(buyer, 10_000)
    pid = c.mkproduct(seller, "Widget", 10_000, stock=1)
    oid = orders.place(c.conn, buyer_id=buyer, product_id=pid, qty=1,
                       fee_bps=500)
    orders.mark_shipped(c.conn, oid, seller, "")
    orders.confirm_receipt(c.conn, oid, buyer)
    orders.finalize(c.conn, oid, force=True)
    assert orders.get(c.conn, oid)["status"] == "finalized"


def test_cancel_returns_money_and_stock(shop):
    c = shop
    buyer = c.mkuser("buyer5")
    seller = c.mkuser("seller5", seller=True)
    c.fund(buyer, 15_000)
    pid = c.mkproduct(seller, "Gadget", 15_000, stock=2)
    oid = orders.place(c.conn, buyer_id=buyer, product_id=pid, qty=1,
                       fee_bps=500)
    orders.cancel(c.conn, oid, buyer)
    order = orders.get(c.conn, oid)
    assert order["status"] == "refunded"
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 15_000
    assert ledger.balance(c.conn, accounts.system(c.conn, "escrow")) == 0
    stock = c.conn.execute("SELECT stock FROM products WHERE id = %s",
                           (pid,)).fetchone()["stock"]
    assert stock == 2
    ledger.audit(c.conn)


def test_cancel_after_ship_refused(shop):
    c = shop
    buyer = c.mkuser("buyer6")
    seller = c.mkuser("seller6", seller=True)
    c.fund(buyer, 10_000)
    pid = c.mkproduct(seller, "Item6", 10_000, stock=1)
    oid = orders.place(c.conn, buyer_id=buyer, product_id=pid, qty=1,
                       fee_bps=500)
    orders.mark_shipped(c.conn, oid, seller, "")
    with pytest.raises(OrderError):
        orders.cancel(c.conn, oid, buyer)


def test_fee_bps_snapshot(shop):
    c = shop
    buyer = c.mkuser("buyer7")
    seller = c.mkuser("seller7", seller=True)
    c.fund(buyer, 33_333)
    pid = c.mkproduct(seller, "Odd", 33_333, stock=1)
    oid = orders.place(c.conn, buyer_id=buyer, product_id=pid, qty=1,
                       fee_bps=333)
    orders.mark_shipped(c.conn, oid, seller, "")
    orders.confirm_receipt(c.conn, oid, buyer)
    orders.finalize(c.conn, oid, force=True)
    # fee = 33333*333//10000 = 1109; seller gets 32224
    assert accounts.balances_for_user(c.conn, seller)["seller_pending"] == 32_224
    assert ledger.balance(c.conn, accounts.system(c.conn, "fee")) == 1_109
    ledger.audit(c.conn)
