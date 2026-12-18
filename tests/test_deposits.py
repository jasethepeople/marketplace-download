"""Seller deposits: funding via payment, gating listings, forfeiture, refund."""
from __future__ import annotations

import pytest

from shop import accounts, catalog, deposits, ledger, payouts, rates
from shop.catalog import CatalogError
from shop.deposits import DepositError


def test_listing_requires_deposit(shop):
    c = shop
    seller = c.mkuser("noseller", seller=True)
    with pytest.raises(CatalogError):
        catalog.create_product(c.conn, seller, "No deposit", "", 1_000, 1,
                               deposit_min_cents=c.settings.deposit_min_cents)
    assert c.conn.execute(
        "SELECT COUNT(*) AS n FROM products WHERE seller_id = %s",
        (seller,)).fetchone()["n"] == 0


def test_deposit_payment_confirms_to_deposit_account(shop):
    c = shop
    seller = c.mkuser("depseller", seller=True)
    c.pay_deposit(seller, c.settings.deposit_min_cents)
    assert accounts.balances_for_user(c.conn, seller)["deposit"] == 10_000
    wallet = accounts.system(c.conn, "platform_wallet")
    assert ledger.balance(c.conn, wallet) == 10_000
    ledger.audit(c.conn)


def test_listing_allowed_with_deposit(shop):
    c = shop
    seller = c.mkuser("goodseller", seller=True)
    c.pay_deposit(seller, c.settings.deposit_min_cents)
    pid = catalog.create_product(c.conn, seller, "Fine Goods", "", 2_500, 10,
                                 deposit_min_cents=c.settings.deposit_min_cents)
    assert catalog.get(c.conn, pid)["active"] is True


def test_reactivation_blocked_after_forfeiture(shop):
    c = shop
    buyer = c.mkuser("forfbuyer")
    seller = c.mkuser("forfseller", seller=True)
    c.pay_deposit(seller, c.settings.deposit_min_cents)
    pid = catalog.create_product(c.conn, seller, "Goods", "", 1_000, 5,
                                 deposit_min_cents=c.settings.deposit_min_cents)
    catalog.set_active(c.conn, seller, pid, False,
                       deposit_min_cents=c.settings.deposit_min_cents)
    deposits.forfeit(c.conn, seller_id=seller, to_user_id=buyer,
                     amount_cents=6_000, ref_type="test", ref_id=pid)
    assert accounts.balances_for_user(c.conn, seller)["deposit"] == 4_000
    with pytest.raises(CatalogError):
        catalog.set_active(c.conn, seller, pid, True,
                           deposit_min_cents=c.settings.deposit_min_cents)
    ledger.audit(c.conn)


def test_refundable_gates(shop):
    c = shop
    seller = c.mkuser("refseller", seller=True)
    c.pay_deposit(seller, c.settings.deposit_min_cents)
    # nothing listed, nothing open -> refundable
    assert deposits.can_refund(c.conn, seller) is True
    pid = catalog.create_product(c.conn, seller, "Goods", "", 1_000, 5,
                                 deposit_min_cents=c.settings.deposit_min_cents)
    assert deposits.can_refund(c.conn, seller) is False
    catalog.set_active(c.conn, seller, pid, False,
                       deposit_min_cents=c.settings.deposit_min_cents)
    assert deposits.can_refund(c.conn, seller) is True


def test_deposit_refund_via_payout(shop):
    c = shop
    seller = c.mkuser("depout", seller=True)
    c.pay_deposit(seller, c.settings.deposit_min_cents)
    payout = payouts.request(
        c.conn, user_id=seller, source_type="deposit",
        usd_cents=c.settings.deposit_min_cents, currency="FAKE",
        destination="FAKEDEST-dep", adapters=c.adapters,
    )
    payouts.poll_pending(c.conn, adapters=c.adapters)
    row = payouts.get(c.conn, payout["id"])
    assert row["status"] == "confirmed"
    assert accounts.balances_for_user(c.conn, seller)["deposit"] == 0
    ledger.audit(c.conn)


def test_forfeit_more_than_deposit_refused(shop):
    c = shop
    seller = c.mkuser("bigforf", seller=True)
    buyer = c.mkuser("bigforfbuyer")
    c.pay_deposit(seller, 1_000)
    with pytest.raises(DepositError):
        deposits.forfeit(c.conn, seller_id=seller, to_user_id=buyer,
                         amount_cents=1_500, ref_type="test", ref_id=1)
    assert accounts.balances_for_user(c.conn, seller)["deposit"] == 1_000
    ledger.audit(c.conn)
