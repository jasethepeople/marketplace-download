# ASSUMPTIONS

Every decision taken without asking, recorded here.

1. **Framework: Flask + Jinja templates + psycopg 3, waitress as the
   production server.** Plain, boring, single-server. No ORM, no API
   framework — raw SQL and server-rendered HTML with one JSON polling
   endpoint for payment status.
2. **Ledger unit is USD cents (integer).** Crypto amounts are stored as
   atomic units (XMR: piconero, BTC: satoshi, LN: msat) on the payment and
   payout rows alongside the rate used at creation. The ledger itself never
   holds fractional or non-USD values.
3. **Two internal counterpart accounts beyond the six requested types.**
   Double entry needs every debit matched by a credit, so two system
   accounts exist: `platform_wallet` (debit-normal asset — the crypto
   actually held by the shop) and `escrow` (credit-normal — funds held for
   in-flight orders). The six requested account types behave exactly as
   named: `buyer_held`, `seller_pending`, `seller_available`, `deposit`,
   `fee`, `payout_clearing`.
4. **Buyers fund a site wallet; orders draw from it.** A deposit payment
   credits `buyer_held`. Placing an order moves the total from `buyer_held`
   into `escrow` (money held until delivery). Delivery confirmation starts
   the dispute window; finalization moves `escrow` → `seller_pending` +
   `fee`. This is simpler and at least as safe as per-order on-chain
   payments, and it makes refunds a ledger hop instead of a new on-chain
   payment.
5. **One order = one seller, one product line qty.** Multi-seller carts are
   multiple orders. `order_items` supports several items per order for
   future carts; the UI creates one-item orders.
6. **Fee math:** `fee_cents = total * fee_bps // 10000` (floor), remainder
   to the seller. On split disputes the fee is taken from the seller's
   share only.
7. **Append-only scope.** `accounts`, `transactions`, `postings` are
   insert-only — no code path UPDATEs or DELETEs them. Workflow tables
   (orders, payments, payouts, disputes, products) carry status fields and
   are updated by guarded `UPDATE ... WHERE status = ...` transitions.
8. **No-negativity is enforced in `post()`** (inside the posting
   transaction, under a Postgres advisory lock that serializes postings) —
   balanced-ness is additionally enforced by a deferred constraint trigger
   at the database level, so no SQL path can commit an unbalanced
   transaction even by bypassing the app.
9. **Idempotency keys:** if `post()` is called twice with the same key it
   returns the first transaction id and posts nothing. The caller owns key
   uniqueness semantics.
10. **Dispute model:** one dispute per order, moderator decisions are
    final. Outcomes: `release_seller`, `refund_buyer`, `split` (percent to
    buyer). The moderator may additionally order a `penalty_from_deposit`
    — forfeiture from the seller's deposit account paid to the buyer —
    which is what makes the deposit bite.
11. **Deposits:** a flat global minimum (`DEPOSIT_MIN_CENTS`, default
    $100). Listings can be created/reactivated only while the seller's
    deposit balance meets the minimum. Deposit refunds go through the
    normal payout flow and are blocked while the seller has active listings
    or open orders.
12. **Rates are manual.** A `rates` table maps currency → USD cents per
    unit, updated by `cli set-rate` or the moderator page. No live price
    feed (the server has no public domain; a feed can be added behind
    `rates.set`). The shop carries FX risk between deposit and payout —
    accepted for a single-operator shop.
13. **Payment confirmation:** a payment confirms when received atomic
    amount ≥ expected (overpay is fine, credited at the agreed USD value;
    underpay stays pending until expiry, then is marked expired with no
    ledger movement). XMR needs 10 confirmations, BTC 3, LN settles
    instantly.
14. **Lightning payouts are synchronous.** LND's `/v1/channels/transactions`
    call returns after the payment settles, so an LN payout is marked
    confirmed immediately on send. XMR/BTC payouts move through
    `payout_clearing` and are settled later by `tick`.
15. **Adapters are real RPC clients; tests fake the daemons.**
    `monero-wallet-rpc` JSON-RPC, bitcoind JSON-RPC (with HTTP basic auth),
    LND REST (macaroon header). Tests pin the wire shapes with local mock
    servers, and `tests/test_bitcoin_regtest.py` runs the Bitcoin adapter
    against a real regtest node when one is available. Monero/LND have no
    Debian package, so they are validated against the wire-shape mocks.
16. **The FAKE currency is always registered** (1 FAKE unit = $1, confirms
    after 2 polls) so the shop is demoable and testable with no daemons.
17. **Auth:** username + password (scrypt via stdlib `hashlib`, parameters
    stored in the hash), DB-backed session tokens in an HttpOnly cookie,
    per-session CSRF token checked on every authenticated POST.
18. **Binding:** the server binds `127.0.0.1:8810` by default (no public
    domain). HOST/PORT come from the environment.
19. **Dev database role is superuser-capable-friendly but not required:**
    tests run as role `market` (database owner). Nothing in the suite needs
    superuser.
20. **Stock restores on refund/cancel** — refunded or cancelled order
    quantities go back to product stock. Physical-goods nuances are out of
    scope.
21. **Ship safety net:** shipped orders auto-complete after
    `SHIP_AUTO_COMPLETE_HOURS` (default 336 = 14 days) so a vanished buyer
    can't strand a seller's money forever.
