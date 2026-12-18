# LEDGER.md — double-entry contract

## Tables

- `accounts(id, type, owner_user_id, direction, allow_negative)` —
  `direction` is the account's normal side. Insert-only.
- `transactions(id, txn_type, description, ref_type, ref_id,
  idempotency_key UNIQUE, created_at)` — one row per atomic money event.
  Insert-only.
- `postings(id, transaction_id, account_id, seq, debit_cents, credit_cents,
  created_at)` — each posting carries **exactly one** of debit/credit as a
  positive integer. Insert-only.

## Conventions

- Balance of a debit-normal account = Σdebits − Σcredits.
- Balance of a credit-normal account = Σcredits − Σdebits.
- A transaction is **balanced** iff Σdebits == Σcredits over its postings.
- Every account balance must be **≥ 0** (`allow_negative` is false for all
  built-in types).

| account | direction | owner | meaning |
|---|---|---|---|
| `platform_wallet` | debit | — | USD value of crypto actually held by the shop |
| `escrow` | credit | — | order funds held until delivery/dispute resolution |
| `buyer_held` | credit | buyer | buyer's site wallet balance |
| `seller_pending` | credit | seller | settled sales awaiting withdrawal |
| `seller_available` | credit | seller | withdrawable sales |
| `deposit` | credit | seller | refundable seller deposit |
| `fee` | credit | — | shop fee income |
| `payout_clearing` | credit | — | payouts sent, awaiting chain confirmation |

## Invariants (checked by `ledger.audit()`)

1. **Totals always balance:** Σdebits == Σcredits across all postings.
2. **No account goes negative:** every account's direction-adjusted net ≥ 0.
3. Everything above holds after every operation, under concurrency.

## Enforcement layers

1. `post()` validates posting shapes and balance in Python before touching
   SQL.
2. `post()` runs inside one transaction guarded by
   `pg_advisory_xact_lock` — postings serialize, so balance checks cannot
   race.
3. After inserting, `post()` re-reads every touched account's net and
   refuses the transaction if any non-`allow_negative` account would go
   negative (whole transaction rolls back).
4. A deferred constraint trigger (`postings_balanced`) re-checks
   debit/credit equality at COMMIT — an unbalanced transaction cannot be
   committed even by raw SQL.
5. `ledger.audit(conn)` recomputes everything from scratch and raises
   `AuditError` on any violation. Used by tests, `/moderate`, and
   `cli audit`.

## Money flows (postings in balance-delta form)

| event | postings |
|---|---|
| deposit confirmed | `platform_wallet` +, `buyer_held` + (or `deposit` +) |
| order placed | `buyer_held` −, `escrow` + |
| finalize (delivery) | `escrow` −, `seller_pending` +, `fee` + |
| pending → available | `seller_pending` −, `seller_available` + |
| payout requested | source −, `payout_clearing` + |
| payout confirmed | `payout_clearing` −, `platform_wallet` − |
| payout failed (reversal) | `payout_clearing` −, source + |
| refund to buyer | `escrow` −, `buyer_held` + |
| deposit forfeit to buyer | `deposit` −, `buyer_held` + |
| fee sweep | `fee` −, then payout flow |

## API

```python
ledger.post(conn, txn_type=..., description=..., ref_type=..., ref_id=...,
            postings=[Posting(acct, debit_cents=..) | Posting(acct, credit_cents=..)],
            idempotency_key=...) -> transaction_id
ledger.balance(conn, account_id) -> int
ledger.statement(conn, account_id, limit=100) -> list[dict]
ledger.audit(conn) -> dict   # raises AuditError
```
