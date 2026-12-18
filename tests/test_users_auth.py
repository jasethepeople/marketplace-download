import pytest

from shop import users
from shop.users import UserError
from shop import auth
from shop.auth import AuthError


def test_hash_and_verify_roundtrip(conn):
    stored = users.hash_password("hunter2hunter2")
    assert stored.startswith("scrypt$")
    assert users.verify_password("hunter2hunter2", stored)
    assert not users.verify_password("wrong", stored)


def test_register_creates_user(conn):
    uid = users.register(conn, "alice", "password123")
    row = users.get(conn, uid)
    assert row["username"] == "alice"
    assert not row["is_seller"] and not row["is_moderator"]


def test_register_rejects_duplicates(conn):
    users.register(conn, "dup", "password123")
    with pytest.raises(UserError):
        users.register(conn, "dup", "password999")


@pytest.mark.parametrize("bad", ["ab", "x" * 33, "bad name!", "", "ünicode"])
def test_register_rejects_bad_usernames(conn, bad):
    with pytest.raises(UserError):
        users.register(conn, bad, "password123")


@pytest.mark.parametrize("pw", ["short", "", "x" * 7])
def test_register_rejects_bad_passwords(conn, pw):
    with pytest.raises(UserError):
        users.register(conn, "someone", pw)


def test_become_seller(conn):
    uid = users.register(conn, "seller1", "password123")
    users.become_seller(conn, uid, "Seller One Goods")
    assert users.get(conn, uid)["is_seller"]
    with pytest.raises(UserError):
        users.become_seller(conn, uid, "Seller One Goods")  # display name taken


def _mk_user(conn, name):
    return users.register(conn, name, "password123")


def test_login_and_session(conn):
    uid = _mk_user(conn, "bob")
    session = auth.login(conn, "bob", "password123")
    assert session is not None
    data = auth.user_for_token(conn, session["token"])
    assert data["user"]["id"] == uid


def test_login_wrong_password(conn):
    _mk_user(conn, "carl")
    assert auth.login(conn, "carl", "nope-nope") is None


def test_login_unknown_user(conn):
    assert auth.login(conn, "ghost", "whatever1") is None


def test_logout(conn):
    _mk_user(conn, "dana")
    session = auth.login(conn, "dana", "password123")
    auth.logout(conn, session["token"])
    assert auth.user_for_token(conn, session["token"]) is None


def test_expired_session(conn):
    from datetime import datetime, timedelta, timezone

    _mk_user(conn, "erin")
    session = auth.login(conn, "erin", "password123", ttl_hours=1)
    past = datetime.now(timezone.utc) - timedelta(hours=2)
    conn.execute(
        "UPDATE sessions SET expires_at = %s WHERE token = %s",
        (past, session["token"]),
    )
    assert auth.user_for_token(conn, session["token"]) is None
