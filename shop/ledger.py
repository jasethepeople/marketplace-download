"""Double-entry ledger. Like a bank's: accounts, transactions, postings.

Invariants (enforced here and by the database):
  * Every transaction balances: SUM(debit_cents) == SUM(credit_cents).
  * No account's balance goes negative (unless allow_negative is set).
  * Money rows are insert-only; balances are computed, never stored.

Conventions: an account's `direction` says which posting side increases it.
`platform_wallet` is debit-normal (an asset, the coins we hold); every
liability/income account (buyer_held, seller_pending, seller_available,
deposit, fee, payout_clearing, escrow) is credit-normal. A posting's
debit/credit columns are never negative; a "balance decrease" is a posting
on the off side.
"""
from __future__ import annotations

from dataclasses import dataclass

import psycopg

LOCK_KEY = "shop_ledger"


class LedgerError(Exception):
    pass


class UnbalancedError(LedgerError):
    pass


class InsufficientFundsError(LedgerError):
    pass


class NoSuchAccountError(LedgerError):
    pass


class AuditError(LedgerError):
    pass


@dataclass(frozen=True)
class Posting:
    account_id: int
    debit_cents: int = 0
    credit_cents: int = 0


def _validate(postings: list[Posting]) -> int:
    if not postings:
        raise UnbalancedError("transaction has no postings")
    total_debit = total_credit = 0
    for p in postings:
        if not isinstance(p.account_id, int) or isinstance(p.account_id, bool):
            raise UnbalancedError("account_id must be an integer")
        for name in ("debit_cents", "credit_cents"):
            value = getattr(p, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise UnbalancedError(f"{name} must be a non-negative integer")
        if p.debit_cents > 0 and p.credit_cents > 0:
            raise UnbalancedError("a posting cannot be both debit and credit")
        if p.debit_cents == 0 and p.credit_cents == 0:
            raise UnbalancedError("a posting cannot be zero")
        total_debit += p.debit_cents
        total_credit += p.credit_cents
    if total_debit != total_credit:
        raise UnbalancedError(
            f"unbalanced transaction: debits {total_debit} != credits {total_credit}"
        )
    if total_debit <= 0:
        raise UnbalancedError("zero-value transaction")
    return total_debit


def post(
    conn: psycopg.Connection,
    *,
    txn_type: str,
    description: str = "",
    ref_type: str | None = None,
    ref_id: int | None = None,
    postings: list[Posting],
    idempotency_key: str | None = None,
) -> int:
    """Post one balanced transaction. Refuses unbalanced input and any
    posting that would drive a non-negative account below zero.

    Runs inside its own transaction (or a savepoint if the caller already
    has one open). Serializes on an advisory lock so balance checks are
    race-free. Returns the transaction id; with an idempotency_key, replays
    return the original transaction id without posting again.
    """
    _validate(postings)
    account_ids = [p.account_id for p in postings]
    debits = [p.debit_cents for p in postings]
    credits = [p.credit_cents for p in postings]
    with conn.transaction():
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (LOCK_KEY,))
        cur.execute(
            """
            WITH t AS (
                INSERT INTO transactions
                    (txn_type, description, ref_type, ref_id, idempotency_key)
                VALUES (%(txn_type)s, %(description)s, %(ref_type)s,
                        %(ref_id)s, %(idem)s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id
            ), ins AS (
                INSERT INTO postings
                    (transaction_id, account_id, seq, debit_cents, credit_cents)
                SELECT t.id, leg.account_id, leg.seq, leg.debit, leg.credit
                FROM t,
                     unnest(%(accounts)s::bigint[], %(debits)s::bigint[],
                            %(credits)s::bigint[])
                     WITH ORDINALITY AS leg(account_id, debit, credit, seq)
                RETURNING account_id
            )
            SELECT (SELECT id FROM t) AS txn_id
            """,
            {
                "txn_type": txn_type,
                "description": description,
                "ref_type": ref_type,
                "ref_id": ref_id,
                "idem": idempotency_key,
                "accounts": account_ids,
                "debits": debits,
                "credits": credits,
            },
        )
        txn_id = cur.fetchone()["txn_id"]
        if txn_id is None:
            # Idempotent replay: return the original transaction id.
            cur.execute(
                "SELECT id FROM transactions WHERE idempotency_key = %s",
                (idempotency_key,),
            )
            return cur.fetchone()["id"]
        cur.execute(
            """
            SELECT p.account_id,
                   CASE a.direction WHEN 'debit'
                        THEN SUM(p.debit_cents) - SUM(p.credit_cents)
                        ELSE SUM(p.credit_cents) - SUM(p.debit_cents) END AS net,
                   a.allow_negative
            FROM postings p JOIN accounts a ON a.id = p.account_id
            WHERE p.account_id = ANY(%(accounts)s)
            GROUP BY p.account_id, a.direction, a.allow_negative
            HAVING CASE a.direction WHEN 'debit'
                        THEN SUM(p.debit_cents) - SUM(p.credit_cents)
                        ELSE SUM(p.credit_cents) - SUM(p.debit_cents) END < 0
            """,
            {"accounts": sorted(set(account_ids))},
        )
        offenders = cur.fetchall()
        if offenders:
            offender = offenders[0]
            raise InsufficientFundsError(
                f"account {offender['account_id']} would go negative "
                f"(net {offender['net']})"
            )
    return txn_id


def balance(conn: psycopg.Connection, account_id: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(
            CASE a.direction WHEN 'debit'
                 THEN SUM(p.debit_cents) - SUM(p.credit_cents)
                 ELSE SUM(p.credit_cents) - SUM(p.debit_cents) END, 0) AS net
        FROM accounts a LEFT JOIN postings p ON p.account_id = a.id
        WHERE a.id = %s
        GROUP BY a.direction
        """,
        (account_id,),
    ).fetchone()
    if row is None:
        raise NoSuchAccountError(f"account {account_id} does not exist")
    # SUM(bigint) comes back as NUMERIC/Decimal; the ledger API is plain ints.
    return int(row["net"])


def statement(
    conn: psycopg.Connection, account_id: int, limit: int | None = None
) -> list[dict]:
    query = """
        SELECT p.transaction_id, t.txn_type, t.description, t.ref_type,
               t.ref_id, t.created_at, p.seq, p.debit_cents, p.credit_cents
        FROM postings p JOIN transactions t ON t.id = p.transaction_id
        WHERE p.account_id = %s
        ORDER BY p.transaction_id, p.seq
    """
    params: tuple = (account_id,)
    if limit is not None:
        query += " LIMIT %s"
        params = (account_id, limit)
    return conn.execute(query, params).fetchall()


def audit(conn: psycopg.Connection) -> dict:
    """Verify both global invariants; raise AuditError on any violation."""
    violations = []
    accounts = conn.execute(
        """
        SELECT a.id, a.type, a.owner_user_id, a.direction, a.allow_negative,
               COALESCE(SUM(p.debit_cents), 0) AS debits,
               COALESCE(SUM(p.credit_cents), 0) AS credits
        FROM accounts a LEFT JOIN postings p ON p.account_id = a.id
        GROUP BY a.id, a.type, a.owner_user_id, a.direction, a.allow_negative
        ORDER BY a.id
        """
    ).fetchall()
    result = {"accounts": {}, "total_debits": 0, "total_credits": 0}
    total_signed = 0
    for row in accounts:
        if row["direction"] == "debit":
            net = row["debits"] - row["credits"]
        else:
            net = row["credits"] - row["debits"]
        result["accounts"][row["id"]] = net
        total_signed += net if row["direction"] == "debit" else -net
        if net < 0 and not row["allow_negative"]:
            violations.append(
                f"account {row['id']} ({row['type']}) has negative balance {net}"
            )
    totals = conn.execute(
        "SELECT COALESCE(SUM(debit_cents), 0) AS d, "
        "COALESCE(SUM(credit_cents), 0) AS c FROM postings"
    ).fetchone()
    result["total_debits"] = totals["d"]
    result["total_credits"] = totals["c"]
    if totals["d"] != totals["c"]:
        violations.append(
            f"totals do not balance: debits {totals['d']} != credits {totals['c']}"
        )
    if total_signed != 0:
        violations.append(f"signed account nets sum to {total_signed}, not 0")
    if violations:
        raise AuditError("; ".join(violations))
    return result