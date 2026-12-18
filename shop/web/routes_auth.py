"""Authentication routes: register, login, logout."""
from __future__ import annotations

import secrets

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for

from .. import auth, users
from .server import SESSION_COOKIE

bp = Blueprint("auth", __name__)


@bp.route("/register", methods=("GET", "POST"))
def register():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        is_seller = request.form.get("is_seller") == "on"
        try:
            user_id = users.register(g.conn, username, password, is_seller=is_seller)
        except users.UserError as exc:
            flash(str(exc), "error")
            return render_template("register.html"), 400
        session = auth.login(g.conn, username, password)
        if session is None:  # pragma: no cover - we just created the account
            flash("account created; please log in", "info")
            return redirect(url_for("auth.login"))
        resp = redirect(url_for("account.account"))
        resp.set_cookie(
            SESSION_COOKIE, session["token"],
            httponly=True, samesite="Lax",
            max_age=int(current_app.settings.session_ttl_hours * 3600),
        )
        flash(f"welcome, {username}!", "info")
        return resp
    return render_template("register.html")


@bp.route("/login", methods=("GET", "POST"))
def login():
    if request.method == "POST":
        username = request.form.get("username") or ""
        password = request.form.get("password") or ""
        session = auth.login(g.conn, username, password)
        if session is None:
            flash("Invalid username or password", "error")
            return render_template("login.html"), 401
        resp = redirect(request.args.get("next") or url_for("main.index"))
        resp.set_cookie(
            SESSION_COOKIE, session["token"],
            httponly=True, samesite="Lax",
            max_age=int(current_app.settings.session_ttl_hours * 3600),
        )
        return resp
    return render_template("login.html")


@bp.post("/logout")
def logout():
    token = request.cookies.get(SESSION_COOKIE, "")
    if token:
        auth.logout(g.conn, token)
    resp = redirect(url_for("main.index"))
    resp.delete_cookie(SESSION_COOKIE)
    return resp