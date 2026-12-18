"""End-to-end tests through the HTTP layer."""
import pytest

from shop import accounts, ledger, orders


@pytest.fixture
def client(conn, registry, test_dsn):
    from shop.config import Settings
    from shop.web.server import create_app

    settings = Settings(env={"DATABASE_URL": test_dsn})
    app = create_app(settings=settings, adapters=registry)
    app.config["TESTING"] = True
    return app.test_client()


PASSWORD = "pw-12345678"


def _register(client, username, password=PASSWORD):
    """Register, or log in if the name is already taken. Returns the response."""
    resp = client.post("/register", data={"username": username, "password": password},
                       follow_redirects=True)
    if b"taken" in resp.data:
        resp = client.post("/login", data={"username": username, "password": password},
                           follow_redirects=True)
    assert resp.status_code == 200
    return resp


def _csrf_of(conn, username):
    row = conn.execute(
        "SELECT s.csrf_token FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE u.username = %s ORDER BY s.created_at DESC LIMIT 1", (username,)).fetchone()
    return row["csrf_token"]


def _post(client, conn, username, path, data=None):
    """POST with the fresh CSRF token of the given (currently logged-in) user."""
    payload = dict(data or {})
    payload["csrf_token"] = _csrf_of(conn, username)
    return client.post(path, data=payload, follow_redirects=True)


def test_public_browse(shop, client):
    c = shop
    seller = c.mkuser("e2eseller", seller=True)
    c.pay_deposit(seller, c.settings.deposit_min_cents)
    c.mkproduct(seller, "Public widget", 4_000, stock=3)
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Public widget" in resp.data


def test_register_login_logout_flow(client):
    _register(client, "webbie")
    client.post("/logout")
    resp = client.post("/login", data={"username": "webbie", "password": PASSWORD},
                       follow_redirects=True)
    assert resp.status_code == 200
    resp = client.get("/account")
    assert resp.status_code == 200
    # bad login
    client.post("/logout")
    resp = client.post("/login", data={"username": "webbie", "password": "wrong"},
                       follow_redirects=True)
    assert b"Invalid username or password" in resp.data


def test_full_trade_cycle_over_http(shop, client):
    c = shop
    seller = c.mkuser("webseller", seller=True)
    c.pay_deposit(seller, c.settings.deposit_min_cents)
    product = c.mkproduct(seller, "HTTP widget", 6_000, stock=5)

    _register(client, "webbuyer")
    # buyer funds wallet through a FAKE payment
    resp = _post(client, c.conn, "webbuyer", "/account/deposit",
                 {"target": "buyer_held", "currency": "FAKE", "amount_usd": "100.00"})
    assert resp.status_code == 200
    row = c.conn.execute("SELECT id FROM payments WHERE user_id = %s",
                         (c.uid("webbuyer"),)).fetchone()
    pid = row["id"]
    assert b"pending" in resp.data
    c.confirm_payment(pid)

    # place order
    resp = _post(client, c.conn, "webbuyer", f"/product/{product}/order", {"qty": "1"})
    assert resp.status_code == 200
    order_row = c.conn.execute(
        "SELECT id FROM orders WHERE buyer_id = %s",
        (c.uid("webbuyer"),)).fetchone()
    oid = order_row["id"]

    # seller logs in and ships
    client.post("/logout")
    _register(client, "webseller")
    resp = _post(client, c.conn, "webseller", f"/sell/orders/{oid}/ship",
                 {"note": "shipped"})
    assert resp.status_code == 200

    # buyer confirms receipt
    client.post("/logout")
    _register(client, "webbuyer")
    resp = _post(client, c.conn, "webbuyer", f"/order/{oid}/confirm")
    assert resp.status_code == 200
    assert orders.get(c.conn, oid)["status"] == "completed"
    ledger.audit(c.conn)


def test_dispute_via_moderator_ui(shop, client):
    c = shop
    mod = c.mkuser("webmod", moderator=True)
    seller = c.mkuser("wdseller", seller=True)
    c.pay_deposit(seller, c.settings.deposit_min_cents)
    product = c.mkproduct(seller, "Disputed thing", 5_000, stock=2)
    buyer = c.mkuser("wdbuyer")
    c.fund(buyer, 5_000)
    oid = orders.place(c.conn, buyer_id=buyer, product_id=product, qty=1,
                       fee_bps=c.settings.fee_bps, now=c.T0)
    orders.mark_shipped(c.conn, oid, seller, "note", now=c.T0)
    orders.confirm_receipt(c.conn, oid, buyer, now=c.T0, dispute_window_hours=72)
    import shop.disputes as disputes
    did = disputes.open(c.conn, oid, buyer, "not as described", now=c.T0)

    client.post("/logout")
    _register(client, "webmod")
    resp = _post(client, c.conn, "webmod", f"/moderate/disputes/{did}/resolve",
                 {"outcome": "refund_buyer", "split_buyer_pct": "0",
                  "penalty_from_deposit_cents": "0", "note": "buyer right"})
    assert resp.status_code == 200
    assert orders.get(c.conn, oid)["status"] == "refunded"
    bal = accounts.balances_for_user(c.conn, buyer)
    assert bal["buyer_held"] == 5_000
    ledger.audit(c.conn)


def test_csrf_rejected(client):
    _register(client, "csrfguy")
    resp = client.post("/account/deposit",
                       data={"target": "buyer_held", "currency": "FAKE",
                             "amount_usd": "10.00", "csrf_token": "wrong"})
    assert resp.status_code == 400


def test_payment_api_poll(shop, client):
    c = shop
    buyer = c.mkuser("apibuyer")
    pid = c.create_payment(buyer, "buyer_held", "FAKE", 1_000)
    client.post("/logout")
    _register(client, "apibuyer")
    resp = client.get(f"/api/payments/{pid}/status")
    assert resp.status_code == 200
    assert resp.json["status"] == "pending"
    c.confirm_payment(pid)
    resp = client.get(f"/api/payments/{pid}/status")
    assert resp.json["status"] == "confirmed"
    bal = accounts.balances_for_user(c.conn, buyer)
    assert bal["buyer_held"] == 1_000


def test_withdraw_over_http(shop, client):
    c = shop
    buyer = c.mkuser("webwd")
    c.fund(buyer, 2_500)
    client.post("/logout")
    _register(client, "webwd")
    resp = _post(client, c.conn, "webwd", "/account/withdraw",
                 {"source": "buyer_held", "currency": "FAKE",
                  "amount_usd": "25.00", "destination": "FAKEDEST-web"})
    assert resp.status_code == 200
    bal = accounts.balances_for_user(c.conn, buyer)
    assert bal["buyer_held"] == 0
    ledger.audit(c.conn)
