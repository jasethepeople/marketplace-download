"""Adapter registry: currency -> CryptoAdapter instance.

Default registry registers FAKE (deterministic, for tests and demos) always,
plus XMR/BTC/LN-BTC when their daemon URLs are configured.
"""
from __future__ import annotations

import threading

from .config import Settings


class AdapterError(Exception):
    pass


class AdapterRegistry:
    def __init__(self):
        self._factories: dict[str, callable] = {}
        self._instances: dict[str, object] = {}
        self._lock = threading.Lock()

    def register(self, currency: str, factory) -> None:
        self._factories[currency] = factory
        self._instances.pop(currency, None)

    def for_currency(self, currency: str):
        with self._lock:
            if currency in self._instances:
                return self._instances[currency]
            factory = self._factories.get(currency)
            if factory is None:
                raise AdapterError(f"unsupported currency {currency!r}")
            instance = factory()
            self._instances[currency] = instance
            return instance

    def currencies(self) -> list[str]:
        return sorted(self._factories)


def build_default_registry(settings: Settings) -> AdapterRegistry:
    registry = AdapterRegistry()
    registry.register("FAKE", lambda: _make_fake())

    if settings.monero_wallet_rpc_url:
        from .crypto.monero import MoneroAdapter

        registry.register(
            "XMR",
            lambda: MoneroAdapter(
                settings.monero_wallet_rpc_url,
                confirmations=settings.xmr_confirmations,
            ),
        )
    if settings.bitcoin_rpc_url:
        from .crypto.bitcoin import BitcoinAdapter

        registry.register(
            "BTC",
            lambda: BitcoinAdapter(
                settings.bitcoin_rpc_url,
                settings.bitcoin_rpc_user,
                settings.bitcoin_rpc_password,
                confirmations=settings.btc_confirmations,
            ),
        )
    if settings.lnd_rest_url:
        from .crypto.lightning import LightningAdapter

        registry.register(
            "LN-BTC",
            lambda: LightningAdapter(
                settings.lnd_rest_url,
                settings.lnd_macaroon_hex,
                tls_cert_path=settings.lnd_tls_cert_path or None,
            ),
        )
    return registry


def _make_fake():
    from .crypto.fake import FakeAdapter

    return FakeAdapter()