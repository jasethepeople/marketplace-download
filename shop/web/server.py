"""Flask app factory: request-scoped DB connection, session auth, CSRF."""
from __future__ import annotations

import functools
import secrets
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import Flask, abort, g, redirect, request, url_for

from .. import adapters as adapters_mod, auth, config, db

SESSION_COOKIE = "sid"


def parse_cents(raw: str) -> int:
    """Parse a dollar string like '12.34' into integer cents."""
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("enter a dollar amount like 12.34")
    cents = int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if cents <= 0:
        raise ValueError("amount must be positive")
    return cents


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if getattr(g, "user", None) is None:
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def moderator_required(view):
    @functools.wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not g.user["is_moderator"]:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def create_app(settings: config.Settings | None = None, adapters=None) -> Flask:
    settings = settings or config.settings
    app = Flask(__name__)
    app.settings = settings
    app.adapters = (
        adapters if adapters is not None else adapters_mod.build_default_registry(settings)
    )
    app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024
    app.secret_key = secrets.token_urlsafe(32)

    def _pool():
        return db.get_pool(settings.database_url)

    @app.before_request
    def _before():
        g.conn = _pool().getconn()
        g.adapters = app.adapters
        g.user = None
        g.csrf = ""
        token = request.cookies.get(SESSION_COOKIE, "")
        if token:
            data = auth.user_for_token(g.conn, token)
            if data is not None:
                g.user = data["user"]
                g.csrf = data["csrf_token"]
        if request.method == "POST" and g.user is not None:
            exempt = {"auth.login", "auth.register"}
            if request.endpoint not in exempt and request.form.get("csrf_token") != g.csrf:
                abort(400, description="bad CSRF token")

    @app.teardown_appcontext
    def _release(exc):
        if hasattr(g, "conn"):
            _pool().putconn(g.conn)

    from . import routes_account, routes_auth, routes_moderator, routes_public, routes_seller

    app.register_blueprint(routes_public.bp)
    app.register_blueprint(routes_auth.bp)
    app.register_blueprint(routes_account.bp)
    app.register_blueprint(routes_seller.bp)
    app.register_blueprint(routes_moderator.bp)

    from decimal import Decimal as _D

    app.jinja_env.filters["money"] = lambda cents: f"${cents / 100:,.2f}"
    app.jinja_env.filters["pct"] = lambda bps: f"{_D(bps) / 100:.2f}%"

    @app.context_processor
    def _inject():
        return {"current_user": getattr(g, "user", None), "csrf": getattr(g, "csrf", "")}

    @app.route("/healthz")
    def healthz():
        return {"status": "ok"}

    return app