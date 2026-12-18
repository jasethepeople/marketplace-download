"""Bitcoin adapter — talks to bitcoind's JSON-RPC (HTTP basic auth).

A fresh bech32 address per inbound payment from the bitcoind wallet;
confirmation = amount received at that address with `minconf` confirmations.
Payouts via sendtoaddress, settled when the transaction has enough
confirmations.
"""
from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from decimal import ROUND_DOWN, Decimal

from .base import CryptoAdapter, PaymentPoll, PaymentRequest, PayoutResult
from ..adapters import AdapterError

_SATOSHI = 10**8
_BECH32_RE = re.compile(r"^(?:bc1|tb1|bcrt1)[02-9ac-hj-np-z]{14,74}$")
_BASE58_RE = re.compile(r"^[13][1-9A-HJ-NP-Za-km-z]{25,34}$")


class BitcoinAdapter(CryptoAdapter):
    currency = "BTC"
    atomic_per_unit = _SATOSHI  # satoshi

    def __init__(
        self,
        url: str,
        rpc_user: str,
        rpc_password: str,
        confirmations: int = 3,
        timeout: int = 30,
        wallet: str = "",
    ):
        self.url = url
        self.confirmations = confirmations
        self.timeout = timeout
        self.wallet = wallet
        token = base64.b64encode(f"{rpc_user}:{rpc_password}".encode()).decode()
        self._auth_header = f"Basic {token}"

    def _rpc(self, method: str, *params):
        body = json.dumps(
            {"jsonrpc": "1.0", "id": "shop", "method": method,
             "params": list(params)}
        ).encode()
        url = f"{self.url}/wallet/{self.wallet}" if self.wallet else self.url
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": self._auth_header,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:200]
            raise AdapterError(f"bitcoind {method}: HTTP {exc.code}: {detail}")
        except urllib.error.URLError as exc:
            raise AdapterError(f"bitcoind {method}: {exc.reason}")
        if payload.get("error"):
            raise AdapterError(f"bitcoind {method}: {payload['error']}")
        return payload["result"]

    def health(self) -> bool:
        try:
            self._rpc("getblockchaininfo")
            return True
        except AdapterError:
            return False

    def create_request(self, *, atomic_amount: int, label: str) -> PaymentRequest:
        address = self._rpc("getnewaddress", label[:64], "bech32")
        return PaymentRequest(
            address=address, external_ref=address, atomic_amount=atomic_amount
        )

    def poll(
        self, external_ref: str, address: str, atomic_amount: int
    ) -> PaymentPoll:
        received_btc = Decimal(
            str(self._rpc("getreceivedbyaddress", address, self.confirmations))
        )
        received = int(
            (received_btc * _SATOSHI).quantize(Decimal("1"), rounding=ROUND_DOWN)
        )
        if received < atomic_amount:
            return PaymentPoll(False, received, None)
        rows = self._rpc(
            "listreceivedbyaddress", self.confirmations, False, False, address
        )
        txid = None
        if rows:
            txids = rows[0].get("txids") or []
            txid = txids[0] if txids else None
        return PaymentPoll(True, received, txid)

    def send(self, destination: str, atomic_amount: int) -> PayoutResult:
        amount = (
            Decimal(atomic_amount) / _SATOSHI
        ).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
        if amount <= 0:
            raise AdapterError("payout amount rounds to zero BTC")
        txid = self._rpc("sendtoaddress", destination, float(amount))
        return PayoutResult(txid=txid, confirmed=False)

    def poll_send(self, txid: str) -> bool:
        try:
            tx = self._rpc("gettransaction", txid)
        except AdapterError:
            return False  # not yet in the wallet's view; still pending
        return int(tx.get("confirmations") or 0) >= self.confirmations

    def validate_destination(self, destination: str) -> bool:
        return bool(
            _BECH32_RE.match(destination or "")
            or _BASE58_RE.match(destination or "")
        )