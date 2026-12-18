"""Payment lifecycle with the deterministic fake adapter."""
from __future__ import annotations

from datetime import timedelta

import pytest

from shop import accounts, ledger, payments, rates
from shop.payments import PaymentError


def test_create_payment_generates_request(shop):
    c = shop
    buyer = c.mkuser("pbuyer")
    pid = payments.create(c.conn, user_id=buyer, target_type="buyer_held",
                          currency="FAKE", usd_cents=25_000,
                          adapters=c.adapters,
                          ttl_hours=c.settings.payment_ttl_hours, now=c.now)
    row = payments.get(c.conn, pid)
    assert row["status"] == "pending"
    assert row["atomic_amount"] == 25_000
    assert row["address"].startswith("FAKEADDR-")
    assert row["adapter"] == "FAKE"
    assert row["expires_at"] > c.now


def test_poll_confirms_after_simulated_incoming(shop):
    c = shop
    buyer = c.mkuser("polled")
    pid = c.open_payment(buyer, "buyer_held", 10_000)
    row = payments.poll(c.conn, pid, adapters=c.adapters, now=c.now)  # no funds yet
    assert row["status"] == "pending"
    row = c.confirm_payment(pid)
    assert row["status"] == "confirmed"
    assert row["txid"].startswith("FAKETX-")
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 10_000
    wallet = accounts.system(c.conn, "platform_wallet")
    assert ledger.balance(c.conn, wallet) == 10_000
    ledger.audit(c.conn)


def test_poll_is_idempotent_after_confirmation(shop):
    c = shop
    buyer = c.mkuser("idemp")
    pid = c.open_payment(buyer, "buyer_held", 5_000)
    c.confirm_payment(pid)
    for _ in range(3):
        row = payments.poll(c.conn, pid, adapters=c.adapters, now=c.now)
        assert row["status"] == "confirmed"
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 5_000
    n = c.conn.execute(
        "SELECT COUNT(*) AS n FROM transactions WHERE txn_type = "
        "'payment_received'").fetchone()["n"]
    assert n == 1
    ledger.audit(c.conn)


def test_underpay_never_confirms_and_expires(shop):
    c = shop
    buyer = c.mkuser("under")
    pid = payments.create(c.conn, user_id=buyer, target_type="buyer_held",
                          currency="FAKE", usd_cents=10_000,
                          adapters=c.adapters,
                          ttl_hours=c.settings.payment_ttl_hours, now=c.now)
    adapter = c.adapters.for_currency("FAKE")
    row = payments.get(c.conn, pid)
    adapter.simulate_incoming(row["address"], atomic_amount=1_234)
    for _ in range(5):
        row = payments.poll(c.conn, pid, adapters=c.adapters, now=c.now)
        assert row["status"] == "pending"
    later = c.now + timedelta(hours=c.settings.payment_ttl_hours + 1)
    payments.expire_stale(c.conn, now=later)
    row = payments.get(c.conn, pid)
    assert row["status"] == "expired"
    assert accounts.balances_for_user(c.conn, buyer).get("buyer_held", 0) == 0
    ledger.audit(c.conn)


def test_overpay_confirms_and_credits_agreed_cents(shop):
    c = shop
    buyer = c.mkuser("over")
    pid = payments.create(c.conn, user_id=buyer, target_type="buyer_held",
                          currency="FAKE", usd_cents=10_000,
                          adapters=c.adapters,
                          ttl_hours=c.settings.payment_ttl_hours, now=c.now)
    adapter = c.adapters.for_currency("FAKE")
    adapter.simulate_incoming(payments.get(c.conn, pid)["address"],
                              atomic_amount=99_999)
    row = c.confirm_payment(pid)
    assert row["status"] == "confirmed"
    # credited exactly the agreed USD amount
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 10_000
    ledger.audit(c.conn)


def test_unsupported_currency_refused(shop):
    c = shop
    buyer = c.mkuser("nocur")
    with pytest.raises(PaymentError):
        payments.create(c.conn, user_id=buyer, target_type="buyer_held",
                        currency="GOLD", usd_cents=1_000,
                        adapters=c.adapters,
                        ttl_hours=c.settings.payment_ttl_hours)


def test_payment_expiration_no_postings(shop):
    c = shop
    buyer = c.mkuser("expired")
    pid = c.open_payment(buyer, "buyer_held", 10_000)
    later = c.now + timedelta(hours=c.settings.payment_ttl_hours + 1)
    payments.expire_stale(c.conn, now=later)
    assert payments.get(c.conn, pid)["status"] == "expired"
    n = c.conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"]
    assert n == 0
    ledger.audit(c.conn)


def test_rate_conversions(shop):
    conn = shop.conn
    rates.set_rate(conn, "XMR", 20_000)  # $200 per XMR
    rate = rates.require(conn, "XMR")
    assert rates.usd_to_atomic(100, rate, 10 ** 12) == 5 * 10 ** 9  # $1 = 0.005 XMR
    assert rates.atomic_to_usd_cents(5 * 10 ** 9, rate, 10 ** 12) == 100
    rates.set_rate(conn, "FAKE", 3)
    rate = rates.require(conn, "FAKE")
    assert rates.usd_to_atomic(1000, rate, 100) == 33334  # payments round up
    assert rates.atomic_to_usd_cents(33334, rate, 100) == 1000  # rounds down
    with pytest.raises(rates.RateError):
        rates.require(conn, "NOPE")
