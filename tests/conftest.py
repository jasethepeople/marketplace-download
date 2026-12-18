"""Test fixtures: ensure a running Postgres, fresh schema per test, fake adapters."""
import os
import subprocess
from datetime import datetime, timezone

import psycopg
import pytest

from shop import accounts, catalog, db as db_mod, deposits, ledger, orders, payments, rates, users
from shop.adapters import AdapterRegistry
from shop.config import Settings
from shop.crypto.fake import FakeAdapter

TEST_DB = os.environ.get("TEST_DATABASE_NAME", "marketplace_test")
TEST_DSN = os.environ.get(
    "TEST_DATABASE_URL", f"postgresql://market:market@127.0.0.1:5432/{TEST_DB}"
)

APP_TABLES = (
    "users, sessions, seller_profiles, products, orders, order_items, disputes, "
    "accounts, transactions, postings, payments, payouts, rates"
)

DEFAULT_RATES = (("FAKE", 100), ("XMR", 20000), ("BTC", 2000000000), ("LN-BTC", 2000000000), ("FAIL", 100))


def _real_now():
    return datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)


def _sh(cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)


def _pg_alive() -> bool:
    r = _sh("runuser -u postgres -- psql -tAc 'SELECT 1'")
    return r.returncode == 0 and "1" in r.stdout


def _versions() -> list[str]:
    base = "/usr/lib/postgresql"
    return sorted(os.listdir(base)) if os.path.isdir(base) else []


@pytest.fixture(scope="session")
def test_dsn() -> str:
    if not _pg_alive():
        for v in _versions():
            _sh(f"runuser -u postgres -- /usr/lib/postgresql/{v}/bin/pg_ctlcluster {v} main start")
        if not _pg_alive():
            for v in _versions():
                _sh(f"runuser -u postgres -- /usr/lib/postgresql/{v}/bin/pg_createcluster {v} main")
                _sh(f"runuser -u postgres -- /usr/lib/postgresql/{v}/bin/pg_ctlcluster {v} main start")
    assert _pg_alive(), "Postgres cluster is not running and could not be started"

    r = _sh("runuser -u postgres -- psql -tAc \"SELECT 1 FROM pg_roles WHERE rolname='market'\"")
    if r.stdout.strip() != "1":
        r = _sh("runuser -u postgres -- psql -c \"CREATE ROLE market LOGIN PASSWORD 'market'\"")
        assert r.returncode == 0, r.stderr
    r = _sh(f"runuser -u postgres -- psql -tAc \"SELECT 1 FROM pg_database WHERE datname='{TEST_DB}'\"")
    if r.stdout.strip() != "1":
        r = _sh(f"runuser -u postgres -- createdb -O market {TEST_DB}")
        assert r.returncode == 0, r.stderr

    conn = db_mod.connect(TEST_DSN)
    db_mod.migrate(conn)
    conn.close()
    return TEST_DSN


@pytest.fixture
def conn(test_dsn):
    c = db_mod.connect(test_dsn)
    c.execute("SET synchronous_commit TO off")
    c.execute(f"TRUNCATE {APP_TABLES} RESTART IDENTITY CASCADE")
    for currency, value in DEFAULT_RATES:
        rates.set_rate(c, currency, value)
    yield c
    c.close()


@pytest.fixture
def registry() -> AdapterRegistry:
    reg = AdapterRegistry()
    reg.register("FAKE", lambda: FakeAdapter())
    reg.register("XMR", lambda: FakeAdapter(currency="XMR"))
    reg.register("BTC", lambda: FakeAdapter(currency="BTC"))
    reg.register("LN-BTC", lambda: FakeAdapter(currency="LN-BTC"))
    return reg


@pytest.fixture
def settings() -> Settings:
    return Settings(env={})


@pytest.fixture
def shop(conn, registry, settings):
    """Convenience bundle with helper functions for building scenarios."""

    class Shop:
        pass

    s = Shop()
    s.conn = conn
    s.adapters = registry
    s.settings = settings
    s.now = _real_now()
    s.fail_adapter = FakeAdapter(currency="FAIL", fail_sends=True)

    def mkuser(username: str, *, password: str = "pw-12345678",
               seller: bool = False, moderator: bool = False) -> int:
        uid = users.register(conn, username, password,
                             is_seller=seller, is_moderator=moderator)
        if seller:
            users.become_seller(conn, uid, f"{username} Goods")
        return uid

    def fund(user_id: int, cents: int, account_type: str = "buyer_held") -> None:
        wallet = accounts.system(conn, "platform_wallet")
        if account_type in ("fee", "escrow", "payout_clearing", "platform_wallet"):
            acct = accounts.system(conn, account_type)
        else:
            acct = accounts.user(conn, user_id, account_type)
        ledger.post(
            conn,
            txn_type="test_fund",
            description="test bootstrap",
            postings=[
                ledger.Posting(wallet, debit_cents=cents),
                ledger.Posting(acct, credit_cents=cents),
            ],
        )

    def confirm_payment(payment_id: int, *, underpay: bool = False) -> dict:
        row = payments.get(conn, payment_id)
        assert row is not None
        adapter = registry.for_currency(row["adapter"])
        if underpay:
            adapter.simulate_incoming(row["address"], row["atomic_amount"] // 2)
        else:
            adapter.simulate_incoming(row["address"])
        for _ in range(12):
            row = payments.poll(conn, payment_id, adapters=registry, now=s.now)
            if row["status"] != "pending":
                return row
        raise AssertionError("payment never left pending state")

    def pay_deposit(seller_id: int, cents: int | None = None) -> None:
        cents = cents if cents is not None else settings.deposit_min_cents
        need = cents - deposits.balance(conn, seller_id)
        if need <= 0:
            return
        cents = need
        pid = payments.create(conn, user_id=seller_id, target_type="deposit",
                              currency="FAKE", usd_cents=cents,
                              adapters=registry,
                              ttl_hours=settings.payment_ttl_hours, now=s.now)
        confirm_payment(pid)

    def mkproduct(seller_id: int, title: str, price_cents: int, *, stock: int = 3,
                  description: str = "test product") -> int:
        if deposits.balance(conn, seller_id) < settings.deposit_min_cents:
            pay_deposit(seller_id)
        return catalog.create_product(conn, seller_id, title, description,
                                      price_cents, stock,
                                      deposit_min_cents=settings.deposit_min_cents)

    s.mkuser = mkuser
    s.fund = fund
    s.confirm_payment = confirm_payment
    def open_payment(user_id: int, target_type: str, cents: int,
                     currency: str = "FAKE") -> int:
        return payments.create(
            conn, user_id=user_id, target_type=target_type, currency=currency,
            usd_cents=cents, adapters=registry,
            ttl_hours=settings.payment_ttl_hours, now=s.now,
        )

    def create_payment(user_id, target_type, currency, cents):
        # Server-clock creation: this helper feeds HTTP-layer tests where the
        # API routes poll with timebase.now().
        return payments.create(
            conn, user_id=user_id, target_type=target_type, currency=currency,
            usd_cents=cents, adapters=registry,
            ttl_hours=settings.payment_ttl_hours,
        )

    def uid(username: str) -> int:
        row = conn.execute("SELECT id FROM users WHERE username = %s",
                           (username,)).fetchone()
        return row["id"]

    s.open_payment = open_payment
    s.create_payment = create_payment
    s.uid = uid
    s.T0 = _real_now()
    s.pay_deposit = pay_deposit
    s.mkproduct = mkproduct
    return s
