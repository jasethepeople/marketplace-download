"""Payouts: requested -> clearing -> sent -> confirmed, with reversals."""
from __future__ import annotations

import pytest

from shop import accounts, ledger, payouts, rates
from shop.payouts import PayoutError


def test_buyer_withdrawal_happy_path(shop):
    c = shop
    buyer = c.mkuser("wbuyer")
    c.fund(buyer, 50_000)
    payout = payouts.request(
        c.conn, user_id=buyer, source_type="buyer_held", usd_cents=30_000,
        currency="FAKE", destination="FAKEDEST-wallet-1",
        adapters=c.adapters,
    )
    assert payout["status"] == "sent"
    assert payout["atomic_amount"] == 30_000  # 1 FAKE unit = $1, atomic==cents
    # money moved out of the wallet into clearing
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 20_000
    clearing = accounts.system(c.conn, "payout_clearing")
    assert ledger.balance(c.conn, clearing) == 30_000
    settled = payouts.poll_pending(c.conn, adapters=c.adapters)
    assert settled == 1
    row = payouts.get(c.conn, payout["id"])
    assert row["status"] == "confirmed"
    assert ledger.balance(c.conn, clearing) == 0
    wallet = accounts.system(c.conn, "platform_wallet")
    assert ledger.balance(c.conn, wallet) == 50_000 - 30_000
    ledger.audit(c.conn)


def test_seller_withdrawal_from_available(shop):
    c = shop
    seller = c.mkuser("wseller", seller=True)
    c.fund(seller, 7_000, account_type="seller_available")
    payout = payouts.request(
        c.conn, user_id=seller, source_type="seller_available",
        usd_cents=2_500, currency="XMR", destination="XMRDEST-xmr-1",
        adapters=c.adapters,
    )
    assert payout["status"] == "sent"
    assert accounts.balances_for_user(c.conn, seller)["seller_available"] == 4_500
    assert ledger.balance(c.conn, accounts.system(c.conn, "payout_clearing")) == 2_500
    ledger.audit(c.conn)


def test_withdrawal_more_than_balance_refused(shop):
    c = shop
    buyer = c.mkuser("wbig")
    c.fund(buyer, 1_000)
    with pytest.raises(PayoutError):
        payouts.request(
            c.conn, user_id=buyer, source_type="buyer_held", usd_cents=1_001,
            currency="FAKE", destination="FAKEDEST-x", adapters=c.adapters,
        )
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 1_000
    ledger.audit(c.conn)


def test_invalid_destination_refused(shop):
    c = shop
    buyer = c.mkuser("wbad")
    c.fund(buyer, 5_000)
    with pytest.raises(PayoutError):
        payouts.request(
            c.conn, user_id=buyer, source_type="buyer_held", usd_cents=1_000,
            currency="FAKE", destination="not-a-valid-dest",
            adapters=c.adapters,
        )
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 5_000
    ledger.audit(c.conn)


def test_failed_send_reverses_clearing(shop):
    c = shop
    buyer = c.mkuser("wfail")
    c.fund(buyer, 5_000)
    c.adapters.register("FAIL", lambda: c.fail_adapter)
    try:
        with pytest.raises(PayoutError):
            payouts.request(
                c.conn, user_id=buyer, source_type="buyer_held",
                usd_cents=2_000, currency="FAIL", destination="FAILDEST-1",
                adapters=c.adapters,
            )
    finally:
        c.adapters._factories.pop("FAIL", None)
        c.adapters._instances.pop("FAIL", None)
    row = c.conn.execute(
        "SELECT * FROM payouts WHERE user_id = %s", (buyer,)).fetchone()
    assert row["status"] == "failed"
    # wallet restored to exactly the original balance, clearing empty
    assert accounts.balances_for_user(c.conn, buyer)["buyer_held"] == 5_000
    assert ledger.balance(c.conn, accounts.system(c.conn, "payout_clearing")) == 0
    ledger.audit(c.conn)


def test_fee_withdrawal_requires_moderator(shop):
    c = shop
    pleb = c.mkuser("wfee")
    c.fund(pleb, 500, account_type="fee")
    with pytest.raises(PayoutError):
        payouts.request(
            c.conn, user_id=pleb, source_type="fee", usd_cents=100,
            currency="FAKE", destination="FAKEDEST-f", adapters=c.adapters,
        )
    assert ledger.balance(c.conn, accounts.system(c.conn, "fee")) == 500


def test_move_pending_to_available(shop):
    c = shop
    seller = c.mkuser("wseller2", seller=True)
    c.fund(seller, 4_000, account_type="seller_pending")
    payouts.move_pending_to_available(c.conn, seller, 3_500)
    bal = accounts.balances_for_user(c.conn, seller)
    assert bal["seller_pending"] == 500
    assert bal["seller_available"] == 3_500
    with pytest.raises(PayoutError):
        payouts.move_pending_to_available(c.conn, seller, 501)
    payouts.move_pending_to_available(c.conn, seller, 500)  # drain to zero is fine
    bal = accounts.balances_for_user(c.conn, seller)
    assert bal["seller_pending"] == 0 and bal["seller_available"] == 4_000
    ledger.audit(c.conn)


def test_withdrawal_atomic_rounding_down(shop):
    c = shop
    buyer = c.mkuser("wround")
    c.fund(buyer, 10_00)
    rates.set_rate(c.conn, "FAKE", 3)  # 1 FAKE unit = 3 cents
    payout = payouts.request(
        c.conn, user_id=buyer, source_type="buyer_held", usd_cents=10_00,
        currency="FAKE", destination="FAKEDEST-r", adapters=c.adapters,
    )
    # 1000 cents / 3 cents per unit = 333.33 units -> 33333 (atomic_per_unit=100),
    # rounded DOWN so we never promise more crypto than the cents support
    assert payout["atomic_amount"] == 33_333
