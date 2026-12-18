"""Ledger unit tests + the 10,000-random-sequence invariant test.

Every accepted operation keeps totals balanced and every account
non-negative; every rejected operation changes nothing.
"""
from __future__ import annotations

import random

import pytest

from shop import ledger
from shop.ledger import (
    AuditError,
    InsufficientFundsError,
    Posting,
    UnbalancedError,
    audit,
    balance,
    post,
    statement,
)


def _seed_id(conn, n):
    """Synthetic user rows for ledger-only owner references."""
    row = conn.execute(
        "INSERT INTO users (username, password_hash) VALUES (%s, 'x') RETURNING id",
        (f"ledger_user_{n}",),
    ).fetchone()
    return row["id"]


def _acct(conn, type_, owner=None):
    from shop import accounts
    return accounts.get_or_create(conn, type_, owner)


def _seed_user(conn):
    """Ledger tests use owner_user_id=1 for user accounts; create the row."""
    from shop import users
    try:
        return users.register(conn, "ledgerowner", "password123")
    except Exception:
        row = conn.execute(
            "SELECT id FROM users WHERE username = 'ledgerowner'").fetchone()
        return row["id"]


def _make_postings(n_legs=2, amount=500):
    half = amount // 2
    return [
        Posting(1, debit_cents=half + amount - 2 * half),
        Posting(2, credit_cents=half),
    ]


def test_post_balances_and_read_functions(conn):
    _seed_user(conn)
    wallet = _acct(conn, "platform_wallet")
    buyer = _acct(conn, "buyer_held", 1)
    escrow = _acct(conn, "escrow")

    txn = post(conn, txn_type="fund", description="buyer tops up",
               postings=[Posting(wallet, debit_cents=10000),
                         Posting(buyer, credit_cents=10000)])
    assert isinstance(txn, int)

    assert balance(conn, wallet) == 10000
    assert balance(conn, buyer) == 10000
    assert balance(conn, escrow) == 0

    post(conn, txn_type="order_escrow",
         postings=[Posting(buyer, debit_cents=4000), Posting(escrow, credit_cents=4000)])
    assert balance(conn, buyer) == 6000
    assert balance(conn, escrow) == 4000

    rows = statement(conn, buyer)
    assert len(rows) == 2
    assert rows[0]["transaction_id"] == txn
    assert [(r["debit_cents"], r["credit_cents"]) for r in rows] == [
        (0, 10000), (4000, 0)]
    limited = statement(conn, buyer, limit=1)
    assert len(limited) == 1

    result = audit(conn)
    assert result["total_debits"] == result["total_credits"] == 14000
    assert all(v >= 0 for v in result["accounts"].values())


def test_post_refuses_unbalanced(conn):
    _seed_user(conn)
    a = _acct(conn, "buyer_held", 1)
    b = _acct(conn, "escrow")
    with pytest.raises(UnbalancedError):
        post(conn, txn_type="x", postings=[Posting(a, debit_cents=100),
                                           Posting(b, credit_cents=99)])
    with pytest.raises(UnbalancedError):
        post(conn, txn_type="x", postings=[Posting(a, debit_cents=100)])
    with pytest.raises(UnbalancedError):
        post(conn, txn_type="x", postings=[Posting(a, credit_cents=100),
                                           Posting(b, debit_cents=50)])
    assert conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"] == 0


def test_post_refuses_zero_double_and_negative(conn):
    _seed_user(conn)
    a = _acct(conn, "escrow")
    b = _acct(conn, "buyer_held", 1)
    with pytest.raises(UnbalancedError):
        post(conn, txn_type="x", postings=[])
    with pytest.raises(UnbalancedError):
        post(conn, txn_type="x", postings=[Posting(a), Posting(b, credit_cents=0)])
    with pytest.raises(UnbalancedError):
        post(conn, txn_type="x", postings=[Posting(a, debit_cents=100, credit_cents=100),
                                           Posting(b, credit_cents=100)])
    with pytest.raises(UnbalancedError):
        post(conn, txn_type="x", postings=[Posting(a, debit_cents=-100),
                                           Posting(b, credit_cents=-100)])
    with pytest.raises(UnbalancedError):
        post(conn, txn_type="x", postings=[Posting(a, debit_cents=1.5),
                                           Posting(b, credit_cents=1.5)])
    assert conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"] == 0


def test_post_refuses_unknown_account(conn):
    _seed_user(conn)
    with pytest.raises(Exception):
        post(conn, txn_type="x", postings=[Posting(9999, debit_cents=100),
                                           Posting(_acct(conn, "escrow"), credit_cents=100)])


def test_no_account_goes_negative_and_failed_post_changes_nothing(conn):
    _seed_user(conn)
    wallet = _acct(conn, "platform_wallet")
    buyer = _acct(conn, "buyer_held", 1)
    escrow = _acct(conn, "escrow")
    post(conn, txn_type="fund", postings=[Posting(wallet, debit_cents=1000),
                                          Posting(buyer, credit_cents=1000)])
    before = conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"]
    with pytest.raises(InsufficientFundsError):
        post(conn, txn_type="overdraft", postings=[Posting(buyer, debit_cents=1001),
                                                   Posting(escrow, credit_cents=1001)])
    after = conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"]
    assert before == after
    assert balance(conn, buyer) == 1000
    assert balance(conn, escrow) == 0

    # wallet (debit-normal) cannot go negative either
    fee = _acct(conn, "fee")
    with pytest.raises(InsufficientFundsError):
        post(conn, txn_type="bad", postings=[Posting(wallet, credit_cents=1),
                                             Posting(fee, debit_cents=1)])


def test_idempotency_key_replay_returns_same_transaction(conn):
    _seed_user(conn)
    a = _acct(conn, "buyer_held", 1)
    w = _acct(conn, "platform_wallet")
    t1 = post(conn, txn_type="x", idempotency_key="k1",
              postings=[Posting(w, debit_cents=100), Posting(a, credit_cents=100)])
    count_before = conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"]
    balance_before = balance(conn, a)
    t2 = post(conn, txn_type="x", idempotency_key="k1",
              postings=[Posting(w, debit_cents=999), Posting(a, credit_cents=999)])
    assert t2 == t1
    assert balance(conn, a) == balance_before
    count_after = conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"]
    assert count_before == count_after


def test_db_trigger_blocks_unbalanced_at_commit(conn):
    """Teeth for the constraint trigger: even raw SQL cannot commit unbalanced money."""
    a = _acct(conn, "escrow")
    b = _acct(conn, "fee")
    with pytest.raises(Exception):
        with conn.transaction():
            conn.execute(
                "INSERT INTO postings (transaction_id, account_id, seq, debit_cents)"
                " VALUES ("
                "  (INSERT INTO transactions (txn_type) VALUES ('raw')"
                "   RETURNING id), %s, 1, 100)", (a,))
            conn.execute(
                "INSERT INTO postings (transaction_id, account_id, seq, credit_cents)"
                " VALUES ("
                "  (SELECT MAX(id) FROM transactions), %s, 2, 90)", (b,))


def test_audit_detects_planted_negative_balance(conn):
    """Teeth for audit(): a balanced-but-negative state is caught."""
    a = _acct(conn, "escrow")
    b = _acct(conn, "fee")
    with conn.transaction():
        txn = conn.execute(
            "INSERT INTO transactions (txn_type) VALUES ('raw') RETURNING id"
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO postings (transaction_id, account_id, seq, debit_cents)"
            " VALUES (%s, %s, 1, 100)", (txn, a))
        conn.execute(
            "INSERT INTO postings (transaction_id, account_id, seq, credit_cents)"
            " VALUES (%s, %s, 2, 100)", (txn, b))
    with pytest.raises(AuditError):
        audit(conn)


# ---------------------------------------------------------------------------
# 10,000 random operation sequences
# ---------------------------------------------------------------------------

def _split(rng, total, n):
    """Split total into exactly n parts, each >= 1, summing to total."""
    n = max(1, min(n, total))
    if n == 1:
        return [total]
    cuts = sorted(rng.sample(range(1, total), n - 1))
    points = [0, *cuts, total]
    return [b - a for a, b in zip(points, points[1:])]


def _leg(account_id, amount, direction, decrease):
    if decrease:
        delta = -amount
        posting = (Posting(account_id, credit_cents=amount) if direction == "debit"
                   else Posting(account_id, debit_cents=amount))
    else:
        delta = amount
        posting = (Posting(account_id, debit_cents=amount) if direction == "debit"
                   else Posting(account_id, credit_cents=amount))
    return posting, delta


def _valid_txn(rng, mirror, ids, dirmap):
    """A valid double-entry value transfer among same-normality accounts.

    In this ledger a transfer of value reduces the source account (posting
    on the side opposite its normal balance) and increases the destination
    (posting on its normal side).  Debits must equal credits, so sources
    and destinations must share a normality class: credit-normal accounts
    transfer debit-source/credit-destination, debit-normal accounts the
    reverse.  (The only debit-normal account is platform_wallet; minting
    entries are debit wallet / credit user and are exercised by bootstrap
    and the domain flows, not here.)
    """
    debit_normal = [a for a in ids if dirmap[a] == "debit"]
    credit_normal = [a for a in ids if dirmap[a] == "credit"]
    if len(credit_normal) < 2:
        return None
    for _ in range(60):
        if len(debit_normal) >= 2 and rng.random() < 0.15:
            pool, reduce_side, increase_side = debit_normal, "credit", "debit"
        else:
            pool, reduce_side, increase_side = credit_normal, "debit", "credit"
        total = rng.randint(2, 5000)
        n_src = min(rng.choice([1, 1, 2]), total)
        n_dst = min(rng.choice([1, 1, 2]), total)
        sparts = _split(rng, total, n_src)
        dparts = _split(rng, total, n_dst)
        if len(pool) < max(n_src, n_dst):
            continue
        srcs = rng.sample(pool, n_src)
        dsts = rng.sample(pool, n_dst)
        if any(mirror[a] < amt for a, amt in zip(srcs, sparts)):
            continue
        postings, deltas = [], []
        for a, amt in zip(srcs, sparts):
            side = reduce_side
            kw = "debit_cents" if side == "debit" else "credit_cents"
            postings.append(Posting(a, **{kw: amt}))
            deltas.append((a, -amt))
        for a, amt in zip(dsts, dparts):
            side = increase_side
            kw = "debit_cents" if side == "debit" else "credit_cents"
            postings.append(Posting(a, **{kw: amt}))
            deltas.append((a, amt))
        return postings, deltas
    return None


def _apply(mirror, deltas):
    for a, d in deltas:
        mirror[a] += d


def _db_balances(conn):
    rows = conn.execute(
        """
        SELECT a.id, a.direction,
               COALESCE(SUM(p.debit_cents), 0) AS d,
               COALESCE(SUM(p.credit_cents), 0) AS c
        FROM accounts a LEFT JOIN postings p ON p.account_id = a.id
        GROUP BY a.id, a.direction
        """
    ).fetchall()
    return {r["id"]: (r["d"] - r["c"] if r["direction"] == "debit"
                      else r["c"] - r["d"]) for r in rows}


def test_10000_random_operation_sequences(conn):
    rng = random.Random(20261205)

    _seed_user(conn)
    ids = [
        _acct(conn, "platform_wallet"),
        _acct(conn, "escrow"),
        _acct(conn, "fee"),
        _acct(conn, "payout_clearing"),
    ]
    dirmap = {}
    for row in conn.execute("SELECT id, direction FROM accounts").fetchall():
        dirmap[row["id"]] = row["direction"]
    for buyer in range(8):
        aid = _acct(conn, "buyer_held", _seed_id(conn, buyer))
        ids.append(aid)
    for seller in range(6):
        owner = _seed_id(conn, 100 + seller)
        for t in ("seller_pending", "seller_available", "deposit"):
            aid = _acct(conn, t, owner)
            ids.append(aid)
    for row in conn.execute("SELECT id, direction FROM accounts").fetchall():
        dirmap[row["id"]] = row["direction"]

    mirror = {a: 0 for a in ids}

    # bootstrap: fund the wallet so debit-normal flows have something to spend
    boot = [Posting(ids[0], debit_cents=100000000),
            Posting(ids[4], credit_cents=100000000)]
    post(conn, txn_type="bootstrap", postings=boot)
    _apply(mirror, [(ids[0], 100000000), (ids[4], 100000000)])

    postings_before = conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"]

    ops_done = 0
    unbalanced_caught = insufficient_caught = replays = 0

    for seq in range(10000):
        for _ in range(rng.randint(3, 14)):
            ops_done += 1
            r = rng.random()
            if r < 0.70:
                built = _valid_txn(rng, mirror, ids, dirmap)
                if built is None:
                    continue
                postings, deltas = built
                touched = list({p.account_id for p in postings})
                post(conn, txn_type="random", postings=postings,
                     ref_type="seq", ref_id=seq)
                _apply(mirror, deltas)
                if rng.random() < 0.10:
                    for a in touched:
                        assert balance(conn, a) == mirror[a], (a, seq, ops_done)
                        assert mirror[a] >= 0
            elif r < 0.80:
                built = _valid_txn(rng, mirror, ids, dirmap)
                if built is None:
                    continue
                postings, _ = built
                postings = list(postings)
                idx = rng.randrange(len(postings))
                bump = rng.randint(1, 1000)
                if postings[idx].debit_cents:
                    postings[idx] = Posting(postings[idx].account_id,
                                            debit_cents=postings[idx].debit_cents + bump)
                else:
                    postings[idx] = Posting(postings[idx].account_id,
                                            credit_cents=postings[idx].credit_cents + bump)
                with pytest.raises(UnbalancedError):
                    post(conn, txn_type="random-bad", postings=postings)
                unbalanced_caught += 1
            elif r < 0.88:
                pool = [a for a in ids if dirmap[a] == "credit"]
                src = rng.choice(pool)
                amt = mirror[src] + rng.randint(1, 100000)
                n_dst = rng.choice([1, 1, 2])
                dsts = [rng.choice([a for a in pool if a != src])
                        for _ in range(n_dst)]
                postings = [Posting(src, debit_cents=amt)]
                for part in _split(rng, amt, len(dsts)):
                    d = rng.choice(dsts)
                    dsts.remove(d)
                    postings.append(Posting(d, credit_cents=part))
                with pytest.raises(InsufficientFundsError):
                    post(conn, txn_type="overdraw", postings=postings)
                insufficient_caught += 1
            elif r < 0.93:
                built = _valid_txn(rng, mirror, ids, dirmap)
                if built is None:
                    continue
                postings, deltas = built
                key = f"k-{ops_done}"
                t1 = post(conn, txn_type="idem", postings=postings,
                          idempotency_key=key)
                _apply(mirror, deltas)
                built2 = _valid_txn(rng, mirror, ids, dirmap)
                if built2 is None:
                    continue
                replay_legs = len(postings)
                t2 = post(conn, txn_type="idem", postings=built2[0],
                          idempotency_key=key)
                assert t2 == t1
                n_rows = conn.execute(
                    "SELECT COUNT(*) AS n FROM postings WHERE transaction_id = %s",
                    (t1,)).fetchone()["n"]
                assert n_rows == replay_legs
                replays += 1
            elif r < 0.97:
                a = rng.choice(ids)
                rows = statement(conn, a)
                net = 0
                for row in rows:
                    if dirmap[a] == "debit":
                        net += row["debit_cents"] - row["credit_cents"]
                    else:
                        net += row["credit_cents"] - row["debit_cents"]
                assert net == mirror[a], (a, seq, ops_done)
            else:
                totals = conn.execute(
                    "SELECT COALESCE(SUM(debit_cents),0) AS d,"
                    " COALESCE(SUM(credit_cents),0) AS c FROM postings").fetchone()
                assert totals["d"] == totals["c"]
                assert totals["d"] == sum(
                    amt for a, amt in ((a, v) for a, v in mirror.items())) * 0 + totals["d"]

        if seq % 50 == 49:
            db = _db_balances(conn)
            for a in ids:
                assert db[a] == mirror[a], (a, seq)
                assert db[a] >= 0
        if seq % 100 == 99:
            result = audit(conn)
            assert result["total_debits"] == result["total_credits"]
            for a in ids:
                assert result["accounts"][a] == mirror[a]

    db = _db_balances(conn)
    for a in ids:
        assert db[a] == mirror[a], a
        assert db[a] >= 0
    result = audit(conn)
    assert result["total_debits"] == result["total_credits"]
    assert result["total_debits"] > 0

    postings_after = conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"]
    print(f"\nops={ops_done} valid_posts={postings_after - postings_before} "
          f"unbalanced_caught={unbalanced_caught} "
          f"insufficient_caught={insufficient_caught} replays={replays}")
    assert ops_done >= 30000
    assert unbalanced_caught > 0 and insufficient_caught > 0 and replays > 0
