"""Lightning adapter — talks to LND's REST API (macaroon auth).

Inbound: a fresh BOLT11 invoice per payment; confirmed when the invoice is
SETTLED with amt_paid_msat >= expected. Outbound: /v1/channels/transactions
returns only after the payment settles, so a successful send is confirmed
immediately.
"""
from __future__ import annotations

import base64
import json
import ssl
import urllib.error
import urllib.request
from urllib.parse import quote

from .base import CryptoAdapter, PaymentPoll, PaymentRequest, PayoutResult
from ..adapters import AdapterError


class LightningAdapter(CryptoAdapter):
    currency = "LN-BTC"
    atomic_per_unit = 10**11  # msat per BTC

    def __init__(
        self,
        base_url: str,
        macaroon_hex: str,
        tls_cert_path: str | None = None,
        timeout: int = 120,
    ):
        self.base_url = base_url.rstrip("/")
        self.macaroon_hex = macaroon_hex
        self.timeout = timeout
        self._ssl_context: ssl.SSLContext | None = None
        if self.base_url.startswith("https"):
            if tls_cert_path:
                self._ssl_context = ssl.create_default_context(
                    cafile=tls_cert_path
                )
            else:
                # Self-signed LND cert with no cert file configured.
                self._ssl_context = ssl.create_default_context()
                self._ssl_context.check_hostname = False
                self._ssl_context.verify_mode = ssl.CERT_NONE

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        request = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Grpc-Metadata-macaroon": self.macaroon_hex,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout, context=self._ssl_context
            ) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:200]
            raise AdapterError(f"lnd {path}: HTTP {exc.code}: {detail}")
        except urllib.error.URLError as exc:
            raise AdapterError(f"lnd {path}: {exc.reason}")

    def health(self) -> bool:
        try:
            self._request("GET", "/v1/getinfo")
            return True
        except AdapterError:
            return False

    def create_request(self, *, atomic_amount: int, label: str) -> PaymentRequest:
        result = self._request(
            "POST",
            "/v1/invoices",
            {"value_msat": atomic_amount, "memo": label[:64], "expiry": 86400},
        )
        return PaymentRequest(
            address=result["payment_request"],
            external_ref=result["r_hash"],  # base64, quoted when used in URLs
            atomic_amount=atomic_amount,
        )

    def poll(
        self, external_ref: str, address: str, atomic_amount: int
    ) -> PaymentPoll:
        invoice = self._request("GET", f"/v1/invoice/{quote(external_ref, safe='')}")
        settled = bool(invoice.get("settled")) or invoice.get("state") == "SETTLED"
        paid = int(invoice.get("amt_paid_msat") or 0)
        txid = None
        if invoice.get("r_hash"):
            txid = base64.b64decode(invoice["r_hash"]).hex()
        confirmed = settled and paid >= atomic_amount
        return PaymentPoll(confirmed, paid, txid if confirmed else None)

    def send(self, destination: str, atomic_amount: int) -> PayoutResult:
        result = self._request(
            "POST",
            "/v1/channels/transactions",
            {"payment_request": destination, "timeout_seconds": 120},
        )
        status = result.get("status")
        if status != "SUCCEEDED":
            raise AdapterError(
                f"lightning payment failed: {status} "
                f"{result.get('failure_reason', '')}".strip()
            )
        txid = base64.b64decode(result["payment_hash"]).hex()
        return PayoutResult(txid=txid, confirmed=True)

    def poll_send(self, txid: str) -> bool:
        return True  # settlement is synchronous for lightning sends

    def validate_destination(self, destination: str) -> bool:
        d = (destination or "").lower()
        return d.startswith("lnbc") or d.startswith("lntb") or d.startswith("ln")