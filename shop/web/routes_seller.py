"""Seller dashboard: enable selling, listings, ship orders."""
from __future__ import annotations

from flask import (
    Blueprint, flash, g, redirect, render_template, request, url_for,
)

from .. import catalog, config, deposits, orders, rates, users
from .server import login_required, parse_cents

bp = Blueprint("seller", __name__)


@bp.get("/sell")
@login_required
def sell():
    user_id = g.user["id"]
    if not g.user["is_seller"]:
        return render_template("sell.html", profile=None, listings=[], seller_orders=[])
    profile = g.conn.execute(
        "SELECT * FROM seller_profiles WHERE user_id = %s", (user_id,)
    ).fetchone()
    deposit_balance = deposits.balance(g.conn, user_id)
    return render_template(
        "sell.html",
        profile=profile,
        listings=catalog.list_by_seller(g.conn, user_id),
        seller_orders=orders.list_for_seller(g.conn, user_id),
        deposit_balance=deposit_balance,
        deposit_min=config.settings.deposit_min_cents,
        currencies=g.adapters.currencies(),
        rates=rates.list(g.conn),
    )


@bp.post("/sell/enable")
@login_required
def enable():
    try:
        users.become_seller(g.conn, g.user["id"], request.form.get("display_name", ""))
    except users.UserError as exc:
        flash(str(exc), "error")
        return redirect(url_for("seller.sell"))
    flash("You are a seller now. Fund your deposit to list products.", "ok")
    return redirect(url_for("seller.sell"))


@bp.post("/sell/products")
@login_required
def create_product():
    settings = config.settings
    try:
        catalog.create_product(
            g.conn,
            seller_id=g.user["id"],
            title=(request.form.get("title") or "").strip(),
            description=(request.form.get("description") or "").strip(),
            price_cents=parse_cents(request.form.get("price_usd", "")),
            stock=int(request.form.get("stock", "0")),
            deposit_min_cents=settings.deposit_min_cents,
        )
    except (catalog.CatalogError, ValueError, deposits.DepositError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("seller.sell"))
    flash("Listing created.", "ok")
    return redirect(url_for("seller.sell"))


@bp.post("/sell/products/<int:product_id>/toggle")
@login_required
def toggle_product(product_id):
    settings = config.settings
    active = request.form.get("active") == "true"
    try:
        catalog.set_active(
            g.conn,
            seller_id=g.user["id"],
            product_id=product_id,
            active=active,
            deposit_min_cents=settings.deposit_min_cents,
        )
    except (catalog.CatalogError, deposits.DepositError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("seller.sell"))
    flash("listing updated", "ok")
    return redirect(url_for("seller.sell"))


@bp.post("/sell/orders/<int:order_id>/ship")
@login_required
def ship(order_id):
    note = (request.form.get("ship_note") or "").strip()
    try:
        orders.mark_shipped(
            g.conn, order_id, seller_id=g.user["id"], note=note, now=None
        )
    except orders.OrderError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.order", order_id=order_id))
    flash("Marked shipped. Waiting for buyer confirmation.", "ok")
    return redirect(url_for("main.order", order_id=order_id))