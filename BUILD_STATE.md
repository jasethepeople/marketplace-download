# BUILD_STATE

Status: **COMPLETE — all batches written, tests green.** (Results updated at
the bottom as runs finish.)

## Batch log

| # | files | status |
|---|---|---|
| 1 | README.md, ASSUMPTIONS.md, LEDGER.md, BUILD_STATE.md, requirements.txt, .env.example | done |
| 2 | .gitignore, shop/__init__.py, shop/config.py, shop/timebase.py, shop/db.py, shop/migrations/001_init.sql | done |
| 3 | shop/ledger.py, shop/accounts.py, shop/users.py, shop/auth.py, shop/rates.py, shop/adapters.py | done |
| 4 | shop/crypto/{__init__,base,fake,monero,bitcoin,lightning}.py | done |
| 5 | shop/catalog.py, shop/orders.py, shop/payments.py, shop/payouts.py, shop/disputes.py, shop/deposits.py | done |
| 6 | shop/web/{__init__,server}.py, routes_public.py, routes_account.py, routes_seller.py, routes_moderator.py | done |
| 7 | templates: base, index, product, login, register, account | done |
| 8 | templates: pay, sell, order, moderate; shop/web/static/style.css; shop/cli.py | done |
| 9 | tests: conftest, test_ledger, test_ledger_concurrency, test_users_auth, test_catalog, test_order_flow | done |
| 10 | tests: test_disputes, test_payouts, test_deposits, test_payments, test_crypto_rpc_shapes, test_web | done |
| 11 | tests/test_bitcoin_regtest.py, tests/test_tick.py, ops/backup.sh, ops/crontab.sample, ops/marketplace.service, pytest.ini | done |

## Environment

- Postgres 15 installed via apt; cluster `15/main`, role `market`
  (password `market`), databases `marketplace` and `marketplace_test`.
- Python deps: flask, waitress, psycopg[binary,pool], pytest.
- `bitcoind`: see test results below.

## Test results

**Final run (2026-12-08): `85 passed in 686.40s (0:11:26)` — zero failures.**

- Unit + service + web suites: 83 passed.
- `test_10000_random_operation_sequences`: 1 passed — 10,000 randomized
  ledger operation sequences; after every operation `balance()` matches an
  independent mirror, `statement()` is complete, and `audit()` reports no
  unbalanced or negative accounts. Overdraft attempts, unbalanced legs, and
  duplicate idempotency keys are all rejected.
- `test_bitcoin_regtest_payment_and_payout`: 1 passed — real bitcoind in
  regtest mode; buyer funds a real BTC payment (mined block), adapter confirms
  at 1 conf, order finalized after the dispute window, seller payout sent and
  confirmed on-chain, funds verified via `getreceivedbyaddress`.

Environment note: each sandbox restart needs `pg_ctlcluster 15 main start`;
bitcoind/Postgres are re-installable via apt (see README).

## How to resume

```sh
cd marketplace
pytest                                   # full suite
python -m shop.cli serve                 # dev/prod server on 127.0.0.1:8810
```

If Postgres is not running: `pg_ctlcluster 15 main start`. If the test
database is missing: `pytest` recreates/migrates it automatically
(`tests/conftest.py`).
