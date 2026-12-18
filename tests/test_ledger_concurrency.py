"""Teeth for the advisory lock: concurrent posters cannot overspend an account."""
import threading

import pytest

from shop import accounts, ledger
from shop.ledger import InsufficientFundsError, Posting, balance, post

from conftest import db_mod  # noqa: F401  (fixture via test_dsn)


def test_concurrent_spenders_never_overspend(test_dsn):
    setup = db_mod.connect(test_dsn)
    setup.execute("SET synchronous_commit TO off")
    setup.execute(
        "TRUNCATE users, sessions, seller_profiles, products, orders, order_items,"
        " disputes, accounts, transactions, postings, payments, payouts, rates"
        " RESTART IDENTITY CASCADE"
    )
    uid = setup.execute(
        "INSERT INTO users (username, password_hash) VALUES ('conc_user', 'x') "
        "RETURNING id"
    ).fetchone()["id"]
    buyer = accounts.get_or_create(setup, "buyer_held", uid)
    escrow = accounts.get_or_create(setup, "escrow")
    wallet = accounts.get_or_create(setup, "platform_wallet")
    post(setup, txn_type="fund", postings=[
        Posting(wallet, debit_cents=100000), Posting(buyer, credit_cents=100000)])
    setup.close()

    threads = 8
    attempts_per_thread = 60
    price = 300
    successes = []
    failures = []
    barrier = threading.Barrier(threads)
    lock = threading.Lock()

    def worker():
        conn = db_mod.connect(test_dsn)
        conn.execute("SET synchronous_commit TO off")
        barrier.wait()
        mine_ok, mine_fail = 0, 0
        for _ in range(attempts_per_thread):
            try:
                post(conn, txn_type="spend", postings=[
                    Posting(buyer, debit_cents=price),
                    Posting(escrow, credit_cents=price),
                ])
                mine_ok += 1
            except InsufficientFundsError:
                mine_fail += 1
        with lock:
            successes.append(mine_ok)
            failures.append(mine_fail)
        conn.close()

    workers = [threading.Thread(target=worker) for _ in range(threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()

    expected_ok = 100000 // price  # 333 > total attempts; exactly this many win
    assert sum(successes) == expected_ok
    assert sum(failures) == threads * attempts_per_thread - expected_ok
    for thread_oks, thread_fails in zip(successes, failures):
        assert thread_oks + thread_fails == attempts_per_thread

    check = db_mod.connect(test_dsn)
    assert balance(check, buyer) == 100000 - expected_ok * price
    assert balance(check, buyer) >= 0
    assert balance(check, escrow) == expected_ok * price
    audit_result = ledger.audit(check)
    assert audit_result["total_debits"] == audit_result["total_credits"]
    check.close()
