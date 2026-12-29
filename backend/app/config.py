"""Configuration settings for Mintly Backend."""

from typing import Optional
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "Mintly"
    APP_ENV: str = "development"
    DEBUG: bool = True
    APP_SECRET_KEY: str = "mintly-dev-secret-key-must-be-changed-in-production-12345"
    PUBLIC_URL: str = "https://mintly.duckdns.org"

    SERVER_HOST: str = "0.0.0.0"
    SERVER_PORT: int = 8000

    # Database
    DATABASE_URL: str = "sqlite+aiosqlite:///./mintly.db"

    # Worker & Scheduling
    WORKER_POLL_INTERVAL_SECONDS: int = 120
    WORKER_LEASE_DURATION_SECONDS: int = 30
    TIMEZONE: str = "Africa/Lagos"

    # Twikit & X Source
    TWIKIT_USERNAME: Optional[str] = None
    TWIKIT_EMAIL: Optional[str] = None
    TWIKIT_PASSWORD: Optional[str] = None
    TWIKIT_COOKIES_FILE: str = "./cookies.json"
    X_MONITORED_USER: str = "lakzonevn"
    X_DISCOVERY_ENABLED: bool = False
    TWSCRAPE_ACCOUNTS_FILE: str = '/run/x-session/accounts.db'
    X_DISCOVERY_INTERVAL_SECONDS: int = 300
    X_DISCOVERY_TIMEOUT_SECONDS: int = 45
    SOURCE_ARCHIVE_DIR: str = ''
    FEED_WALLET_CHECKS_ENABLED: bool = True
    REMEMBERED_LOGIN_ISSUANCE_ENABLED: bool = True

    # Free OpenSea drop API key, rotated by the server before its 7-day expiry.
    OPENSEA_KEY_FILE: str = "./opensea-key.json"
    OPENSEA_KEY_READ_ONLY: bool = False
    OPENSEA_AUTO_RENEW_KEY: bool = False
    OPENSEA_ALLOW_INSTANT_KEYS: bool = False
    OPENSEA_SHARED_KEY_GID: int | None = None
    OPENSEA_COORDINATE_REQUESTS: bool = False
    OPENSEA_GLOBAL_REQUEST_SECONDS: float = 2.0
    OPENSEA_MINT_REQUEST_SECONDS: float = 20.0
    # Must outlast the default 6s shared gap, or sequential preparation reads
    # can never progress past their first request.
    OPENSEA_QUEUE_WAIT_SECONDS: float = 8.0
    OPENSEA_PREPARATION_MAX_ATTEMPTS: int = 40

    # RPC Configuration
    RPC_ETHEREUM: str = "https://ethereum-rpc.publicnode.com"
    RPC_ETHEREUM_FALLBACKS: str = "https://eth-mainnet.g.alchemy.com/public,https://1rpc.io/eth"
    RPC_ETHEREUM_WS: str = "wss://ethereum-rpc.publicnode.com"
    RPC_BASE_WS: str = "wss://base-rpc.publicnode.com"
    RPC_ROBINHOOD_WS: str = ""
    RPC_HYPEREVM_WS: str = ""
    RPC_APECHAIN_WS: str = ""
    RPC_INK_WS: str = ""
    RPC_BASE: str = "https://base-rpc.publicnode.com"
    RPC_BASE_FALLBACKS: str = "https://mainnet.base.org"
    # Archive-capable HyperEVM RPC: copy verification requires historical calls.
    RPC_HYPEREVM: str = "https://rpc.hypurrscan.io"
    RPC_HYPEREVM_FALLBACKS: str = "https://rpc.hyperliquid.xyz/evm"
    RPC_APECHAIN: str = "https://rpc.apechain.com/http"
    RPC_APECHAIN_FALLBACKS: str = "https://apechain.rpc.thirdweb.com"
    RPC_INK: str = "https://rpc-gel.inkonchain.com"
    RPC_INK_FALLBACKS: str = "https://ink.drpc.org"
    RPC_ROBINHOOD: str = "https://rpc.mainnet.chain.robinhood.com"
    # Robinhood's public RPC is rate-limited; Pinax is listed by Robinhood as
    # an additional infrastructure provider and is used as failover.
    RPC_ROBINHOOD_FALLBACKS: str = "https://robinhood.rpc.pinax.network"
    RPC_ARBITRUM: str = "https://arb1.arbitrum.io/rpc"
    RPC_OPTIMISM: str = "https://mainnet.optimism.io"
    RPC_SEPOLIA: str = "https://rpc.sepolia.org"
    RPC_BASE_SEPOLIA: str = "https://sepolia.base.org"

    # Signer Boundary
    SIGNER_MODE: str = "disabled"  # legacy signer code is not exposed to MetaMask users
    SIGNER_PRIVATE_KEY: Optional[str] = None
    ALLOW_LIVE_BROADCAST: bool = False
    MINT_RELAYER_KEY_FILE: str = "/run/opensea/mint-relayer.key"
    ENABLE_MINT_PERMISSIONS: bool = False
    ENABLE_DIRECT_WALLET_GAS: bool = False
    ENABLE_DIRECT_WALLET_BROADCAST: bool = False
    # Explicit custody, separate from blocked MetaMask permission experiments.
    ENABLE_CUSTODIAL_AUTOMATIC: bool = False
    ENABLE_CUSTODY_IMPORT: bool = False
    AUTOMATIC_CHAIN_ID: int = 31337
    ENABLE_ROBINHOOD_AUTOMATIC: bool = False  # separate explicit mainnet opt-in
    ENABLE_ETHEREUM_AUTOMATIC: bool = False
    ENABLE_BASE_AUTOMATIC: bool = False
    ENABLE_HYPEREVM_AUTOMATIC: bool = False
    ENABLE_APECHAIN_AUTOMATIC: bool = False
    ENABLE_INK_AUTOMATIC: bool = False
    ENABLE_COPY_MINTS: bool = False
    # Global pending detection uses existing copy limits; no new user setting.
    ENABLE_PENDING_COPY: bool = True
    # Copy signals are useful only while they are recent. Older observations
    # remain in history, but are terminalized instead of being retried forever.
    COPY_EVENT_RECENCY_SECONDS: int = Field(default=86400, ge=3600, le=604800)
    COPY_EVENT_CLEANUP_INTERVAL_SECONDS: int = Field(default=60, ge=10, le=3600)
    COPY_SCAN_CONCURRENCY: int = Field(default=8, ge=1, le=32)
    COPY_SCAN_BLOCKS: int = Field(default=1000, ge=100, le=2000)
    COPY_HISTORY_RETRY_SECONDS: int = Field(default=30, ge=5, le=300)
    # Confirmed fallback includes the source block. Receipt finality is separate.
    COPY_ETHEREUM_SOURCE_CONFIRMATIONS: int = Field(default=2, ge=2, le=128)
    AUTOMATIC_RPC: str = 'http://127.0.0.1:18545'
    AUTOMATIC_SIGNER_URL: str = 'http://127.0.0.1:18766'
    AUTOMATIC_SIGNER_TOKEN_FILE: str = ''
    CUSTODY_VAULT_DIR: str = ''  # mounted only in signer container
    CUSTODY_POLICY_UPDATES_DIR: str = ''  # signer-only writable adapter-policy overlay
    CUSTODY_PASSWORD_FILE: str = ''  # independent runtime secret mount
    CUSTODY_JOURNAL_FILE: str = ''  # signer-only durable journal
    AUTOMATIC_CONFIRMATIONS: int = 2
    AUTOMATIC_POLL_SECONDS: float = 0.5
    MINT_BUNDLER_CONFIG_FILE: str = "/run/opensea/mint-bundlers.json"
    MINT_RELAYER_MAX_FEE_WEI: int = 1000000000000000
    CORS_ORIGINS: list[str] = []

    # Notifications
    FIREBASE_CREDENTIALS_FILE: Optional[str] = None
    ENABLE_LOCAL_NOTIFICATION_LOG: bool = True

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()
