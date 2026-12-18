"""Monero adapter — talks to monero-wallet-rpc (JSON-RPC over HTTP).

One wallet account is used; every inbound payment gets a fresh subaddress
via create_address. Confirmation = `confirmations` >= threshold on incoming
transfers for that subaddress. Payouts go through `transfer`.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from .base import CryptoAdapter, PaymentPoll, PaymentRequest, PayoutResult
from ..adapters import AdapterError

# Base58 (Bitcoin alphabet, no 0OIl) addresses: standard/subaddress 95
# chars starting with 4/8, integrated 106 chars starting with 4.
_ADDR_RE = re.compile(r"^[48][1-9A-HJ-NP-Za-km-z]{94}$|^4[1-9A-HJ-NP-Za-km-z]{105}$")


class MoneroAdapter(CryptoAdapter):
    currency = "XMR"
    atomic_per_unit = 10**12  # piconero

    def __init__(self, url: str, confirmations: int = 10, timeout: int = 30):
        self.url = url
        self.confirmations = confirmations
        self.timeout = timeout

    def _rpc(self, method: str, params: dict) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": "0", "method": method,
                           "params": params}).encode()
        request = urllib.request.Request(
            self.url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:200]
            raise AdapterError(f"monero-rpc {method}: HTTP {exc.code}: {detail}")
        except urllib.error.URLError as exc:
            raise AdapterError(f"monero-rpc {method}: {exc.reason}")
        if "error" in payload:
            raise AdapterError(f"monero-rpc {method}: {payload['error']}")
        return payload["result"]

    def health(self) -> bool:
        try:
            self._rpc("get_version", {})
            return True
        except AdapterError:
            return False

    def create_request(self, *, atomic_amount: int, label: str) -> PaymentRequest:
        result = self._rpc(
            "create_address", {"account_index": 0, "label": label[:64]}
        )
        return PaymentRequest(
            address=result["address"],
            external_ref=str(result["address_index"]),
            atomic_amount=atomic_amount,
        )

    def poll(
        self, external_ref: str, address: str, atomic_amount: int
    ) -> PaymentPoll:
        index = int(external_ref)
        result = self._rpc(
            "get_transfers",
            {
                "in": True,
                "pending": False,
                "failed": False,
                "pool": False,
                "account_index": 0,
                "subaddr_indices": [index],
            },
        )
        received = 0
        txid = None
        for transfer in result.get("in", []):
            sub = transfer.get("subaddr_index") or {}
            if not sub and transfer.get("subaddr_indices"):
                sub = transfer["subaddr_indices"][0]
            if (sub or {}).get("minor") != index:
                continue
            confirmations = int(transfer.get("confirmations") or 0)
            if confirmations < self.confirmations:
                continue
            received += int(transfer["amount"])
            if txid is None:
                txid = transfer.get("txid")
        confirmed = received >= atomic_amount
        return PaymentPoll(confirmed, received, txid if confirmed else None)

    def send(self, destination: str, atomic_amount: int) -> PayoutResult:
        result = self._rpc(
            "transfer",
            {
                "destinations": [
                    {"amount": atomic_amount, "address": destination}
                ],
                "account_index": 0,
            },
        )
        return PayoutResult(txid=result["tx_hash"], confirmed=False)

    def poll_send(self, txid: str) -> bool:
        try:
            result = self._rpc("get_transfer_by_txid", {"txid": txid})
        except AdapterError:
            return False  # not visible yet; still pending
        transfer = result.get("transfer") or {}
        return int(transfer.get("confirmations") or 0) >= self.confirmations

    def validate_destination(self, destination: str) -> bool:
        return bool(_ADDR_RE.match(destination or ""))