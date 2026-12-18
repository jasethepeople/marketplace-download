"""Deterministic in-memory adapter for tests and demos.

1 FAKE unit = $1 (atomic_per_unit=100, so atomic amounts equal USD cents).
A payment confirms on the Nth poll after funds are simulated in; a payout
confirms on the Nth poll after send (or immediately when configured).
"""
from __future__ import annotations

import threading

from .base import CryptoAdapter, PaymentPoll, PaymentRequest, PayoutResult
from ..adapters import AdapterError



class FakeAdapter(CryptoAdapter):
    currency = "FAKE"
    atomic_per_unit = 100

    def __init__(
        self,
        currency: str = "FAKE",
        *,
        confirm_after_polls: int = 2,
        send_confirm_after_polls: int = 1,
        fail_sends: bool = False,
    ):
        self.currency = currency
        self.confirm_after_polls = confirm_after_polls
        self.send_confirm_after_polls = send_confirm_after_polls
        self.fail_sends = fail_sends
        self._lock = threading.Lock()
        self._seq = 0
        self._expected: dict[str, int] = {}
        self._received: dict[str, int] = {}
        self._polls: dict[str, int] = {}
        self._send_polls: dict[str, int] = {}

    def create_request(self, *, atomic_amount: int, label: str) -> PaymentRequest:
        with self._lock:
            self._seq += 1
            n = self._seq
            address = f"{self.currency}ADDR-{n}-{label}"
            self._expected[address] = atomic_amount
            self._received[address] = 0
            self._polls[address] = 0
        return PaymentRequest(
            address=address, external_ref=str(n), atomic_amount=atomic_amount
        )

    def simulate_incoming(self, address: str, atomic_amount: int | None = None) -> None:
        with self._lock:
            self._received[address] = (
                self._expected[address] if atomic_amount is None else atomic_amount
            )

    def poll(
        self, external_ref: str, address: str, atomic_amount: int
    ) -> PaymentPoll:
        with self._lock:
            self._polls[address] = self._polls.get(address, 0) + 1
            count = self._polls[address]
            received = self._received.get(address, 0)
        if received < atomic_amount:
            return PaymentPoll(False, received, None)
        if count >= self.confirm_after_polls:
            return PaymentPoll(True, received, f"{self.currency}TX-{external_ref}")
        return PaymentPoll(False, received, None)

    def send(self, destination: str, atomic_amount: int) -> PayoutResult:
        if self.fail_sends:
            raise AdapterError(f"{self.currency} send failed (injected)")
        with self._lock:
            self._seq += 1
            txid = f"{self.currency}SEND-{self._seq}"
            self._send_polls[txid] = 0
        confirmed = self.send_confirm_after_polls <= 0
        return PayoutResult(txid=txid, confirmed=confirmed)

    def poll_send(self, txid: str) -> bool:
        with self._lock:
            self._send_polls[txid] = self._send_polls.get(txid, 0) + 1
            count = self._send_polls[txid]
        return count >= self.send_confirm_after_polls

    def validate_destination(self, destination: str) -> bool:
        return isinstance(destination, str) and destination.startswith(
            f"{self.currency}"
        )
