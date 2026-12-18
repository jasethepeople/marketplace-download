"""Exchange rates (USD cents per 1 unit of currency) and conversions.

The ledger is USD cents; crypto amounts are atomic units recorded on
payment/payout rows. Rates are set by a moderator (or CLI) — they are the
price quoted to the buyer at payment-creation time and never retroactively
re-applied.
"""
from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal

import psycopg


class RateError(Exception):
    pass


def get(conn: psycopg.Connection, currency: str) -> Decimal | None:
    row = conn.execute(
        "SELECT usd_cents_per_unit FROM rates WHERE currency = %s", (currency,)
    ).fetchone()
    return None if row is None else Decimal(row["usd_cents_per_unit"])


def require(conn: psycopg.Connection, currency: str) -> Decimal:
    rate = get(conn, currency)
    if rate is None:
        raise RateError(f"no exchange rate configured for {currency}")
    return Decimal(rate)


def set_rate(
    conn: psycopg.Connection, currency: str, usd_cents_per_unit: Decimal
) -> None:
    currency = (currency or "").strip().upper()
    if not currency:
        raise RateError("currency is required")
    try:
        value = Decimal(str(usd_cents_per_unit))
    except Exception:
        raise RateError("rate must be a number")
    if value <= 0:
        raise RateError("rate must be positive")
    conn.execute(
        """
        INSERT INTO rates (currency, usd_cents_per_unit)
        VALUES (%s, %s)
        ON CONFLICT (currency)
        DO UPDATE SET usd_cents_per_unit = EXCLUDED.usd_cents_per_unit,
                      updated_at = NOW()
        """,
        (currency, value),
    )


def list(conn: psycopg.Connection) -> dict[str, Decimal]:
    return {
        r["currency"]: Decimal(r["usd_cents_per_unit"])
        for r in conn.execute("SELECT * FROM rates").fetchall()
    }


def usd_to_atomic(
    usd_cents: int, rate: Decimal, atomic_per_unit: int, rounding: str = "up"
) -> int:
    """Convert USD cents to atomic units.

    Rounding "up" asks the buyer to pay at least the cent-equivalent (payments).
    Rounding "down" never promises more value than quoted (payouts).
    """
    mode = ROUND_UP if rounding == "up" else ROUND_DOWN
    atomic = Decimal(usd_cents) / rate * Decimal(atomic_per_unit)
    return int(atomic.quantize(Decimal("1"), rounding=mode))


def atomic_to_usd_cents(atomic: int, rate: Decimal, atomic_per_unit: int) -> int:
    """Round DOWN: we never credit more cents than received value supports."""
    cents = Decimal(atomic) * rate / Decimal(atomic_per_unit)
    return int(cents.quantize(Decimal("1"), rounding=ROUND_DOWN))