"""Full end-to-end against a real bitcoind in regtest mode.

Boots bitcoind -regtest, mines coins, then drives a real BTC deposit ->
order -> finalize -> payout cycle through the shop services using the
real BitcoinAdapter. Skipped if bitcoind/bitcoin-cli are not installed.
"""
from __future__ import annotations

import json
import os
import signal
import shutil
import subprocess
import time
from datetime import timedelta
from decimal import Decimal

import pytest

from shop import accounts, catalog, db as db_mod, deposits, ledger, orders, \
    payouts, payments, rates, users, timebase
from shop.crypto.bitcoin import BitcoinAdapter
from shop.adapters import AdapterRegistry
from shop.config import Settings

BITCOIND = "/usr/local/bin/bitcoind"
BTC_CLI = shutil.which("bitcoin-cli") or "/usr/local/bin/bitcoin-cli"

RPC_PORT = 19443
RPC_USER = "regtestuser"
RPC_PASS = "regtestpass"
DATA_DIR = "/tmp/mkt-regtest"
MIGRATIONS = os.path.join(os.path.dirname(__file__), "..", "shop", "migrations")


def _btc(*args, timeout=60):
    cmd = [BTC_CLI, f"-datadir={DATA_DIR}", f"-rpcport={RPC_PORT}",
           f"-rpcuser={RPC_USER}", f"-rpcpassword={RPC_PASS}", *args]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError(
            f"bitcoin-cli {args[0]}: rc={out.returncode} "
            f"stdout={out.stdout.strip()[:120]!r} stderr={out.stderr.strip()[:200]!r}"
        )
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        return out.stdout.strip()  # string-returning RPCs print a bare literal


@pytest.fixture(scope="module")
def node():
    if not os.path.exists(BITCOIND):
        pytest.skip("bitcoind not installed")
    import shutil
    if shutil.which("bitcoin-cli") is None:
        pytest.skip("bitcoin-cli not installed")
    subprocess.run(["rm", "-rf", DATA_DIR], capture_output=True)
    os.makedirs(f"{DATA_DIR}/regtest", exist_ok=True)
    with open(f"{DATA_DIR}/bitcoin.conf", "w") as fh:
        fh.write("regtest=1\n[regtest]\n")
        fh.write(f"rpcport={RPC_PORT}\nrpcuser={RPC_USER}\nrpcpassword={RPC_PASS}\n")
        fh.write("txindex=1\nfallbackfee=0.0001\n")
    proc = subprocess.Popen(
        [BITCOIND, f"-datadir={DATA_DIR}", "-regtest", "-noprinttoconsole",
         f"-rpcport={RPC_PORT}", f"-rpcuser={RPC_USER}",
         f"-rpcpassword={RPC_PASS}", "-txindex=1", "-listen=0"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(60):
            try:
                _btc("getblockchaininfo")
                break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("bitcoind did not come up")
        try:
            _btc("createwallet", "mine")
        except RuntimeError:
            pass  # already exists
        addr = _btc("-rpcwallet=mine", "getnewaddress")
        _btc("generatetoaddress", "110", addr)
        yield proc
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        subprocess.run(["rm", "-rf", DATA_DIR], capture_output=True)


@pytest.fixture
def env(node, test_dsn):
    from shop import db as db_mod

    conn = db_mod.connect(test_dsn)
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")
    conn.execute("GRANT ALL ON SCHEMA public TO market")
    conn.commit()
    conn.close()
    fresh = db_mod.connect(test_dsn)
    db_mod.migrate(fresh)
    fresh.close()

    settings = Settings(env={
        "DATABASE_URL": test_dsn,
        "FEE_BPS": "500",
        "BITCOIND_RPC_URL": f"http://127.0.0.1:{RPC_PORT}",
        "BITCOIND_RPC_USER": RPC_USER,
        "BITCOIND_RPC_PASSWORD": RPC_PASS,
        "BTC_CONFIRMATIONS": "1",
        "BITCOIN_WALLET": "shopwallet",
    })
    adapter = BitcoinAdapter(
        settings.bitcoin_rpc_url,
        settings.bitcoin_rpc_user,
        settings.bitcoin_rpc_password,
        confirmations=settings.btc_confirmations,
        wallet="shopwallet",
    )
    try:
        adapter._rpc("createwallet", "shopwallet")
    except Exception:
        pass  # wallet persists across runs
    registry = AdapterRegistry()
    registry.register("BTC", lambda: adapter)
    return settings, registry, adapter


def test_bitcoin_regtest_payment_and_payout(env, test_dsn):
    settings, registry, adapter = env
    conn = db_mod.connect(test_dsn)

    rates.set_rate(conn, "BTC", Decimal(100_000_000))  # $1.00 per BTC
    buyer = users.register(conn, "btcbuyer", "password123")
    seller = users.register(conn, "btcseller", "password123", is_seller=True)

    # seller funds deposit via real BTC payment; mine 1 conf to confirm it
    pid = payments.create(
        conn, user_id=seller, target_type="deposit", currency="BTC",
        usd_cents=10_000, adapters=registry,
        ttl_hours=settings.payment_ttl_hours,
    )
    row = payments.get(conn, pid)
    mine_addr = _btc("-rpcwallet=mine", "getnewaddress")
    _btc("-rpcwallet=mine", "sendtoaddress", row["address"], "0.0001")
    _btc("generatetoaddress", "1", mine_addr)
    confirmed = payments.poll(conn, pid, adapters=registry)
    assert confirmed["status"] == "confirmed"
    assert deposits.balance(conn, seller) == 10_000
    ledger.audit(conn)

    # buyer funds wallet the same way
    pid2 = payments.create(
        conn, user_id=buyer, target_type="buyer_held", currency="BTC",
        usd_cents=50_000, adapters=registry,
        ttl_hours=settings.payment_ttl_hours,
    )
    row2 = payments.get(conn, pid2)
    _btc("-rpcwallet=mine", "sendtoaddress", row2["address"], "0.0005")
    _btc("generatetoaddress", "1", mine_addr)
    payments.poll(conn, pid2, adapters=registry)
    assert accounts.balances_for_user(conn, buyer)["buyer_held"] == 50_000
    ledger.audit(conn)

    # trade
    product_id = catalog.create_product(
        conn, seller, "Regtest Widget", "made of real satoshis",
        price_cents=30_000, stock=1, deposit_min_cents=10_000,
    )
    order_id = orders.place(
        conn, buyer_id=buyer, product_id=product_id, qty=1,
        fee_bps=settings.fee_bps,
    )
    orders.mark_shipped(conn, order_id, seller, "regtest shipping")
    orders.confirm_receipt(conn, order_id, buyer)
    past_window = timebase.now() + timedelta(hours=73)
    orders.finalize(conn, order_id, now=past_window)
    seller_bal = accounts.balances_for_user(conn, seller)
    assert seller_bal["seller_pending"] == 28_500  # 95% of 30k
    payouts.move_pending_to_available(conn, seller, 28_500)
    assert accounts.balances_for_user(conn, seller)["seller_available"] == 28_500

    # seller withdraws over BTC; confirm it on chain
    dest = _btc("-rpcwallet=mine", "getnewaddress")
    pay = payouts.request(
        conn, user_id=seller, source_type="seller_available",
        usd_cents=28_500, currency="BTC", destination=dest,
        adapters=registry,
    )
    assert pay["status"] == "sent"
    _btc("-rpcwallet=mine", "generatetoaddress", "1", mine_addr)
    payouts.poll_pending(conn, adapters=registry)
    settled = payouts.get(conn, pay["id"])
    assert settled["status"] == "confirmed"

    mine_addr2 = _btc("-rpcwallet=mine", "getnewaddress")
    received = _btc("-rpcwallet=mine", "getreceivedbyaddress", dest, "0")
    assert received > Decimal(0)
    ledger.audit(conn)
