"""Protocol-shape tests for the three real adapters against local mock RPC
servers. These pin the request encoding and response parsing of
monero-wallet-rpc, bitcoind and LND REST without needing real daemons.
"""
from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shop.adapters import AdapterError
from shop.crypto.bitcoin import BitcoinAdapter
from shop.crypto.lightning import LightningAdapter
from shop.crypto.monero import MoneroAdapter


class _Handler(BaseHTTPRequestHandler):
    server_version = "MockRPC/1"

    def log_message(self, *args):
        pass

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if length:
            return json.loads(self.rfile.read(length))
        return None

    def _reply(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _serve(handler_cls):
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


# ---------------------------------------------------------------- monero

class MoneroMock(_Handler):
    def do_POST(self):
        body = self._read_json()
        method = body["method"]
        params = body.get("params", {})
        store = self.server.store
        store["calls"].append((method, params))
        if method == "create_address":
            idx = store["next_index"]
            store["next_index"] += 1
            self._reply({"id": "0", "jsonrpc": "2.0",
                         "result": {"address": f"48test{idx}",
                                    "address_index": idx}})
        elif method == "get_transfers":
            idx = params["subaddr_indices"][0]
            confs = store.get("confirmations", {}).get(idx, 0)
            entries = []
            if idx in store["incoming"] and confs >= 10:
                entries.append({
                    "amount": store["incoming"][idx],
                    "confirmations": confs,
                    "subaddr_index": {"major": 0, "minor": idx},
                    "txid": f"xmrtx-{idx}",
                })
            self._reply({"id": "0", "jsonrpc": "2.0", "result": {"in": entries}})
        elif method == "transfer":
            self._reply({"id": "0", "jsonrpc": "2.0",
                         "result": {"tx_hash": "xmrout-1", "amount": 1}})
        elif method == "get_transfer_by_txid":
            n = store["out_conf"]
            if n <= 0:
                self._reply({"id": "0", "jsonrpc": "2.0",
                             "error": {"code": -1, "message": "not found"}})
            else:
                self._reply({"id": "0", "jsonrpc": "2.0",
                             "result": {"transfer": {"txid": "xmrout-1",
                                                     "confirmations": n}}})
        else:
            self._reply({"id": "0", "jsonrpc": "2.0",
                         "error": {"code": -32601, "message": "method"}})


def test_monero_adapter_flow():
    server, url = _serve(MoneroMock)
    server.store = {"next_index": 0, "incoming": {}, "confirmations": {},
                    "out_conf": 0, "calls": []}
    try:
        adapter = MoneroAdapter(url, confirmations=10)
        req = adapter.create_request(atomic_amount=5 * 10 ** 11, label="dep:1")
        assert req.address == "48test0"
        assert req.external_ref == "0"
        # nothing received yet
        poll = adapter.poll(req.external_ref, req.address, 5 * 10 ** 11)
        assert poll.confirmed is False
        server.store["incoming"][0] = 5 * 10 ** 11
        poll = adapter.poll(req.external_ref, req.address, 5 * 10 ** 11)
        assert poll.confirmed is False  # 0 confirmations so far
        server.store["confirmations"][0] = 10
        poll = adapter.poll(req.external_ref, req.address, 5 * 10 ** 11)
        assert poll.confirmed is True
        assert poll.txid == "xmrtx-0"
        payout = adapter.send("48test0", 10 ** 10)
        assert payout.txid == "xmrout-1"
        assert adapter.poll_send(payout.txid) is False
        server.store["out_conf"] = 10
        assert adapter.poll_send(payout.txid) is True
        assert adapter.validate_destination("garbage") is False
        assert adapter.validate_destination(
            "4" + "1" * 95) is False  # wrong length
        assert adapter.validate_destination(
            "4" + "1" * 94) is True
        assert adapter.validate_destination(
            "8" + "1" * 94) is True  # subaddress
    finally:
        server.shutdown()


# ---------------------------------------------------------------- bitcoin

class BitcoinMock(_Handler):
    def do_POST(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Basic "):
            self._reply({"result": None, "error": "auth required"}, 401)
            return
        user = base64.b64decode(auth.split()[1]).decode()
        assert user == "btcuser:btcpass"
        body = self._read_json()
        method = body["method"]
        params = body["params"]
        store = self.server.store
        store["calls"].append((method, params))
        if method == "getnewaddress":
            store["next_addr"] = store.get("next_addr", 0) + 1
            self._reply({"result": f"bc1qtest{store['next_addr']}",
                         "error": None})
        elif method == "getreceivedbyaddress":
            addr, minconf = params[0], params[1]
            got = store["received"].get(addr, 0)
            conf = store["confirmations"].get(addr, 0)
            value = got if conf >= minconf else 0
            self._reply({"result": value / 10 ** 8, "error": None})
        elif method == "listreceivedbyaddress":
            addr = params[3]
            entries = []
            if store["confirmations"].get(addr, 0) >= params[0]:
                entries.append({"address": addr,
                                "amount": store["received"].get(addr, 0) / 10 ** 8,
                                "confirmations": store["confirmations"].get(addr, 0),
                                "txids": [f"btctx-{addr}"]})
            self._reply({"result": entries, "error": None})
        elif method == "sendtoaddress":
            self._reply({"result": "btcout-1", "error": None})
        elif method == "gettransaction":
            n = store.get("out_conf", 0)
            if n <= 0:
                self._reply({"result": None,
                             "error": {"code": -5, "message": "No such"}}, 200)
            else:
                self._reply({"result": {"txid": "btcout-1",
                                        "confirmations": n}, "error": None})
        else:
            self._reply({"result": None, "error": {"code": -32601}}, 200)


def test_bitcoin_adapter_flow():
    server, url = _serve(BitcoinMock)
    server.store = {"received": {}, "confirmations": {}, "out_conf": 0,
                    "calls": [], "next_addr": 0}
    try:
        adapter = BitcoinAdapter(url, "btcuser", "btcpass", confirmations=3)
        req = adapter.create_request(atomic_amount=150_000, label="dep:2")
        assert req.address.startswith("bc1qtest")
        poll = adapter.poll(req.external_ref, req.address, 150_000)
        assert poll.confirmed is False
        server.store["received"][req.address] = 150_000
        poll = adapter.poll(req.external_ref, req.address, 150_000)
        assert poll.confirmed is False  # 0 confirmations
        server.store["confirmations"][req.address] = 3
        poll = adapter.poll(req.external_ref, req.address, 150_000)
        assert poll.confirmed is True
        assert poll.txid == f"btctx-{req.address}"
        assert adapter.validate_destination("bc1qabc123def456") is False
        assert adapter.validate_destination("bc1q" + "a" * 38) is True
        assert adapter.validate_destination(
            "1" + "A" * 27) is True  # base58 P2PKH length 28
        payout = adapter.send("bc1q" + "a" * 38, 90_000)
        assert payout.txid == "btcout-1"
        assert adapter.poll_send(payout.txid) is False
        server.store["out_conf"] = 3
        assert adapter.poll_send(payout.txid) is True
    finally:
        server.shutdown()


# ---------------------------------------------------------------- lightning

class LightningMock(_Handler):
    def do_GET(self):
        store = self.server.store
        if self.path.startswith("/v1/invoice/"):
            settled = store["settled"]
            self._reply({
                "settled": settled,
                "state": "SETTLED" if settled else "OPEN",
                "amt_paid_msat": str(store["settled_amt"] or "0"),
                "r_hash": store["r_hash"],
            })
        else:
            self._reply({}, 404)

    def do_POST(self):
        body = self._read_json()
        store = self.server.store
        store["calls"].append((self.path, body))
        if self.path == "/v1/invoices":
            store["r_hash"] = base64.b64encode(b"\x01" * 32).decode()
            self._reply({
                "r_hash": store["r_hash"],
                "payment_request": "lnbcrt1mInvoiceString",
                "add_index": "0",
            })
        elif self.path == "/v1/channels/transactions":
            if store.get("fail_pay"):
                self._reply({"status": "FAILED",
                             "failure_reason": "NO_ROUTE"}, 200)
            else:
                self._reply({
                    "status": "SUCCEEDED",
                    "payment_hash": base64.b64encode(b"\x02" * 32).decode(),
                })
        else:
            self._reply({}, 404)


def test_lightning_adapter_flow():
    server, url = _serve(LightningMock)
    server.store = {"settled": False, "settled_amt": 0, "r_hash": "",
                    "fail_pay": False, "calls": []}
    try:
        adapter = LightningAdapter(url, macaroon_hex="deadbeef")
        req = adapter.create_request(atomic_amount=75_000_000, label="dep:3")
        assert req.address.startswith("lnbcrt1")
        poll = adapter.poll(req.external_ref, req.address, 75_000_000)
        assert poll.confirmed is False
        server.store["settled"] = True
        server.store["settled_amt"] = 75_000_000
        poll = adapter.poll(req.external_ref, req.address, 75_000_000)
        assert poll.confirmed is True
        assert poll.received_atomic == 75_000_000
        payout = adapter.send("lnbcrt1mAnotherInvoice", 5_000_000)
        assert payout.confirmed is True  # settle is synchronous
        assert payout.txid == "02" * 32
        server.store["fail_pay"] = True
        with pytest.raises(AdapterError):
            adapter.send("lnbcrt1mBad", 1_000)
        assert adapter.validate_destination("lnbcrt1abc") is True
        assert adapter.validate_destination("notaninvoice") is False
    finally:
        server.shutdown()
