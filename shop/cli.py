"""Command-line interface: python -m shop.cli <command>."""
from __future__ import annotations

import argparse
import sys

from . import (
    adapters as adapters_mod, auth, config, db, disputes, ledger, orders,
    payments, payouts, rates, tick, users,
)
from .web.server import create_app


def cmd_initdb(args):
    settings = config.settings
    db.ensure_database(settings.database_url, settings.admin_database_url)
    conn = db.connect(settings.database_url)
    applied = db.migrate(conn)
    print("applied migrations:", ", ".join(applied) or "(none)")


def cmd_migrate(args):
    conn = db.connect(config.settings.database_url)
    applied = db.migrate(conn)
    print("applied migrations:", ", ".join(applied) or "(none)")


def cmd_serve(args):
    settings = config.settings
    app = create_app(settings)
    from waitress import serve

    print(f"serving on http://{settings.host}:{settings.port}")
    serve(app, host=settings.host, port=settings.port, threads=8)


def cmd_tick(args):
    settings = config.settings
    conn = db.connect(settings.database_url)
    registry = adapters_mod.build_default_registry(settings)
    counts = tick.run(conn, adapters=registry, settings=settings)
    print(counts)


def cmd_set_rate(args):
    conn = db.connect(config.settings.database_url)
    rates.set_rate(conn, args.currency, args.usd_per_unit)
    print(f"rate {args.currency} = {args.usd_per_unit} USD cents per unit")


def cmd_create_user(args):
    conn = db.connect(config.settings.database_url)
    user_id = users.register(
        conn,
        args.username,
        args.password,
        is_seller=args.seller,
        is_moderator=args.moderator,
    )
    if args.seller:
        users.become_seller(conn, user_id, args.username + " Goods")
    print(f"user {args.username} created (id {user_id})")


def cmd_audit(args):
    conn = db.connect(config.settings.database_url)
    result = ledger.audit(conn)
    print("ledger balanced ✓")
    for account_id, net in result["accounts"].items():
        print(f"  account {account_id}: {net}")
    print(f"  total debits == total credits == {result['total_debits']}")


def cmd_seed_demo(args):
    from . import seed_demo

    seed_demo.seed(force=args.force)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="shop.cli", description="marketplace CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("initdb", help="create database (if needed) and run migrations")
    sub.add_parser("migrate", help="run pending migrations")
    sub.add_parser("serve", help="serve the web app")
    sub.add_parser("tick", help="run background maintenance (cron this)")
    p = sub.add_parser("set-rate", help="set exchange rate: set-rate XMR 20000")
    p.add_argument("currency")
    p.add_argument("usd_per_unit", help="USD cents per 1 unit")
    p = sub.add_parser("create-user", help="create a user")
    p.add_argument("username")
    p.add_argument("password")
    p.add_argument("--seller", action="store_true")
    p.add_argument("--moderator", action="store_true")
    sub.add_parser("audit", help="check ledger invariants")
    p = sub.add_parser("seed-demo", help="seed demo data using the FAKE currency")
    p.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    {"initdb": cmd_initdb, "migrate": cmd_migrate, "serve": cmd_serve,
     "tick": cmd_tick, "set-rate": cmd_set_rate, "create-user": cmd_create_user,
     "audit": cmd_audit, "seed-demo": cmd_seed_demo}[args.command](args)


if __name__ == "__main__":
    main()