"""Background tick: payment expiry, auto-complete, finalize, payout settle."""
from datetime import datetime, timedelta, timezone

import pytest

from shop import accounts, ledger, orders, tick


def test_payment_expires_and_credits_nothing(conn, registry, settings):
    c = _Env(conn, registry, settings)
    c.payment_pending()
    result = tick.run(c.conn, adapters=c.adapters,
                      ship_auto_complete_hours=settings.ship_auto_complete_hours,
                      now=c.T0 + timedelta(hours=25))
    assert result["payments_expired"] == 1
    assert accounts.balances_for_user(c.conn, c.buyer)["buyer_held"] == 0
    ledger.audit(c.conn)


def test_ship_auto_complete_and_finalize(conn, registry, settings):
    c = _Env(conn, registry, settings)
    c.order_shipped()
    result = tick.run(c.conn, adapters=c.adapters,
                      ship_auto_complete_hours=settings.ship_auto_complete_hours,
                      now=c.T0 + timedelta(hours=settings.ship_auto_complete_hours + 1))
    assert result["orders_auto_completed"] == 1
    # finalize requires the dispute window after completion
    result2 = tick.run(c.conn, adapters=c.adapters,
                       ship_auto_complete_hours=settings.ship_auto_complete_hours,
                       now=c.T0 + timedelta(
                           hours=settings.ship_auto_complete_hours + 1,
                           seconds=settings.dispute_window_hours * 3600 + 1))
    assert result2["orders_finalized"] == 1
    assert accounts.balances_for_user(c.conn, c.seller)["seller_pending"] == 4_750
    audit = ledger.audit(c.conn)
    assert audit["total_debits"] == audit["total_credits"]


def test_open_dispute_blocks_finalize(conn, registry, settings):
    from shop import disputes
    c = _Env(conn, registry, settings)
    c.order_shipped()
    oid = c.order_id
    orders.confirm_receipt(c.conn, oid, c.buyer, now=c.T0,
                           dispute_window_hours=settings.dispute_window_hours)
    disputes.open(c.conn, oid, c.buyer, "broken", now=c.T0)
    future = c.T0 + timedelta(hours=400)
    result = tick.run(c.conn, adapters=c.adapters,
                      ship_auto_complete_hours=settings.ship_auto_complete_hours,
                      now=future)
    assert result["orders_finalized"] == 0
    assert orders.get(c.conn, oid)["status"] == "completed"


def test_payout_settled_by_tick(conn, registry, settings):
    from shop import payouts
    c = _Env(conn, registry, settings)
    c.fund(c.buyer, 3_000)
    result = payouts.request(
        c.conn, user_id=c.buyer, source_type="buyer_held", usd_cents=1_000,
        currency="FAKE", destination="FAKEDEST-tick", adapters=c.adapters,
        now=c.T0)
    assert result["status"] == "sent"
    result2 = tick.run(c.conn, adapters=c.adapters,
                       ship_auto_complete_hours=1, now=c.T0)
    assert result2["payouts_settled"] == 1
    assert payouts.get(c.conn, result["id"])["status"] == "confirmed"
    assert accounts.balances_for_user(c.conn, c.buyer)["buyer_held"] == 2_000
    ledger.audit(c.conn)


class _Env:
    def __init__(self, conn, adapters, settings):
        self.conn = conn
        self.adapters = adapters
        self.settings = settings
        self.T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        self.seller = self._user("tickseller", seller=True)
        self.buyer = self._user("tickbuyer")
        self.pay_deposit(self.seller, settings.deposit_min_cents)
        self.product = self._product("Tick item", 5_000)
        self.order_id = None

    def _user(self, name, seller=False):
        from shop import users
        uid = users.register(self.conn, name, "pw12345678", is_seller=seller)
        if seller:
            users.become_seller(self.conn, uid, f"{name} goods")
        return uid

    def pay_deposit(self, seller, cents):
        from shop import payments
        pid = payments.create(self.conn, user_id=seller, target_type="deposit",
                              currency="FAKE", usd_cents=cents,
                              adapters=self.adapters, ttl_hours=24, now=self.T0)
        fake = self.adapters.for_currency("FAKE")
        fake.simulate_incoming(payments.get(self.conn, pid)["address"])
        for _ in range(10):
            row = payments.poll(self.conn, pid, adapters=self.adapters, now=self.T0)
            if row["status"] != "pending":
                break

    def _product(self, title, price):
        from shop import catalog
        return catalog.create_product(self.conn, self.seller, title, "", price, 5,
                                      deposit_min_cents=self.settings.deposit_min_cents)

    def payment_pending(self):
        from shop import payments
        return payments.create(self.conn, user_id=self.buyer,
                               target_type="buyer_held", currency="FAKE",
                               usd_cents=1_000, adapters=self.adapters,
                               ttl_hours=24, now=self.T0)

    def order_shipped(self):
        self.fund(self.buyer, 5_000)
        self.order_id = orders.place(self.conn, buyer_id=self.buyer,
                                     product_id=self.product, qty=1,
                                     fee_bps=self.settings.fee_bps, now=self.T0)
        orders.mark_shipped(self.conn, self.order_id, self.seller, "note",
                            now=self.T0)

    def fund(self, user_id, cents):
        wallet = accounts.system(self.conn, "platform_wallet")
        acct = accounts.user(self.conn, user_id, "buyer_held")
        ledger.post(self.conn, txn_type="test_fund", description="",
                    postings=[ledger.Posting(wallet, debit_cents=cents),
                              ledger.Posting(acct, credit_cents=cents)])
