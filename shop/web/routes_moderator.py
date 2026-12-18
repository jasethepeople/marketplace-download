"""Moderator console: disputes, force-finalize, rates, fee sweep."""
from __future__ import annotations

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from .. import config, disputes, ledger, orders, payouts, rates, timebase
from ..adapters import AdapterError
from .server import moderator_required, parse_cents

bp = Blueprint("moderate", __name__)


@bp.get("/moderate")
@moderator_required
def moderate():
    open_disputes = disputes.list_open(g.conn)
    completed = orders.list_completed(g.conn)
    fee_account = None
    fee_balance = None
    audit_ok = True
    audit_error = ""
    try:
        fee_account = g.conn.execute(
            "SELECT id FROM accounts WHERE type = 'fee' AND owner_user_id IS NULL"
        ).fetchone()
        if fee_account:
            fee_balance = ledger.balance(g.conn, fee_account["id"])
        ledger.audit(g.conn)
    except ledger.AuditError as exc:
        audit_ok = False
        audit_error = str(exc)
    return render_template(
        "moderate.html",
        disputes=open_disputes,
        completed=completed,
        fee_balance=fee_balance,
        currencies=g.adapters.currencies(),
        rates=rates.list(g.conn),
        audit_ok=audit_ok,
        audit_error=audit_error,
    )


@bp.post("/moderate/disputes/<int:dispute_id>/resolve")
@moderator_required
def resolve(dispute_id):
    outcome = request.form.get("outcome", "")
    split_pct = request.form.get("split_buyer_pct", "")
    penalty = request.form.get("penalty_from_deposit_usd", "")
    note = (request.form.get("note") or "").strip()
    try:
        disputes.resolve(
            g.conn,
            dispute_id,
            moderator_id=g.user["id"],
            outcome=outcome,
            split_buyer_pct=int(split_pct) if split_pct else None,
            penalty_from_deposit_cents=parse_cents(penalty) if penalty else 0,
            note=note,
            now=timebase.now(),
        )
    except (disputes.DisputeError, ValueError, ledger.LedgerError) as exc:
        flash(str(exc), "error")
    else:
        flash("dispute resolved", "ok")
    return redirect(url_for("moderate.moderate"))


@bp.post("/moderate/orders/<int:order_id>/force-finalize")
@moderator_required
def force_finalize(order_id):
    try:
        orders.finalize(g.conn, order_id, now=timebase.now(), force=True)
    except (orders.OrderError, ledger.LedgerError) as exc:
        flash(str(exc), "error")
    else:
        flash("order finalized", "ok")
    return redirect(url_for("moderate.moderate"))


@bp.post("/moderate/rates")
@moderator_required
def set_rate():
    currency = (request.form.get("currency") or "").strip().upper()
    value = (request.form.get("usd_per_unit") or "").strip()
    try:
        rates.set_rate(g.conn, currency, value)
    except rates.RateError as exc:
        flash(str(exc), "error")
    else:
        flash(f"rate for {currency} updated", "ok")
    return redirect(url_for("moderate.moderate"))


@bp.post("/moderate/sweep")
@moderator_required
def sweep():
    try:
        usd_cents = parse_cents(request.form.get("amount_usd", ""))
        result = payouts.request(
            g.conn,
            user_id=g.user["id"],
            source_type="fee",
            usd_cents=usd_cents,
            currency=request.form.get("currency", ""),
            destination=(request.form.get("destination") or "").strip(),
            adapters=g.adapters,
            now=timebase.now(),
            moderator=True,
        )
    except (ValueError, payouts.PayoutError, AdapterError, ledger.LedgerError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("moderate.moderate"))
    flash(
        f"fee sweep {'sent' if result['status'] != 'failed' else 'failed'}"
        f" (txid {result['txid'] or '—'})",
        "ok",
    )
    return redirect(url_for("moderate.moderate"))