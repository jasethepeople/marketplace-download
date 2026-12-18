import pytest

from shop import accounts, catalog, deposits, ledger
from shop.catalog import CatalogError
from shop.deposits import DepositError


def _seller_with_deposit(shop, name, deposit_cents=10000):
    uid = shop.mkuser(name, seller=True)
    shop.fund(uid, deposit_cents, account_type="deposit")
    return uid


def test_create_product_requires_deposit(shop):
    seller = shop.mkuser("noslip", seller=True)
    with pytest.raises((DepositError, CatalogError)):
        catalog.create_product(
            shop.conn, seller, "Item", "desc", 500, 1, deposit_min_cents=10000
        )


def test_create_product_with_deposit(shop):
    seller = _seller_with_deposit(shop, "funded")
    pid = catalog.create_product(
        shop.conn, seller, "Item", "desc", 500, 3, deposit_min_cents=10000
    )
    row = catalog.get(shop.conn, pid)
    assert row["title"] == "Item"
    assert row["price_cents"] == 500
    assert row["stock"] == 3
    assert row["active"]


def test_create_product_validation(shop):
    seller = _seller_with_deposit(shop, "valcheck")
    with pytest.raises(CatalogError):
        catalog.create_product(shop.conn, seller, "", "", 500, 1,
                               deposit_min_cents=10000)
    with pytest.raises(CatalogError):
        catalog.create_product(shop.conn, seller, "Ok", "", 0, 1,
                               deposit_min_cents=10000)
    with pytest.raises(CatalogError):
        catalog.create_product(shop.conn, seller, "Ok", "", 500, -1,
                               deposit_min_cents=10000)


def test_toggle_requires_deposit_to_reactivate(shop):
    seller = _seller_with_deposit(shop, "toggler")
    pid = catalog.create_product(shop.conn, seller, "Gadget", "", 700, 2,
                                 deposit_min_cents=10000)
    catalog.set_active(shop.conn, seller, pid, False, deposit_min_cents=10000)
    assert not catalog.get(shop.conn, pid)["active"]
    catalog.set_active(shop.conn, seller, pid, True, deposit_min_cents=10000)
    assert catalog.get(shop.conn, pid)["active"]


def test_set_active_other_seller_product_rejected(shop):
    owner = _seller_with_deposit(shop, "owner1")
    pid = catalog.create_product(shop.conn, owner, "Mine", "", 700, 2,
                                 deposit_min_cents=10000)
    other = _seller_with_deposit(shop, "owner2")
    with pytest.raises(CatalogError):
        catalog.set_active(shop.conn, other, pid, False, deposit_min_cents=10000)


def test_list_active_hides_inactive(shop):
    seller = _seller_with_deposit(shop, "lister")
    p1 = catalog.create_product(shop.conn, seller, "On", "", 100, 1,
                                deposit_min_cents=10000)
    p2 = catalog.create_product(shop.conn, seller, "Off", "", 100, 1,
                                deposit_min_cents=10000)
    catalog.set_active(shop.conn, seller, p2, False, deposit_min_cents=10000)
    titles = [row["title"] for row in catalog.list_active(shop.conn)]
    assert "On" in titles and "Off" not in titles


def test_deposit_balance_and_ensure_min(shop):
    seller = shop.mkuser("balseller", seller=True)
    assert deposits.balance(shop.conn, seller) == 0
    with pytest.raises(DepositError):
        deposits.ensure_min(shop.conn, seller, 100)
    shop.fund(seller, 100, account_type="deposit")
    deposits.ensure_min(shop.conn, seller, 100)
    with pytest.raises(DepositError):
        deposits.ensure_min(shop.conn, seller, 101)
