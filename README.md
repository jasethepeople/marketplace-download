# MARKETPLACE — multi-vendor crypto shop on one server

An Etsy-style marketplace that runs on a single Linux box with no public
domain. Sellers post a refundable deposit and list products. Buyers fund a
site wallet with crypto and spend it on orders; the order money sits in
escrow until delivery; a moderator settles disputes; the shop takes a fee;
withdrawals pay out in crypto. All money accounting goes through a
double-entry, insert-only Postgres ledger.

## Stack

- Python 3.12, Flask, waitress, psycopg 3, plain SQL migrations. No ORM.
- PostgreSQL 15, one database (`marketplace`).
- Crypto through local daemons: **monero-wallet-rpc** (XMR), **bitcoind**
  (BTC), **LND REST** (LN-BTC). Adapters speak the real RPC protocols.
  Tests use deterministic fake adapters plus wire-shape mock servers; the
  Bitcoin adapter is additionally exercised end-to-end against bitcoind
  regtest when bitcoind is installed.
- Ledger unit: integer USD cents. Crypto amounts are stored as atomic units
  (piconero / satoshi / msat) on the payment and payout rows, converted at
  the rate recorded when the payment was created.

## Quickstart

```sh
# one-time Postgres setup (as a user who can run psql as postgres)
sudo -u postgres psql -c "ALTER USER postgres PASSWORD 'postgres';"
sudo -u postgres createuser market --superuser   # or: CREATE ROLE market LOGIN PASSWORD 'market'
sudo -u postgres createdb -O market marketplace

pip install -r requirements.txt
python -m shop.cli initdb        # creates db if missing, applies migrations
python -m shop.cli set-rate XMR 18000          # USD cents per 1 XMR
python -m shop.cli set-rate BTC 2000000000     # USD cents per 1 BTC
python -m shop.cli seed-demo     # demo users/products in the FAKE test currency
python -m shop.cli serve         # http://127.0.0.1:8810
```

Demo logins (seeded): `moderator / moderator-pass`, `alice / demo-pass`,
`bob / demo-pass`, `carol / demo-pass`. The FAKE currency confirms payments
after two polls (`python -m shop.cli tick` or the payment page polling).

## Ledger model

See `LEDGER.md` for the full contract. Short version: accounts, transactions,
postings. Postings carry non-negative `debit_cents` / `credit_cents`; a
transaction is balanced when its debit total equals its credit total. Every
account balance is non-negative. `post()` refuses unbalanced transactions;
the database re-checks at COMMIT via a deferred constraint trigger.
Invariants: **totals always balance, no account ever goes negative.**

## Layout

```
marketplace/
├── shop/                 application package
│   ├── ledger.py         double-entry core (post/balance/statement/audit)
│   ├── accounts.py       account creation & lookup
│   ├── catalog.py        product listings
│   ├── orders.py         order lifecycle + escrow postings
│   ├── payments.py       inbound crypto payments (deposits)
│   ├── payouts.py        outbound crypto payouts + pending→available
│   ├── disputes.py       dispute opening + moderator resolution
│   ├── deposits.py       seller deposit balance / forfeiture
│   ├── rates.py          USD-cents ↔ crypto atomic conversion
│   ├── adapters.py       adapter registry
│   ├── crypto/           monero, bitcoin, lightning adapters + fake
│   ├── tick.py           background sweeps (expiry, auto-finalize, settle)
│   ├── users.py auth.py  accounts, sessions
│   ├── web/              Flask app + blueprints + templates
│   └── cli.py            initdb/migrate/serve/tick/set-rate/seed-demo/audit
├── tests/                pytest suite (incl. 10,000-sequence ledger test)
├── ops/                  backup script, cron sample, systemd unit
└── ASSUMPTIONS.md LEDGER.md BUILD_STATE.md
```

## Tests

```sh
pytest          # full suite, includes the 10,000-sequence ledger invariant test
pytest tests/test_ledger.py -k ten_thousand -v   # just the big one
```

`tests/test_bitcoin_regtest.py` runs only when a `bitcoind` binary is
available; everything else needs only a local Postgres.

## Operations

- `python -m shop.cli tick` — expire stale payments, auto-complete shipped
  orders, finalize completed orders past the dispute window, settle sent
  payouts. Wire it to cron (`ops/crontab.sample`).
- `ops/backup.sh` — pg_dump + tar.
- `ops/marketplace.service` — systemd unit for the web server.
- `python -m shop.cli audit` — verify ledger invariants on a live database.
