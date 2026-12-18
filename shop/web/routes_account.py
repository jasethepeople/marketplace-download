"""Buyer/seller account page: wallet, deposits, withdrawals, activity."""
from __future__ import annotations

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from .. import accounts, ledger, orders, payouts, rates, timebase, users
from ..adapters import AdapterError
from .server import login_required, parse_cents

bp = Blueprint("account", __name__)


@bp.get("/account")
@login_required
def account():
    user_id = g.user["id"]
    balances = accounts.balances_for_user(g.conn, user_id)
    buyer_orders = orders.list_for_buyer(g.conn, user_id)
    seller_orders = []
    profile = None
    if g.user["is_seller"]:
        profile = g.conn.execute(
            "SELECT * FROM seller_profiles WHERE user_id = %s", (user_id,)
        ).fetchone()
        seller_orders = orders.list_for_seller(g.conn, user_id)
    my_payouts = payouts.list_for_user(g.conn, user_id)
    activity = accounts.recent_activity(g.conn, user_id, limit=25)
    currencies = g.adapters.currencies()
    rate_map = rates.list(g.conn)
    return render_template(
        "account.html",
        balances=balances,
        buyer_orders=buyer_orders,
        seller_orders=seller_orders,
        profile=profile,
        payouts=my_payouts,
        activity=activity,
        currencies=currencies,
        rates=rate_map,
    )


@bp.post("/account/deposit")
@login_required
def deposit():
    from .. import payments

    target = request.form.get("target", "buyer_held")
    if target not in ("buyer_held", "deposit"):
        flash("unknown deposit target", "error")
        return redirect(url_for("account.account"))
    if target == "deposit" and not g.user["is_seller"]:
        flash("become a seller before funding a deposit", "error")
        return redirect(url_for("account.account"))
    try:
        usd_cents = parse_cents(request.form.get("amount_usd", ""))
        payment_id = payments.create(
            g.conn,
            user_id=g.user["id"],
            target_type=target,
            currency=request.form.get("currency", ""),
            usd_cents=usd_cents,
            adapters=g.adapters,
            ttl_hours=_settings_hours(),
            now=timebase.now(),
        )
    except (ValueError, Exception) as exc:
        flash(str(exc), "error")
        return redirect(url_for("account.account"))
    return redirect(url_for("main.pay", payment_id=payment_id))


def _settings_hours():
    from .. import config as config_mod

    return config_mod.settings.payment_ttl_hours


@bp.post("/account/withdraw")
@login_required
def withdraw():
    try:
        usd_cents = parse_cents(request.form.get("amount_usd", ""))
        result = payouts.request(
            g.conn,
            user_id=g.user["id"],
            source_type=request.form.get("source", "buyer_held"),
            usd_cents=usd_cents,
            currency=request.form.get("currency", ""),
            destination=(request.form.get("destination") or "").strip(),
            adapters=g.adapters,
            now=timebase.now(),
        )
    except (ValueError, payouts.PayoutError, AdapterError, ledger.LedgerError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("account.account"))
    if result["status"] == "failed":
        flash(f"payout failed, funds returned to balance: {result['error']}", "error")
    else:
        flash(
            f"payout sent ({result['currency']}); txid {result['txid'] or 'pending'}",
            "ok",
        )
    return redirect(url_for("account.account"))


@bp.post("/account/pending-to-available")
@login_required
def pending_to_available():
    try:
        usd_cents = parse_cents(request.form.get("amount_usd", ""))
        payouts.move_pending_to_available(
            g.conn, seller_id=g.user["id"], usd_cents=usd_cents
        )
    except (ValueError, ledger.LedgerError, payouts.PayoutError) as exc:
        flash(str(exc), "error")
    else:
        flash("moved to available balance", "ok")
    return redirect(url_for("account.account"))