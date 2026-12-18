"""Settings, read from environment with boring defaults."""
from __future__ import annotations

import os


class Settings:
    def __init__(self, env: dict | None = None):
        env = os.environ if env is None else env
        self.database_url = env.get(
            "DATABASE_URL",
            "postgresql://market:market@127.0.0.1:5432/marketplace",
        )
        self.admin_database_url = env.get(
            "ADMIN_DATABASE_URL",
            "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
        )
        self.host = env.get("HOST", "127.0.0.1")
        self.port = int(env.get("PORT", "8810"))
        self.fee_bps = int(env.get("FEE_BPS", "500"))
        self.dispute_window_hours = int(env.get("DISPUTE_WINDOW_HOURS", "72"))
        self.ship_auto_complete_hours = int(
            env.get("SHIP_AUTO_COMPLETE_HOURS", "336")
        )
        self.payment_ttl_hours = int(env.get("PAYMENT_TTL_HOURS", "24"))
        self.deposit_min_cents = int(env.get("DEPOSIT_MIN_CENTS", "10000"))
        self.session_ttl_hours = int(env.get("SESSION_TTL_HOURS", "720"))
        self.xmr_confirmations = int(env.get("XMR_CONFIRMATIONS", "10"))
        self.btc_confirmations = int(env.get("BTC_CONFIRMATIONS", "3"))
        self.monero_wallet_rpc_url = env.get("MONERO_WALLET_RPC_URL", "")
        self.bitcoin_rpc_url = env.get("BITCOIND_RPC_URL", "")
        self.bitcoin_rpc_user = env.get("BITCOIND_RPC_USER", "")
        self.bitcoin_rpc_password = env.get("BITCOIND_RPC_PASSWORD", "")
        self.lnd_rest_url = env.get("LND_REST_URL", "")
        self.lnd_macaroon_hex = env.get("LND_MACAROON_HEX", "")
        self.lnd_tls_cert_path = env.get("LND_TLS_CERT_PATH", "")


settings = Settings()