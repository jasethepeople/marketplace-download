"""Public pages: shop front, product, order lifecycle, payment page."""
from __future__ import annotations

from flask import (
    Blueprint, abort, flash, g, jsonify, redirect, render_template, request,
    url_for,
)

from .. import catalog, disputes, ledger, orders, payments, rates, timebase
from ..config import Settings
from .server import login_required

bp = Blueprint("main", __name__)


def _settings() -> Settings:
    return g.settings if hasattr(g, "settings") else None


def _app_settings():
    from .. import config as config_mod

    return config_mod.settings


@bp.get("/")
def index():
    return render_template("index.html", products=catalog.list_active(g.conn))


@bp.get("/product/<int:product_id>")
def product(product_id):
    item = catalog.get(g.conn, product_id)
    if item is None:
        abort(404)
    return render_template("product.html", product=item)


@bp.post("/product/<int:product_id>/order")
@login_required
def place_order(product_id):
    settings = _app_settings()
    try:
        qty = int(request.form.get("qty", "1"))
        if qty <= 0:
            raise ValueError
        order_id = orders.place(
            g.conn,
            buyer_id=g.user["id"],
            product_id=product_id,
            qty=qty,
            fee_bps=settings.fee_bps,
            now=timebase.now(),
        )
    except (orders.OrderError, ledger.LedgerError, ValueError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.product", product_id=product_id))
    flash("Order placed — funds are held in escrow until delivery.", "ok")
    return redirect(url_for("main.order", order_id=order_id))


@bp.get("/order/<int:order_id>")
@login_required
def order(order_id):
    data = orders.get(g.conn, order_id)
    if data is None:
        abort(404)
    user = g.user
    if (
        user["id"] != data["buyer_id"]
        and user["id"] != data["seller_id"]
        and not user["is_moderator"]
    ):
        abort(403)
    return render_template("order.html", order=data, dispute=data["dispute"])


@bp.post("/order/<int:order_id>/confirm")
@login_required
def confirm_receipt(order_id):
    settings = _app_settings()
    try:
        orders.confirm_receipt(
            g.conn,
            order_id,
            buyer_id=g.user["id"],
            now=timebase.now(),
            dispute_window_hours=settings.dispute_window_hours,
        )
    except orders.OrderError as exc:
        flash(str(exc), "error")
    else:
        flash("Receipt confirmed. The dispute window is running.", "ok")
    return redirect(url_for("main.order", order_id=order_id))


@bp.post("/order/<int:order_id>/cancel")
@login_required
def cancel_order(order_id):
    try:
        orders.cancel(g.conn, order_id, buyer_id=g.user["id"], now=timebase.now())
    except (orders.OrderError, ledger.LedgerError) as exc:
        flash(str(exc), "error")
    else:
        flash("Order cancelled — funds returned to your wallet.", "ok")
    return redirect(url_for("main.order", order_id=order_id))


@bp.post("/order/<int:order_id>/dispute")
@login_required
def open_dispute(order_id):
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("Describe the problem to open a dispute.", "error")
        return redirect(url_for("main.order", order_id=order_id))
    try:
        dispute_id = disputes.open(
            g.conn, order_id, user_id=g.user["id"], reason=reason, now=timebase.now()
        )
    except disputes.DisputeError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.order", order_id=order_id))
    flash("Dispute opened. A moderator will review it.", "ok")
    return redirect(url_for("main.order", order_id=order_id))


@bp.get("/pay/<int:payment_id>")
@login_required
def pay(payment_id):
    payment = payments.get(g.conn, payment_id)
    if payment is None or (
        payment["user_id"] != g.user["id"] and not g.user["is_moderator"]
    ):
        abort(404)
    return render_template("pay.html", payment=payment)


@bp.get("/api/payments/<int:payment_id>/status")
@login_required
def payment_status(payment_id):
    settings = _app_settings()
    payment = payments.get(g.conn, payment_id)
    if payment is None or (
        payment["user_id"] != g.user["id"] and not g.user["is_moderator"]
    ):
        abort(404)
    try:
        payment = payments.poll(
            g.conn, payment_id, adapters=g.adapters, now=timebase.now()
        )
    except Exception as exc:
        return jsonify({"status": payment["status"], "error": str(exc)})
    return jsonify(
        {
            "status": payment["status"],
            "currency": payment["currency"],
            "atomic_amount": payment["atomic_amount"],
            "address": payment["address"],
            "txid": payment["txid"],
        }
    )