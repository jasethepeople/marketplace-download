"""Crypto adapter interface.

Adapters translate between the shop's ledger view (USD cents) and a chain
(daemons do the actual custody). Amounts cross the boundary as atomic units;
the conversion happens in shop.rates using the rate recorded on each payment.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class PaymentRequest:
    address: str        # what the payer is shown (address or BOLT11 invoice)
    external_ref: str   # adapter-local handle to poll against
    atomic_amount: int


@dataclass(frozen=True)
class PaymentPoll:
    confirmed: bool
    received_atomic: int
    txid: str | None


@dataclass(frozen=True)
class PayoutResult:
    txid: str
    confirmed: bool     # True when settlement is already final at send time


class CryptoAdapter(ABC):
    currency: str = ""
    atomic_per_unit: int = 1

    @abstractmethod
    def create_request(self, *, atomic_amount: int, label: str) -> PaymentRequest:
        """Create a fresh payment destination for one inbound payment."""

    @abstractmethod
    def poll(
        self, external_ref: str, address: str, atomic_amount: int
    ) -> PaymentPoll:
        """Check whether the expected amount has settled on-chain."""

    @abstractmethod
    def send(self, destination: str, atomic_amount: int) -> PayoutResult:
        """Send atomic_amount to destination."""

    @abstractmethod
    def poll_send(self, txid: str) -> bool:
        """True when a previously sent payout has settled."""

    @abstractmethod
    def validate_destination(self, destination: str) -> bool:
        """Syntactic destination check (address / invoice)."""

    def health(self) -> bool:
        return True