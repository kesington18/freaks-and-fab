"""Application settings, loaded from environment variables / `.env`."""

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


SESSION_COOKIE_NAME = "fab_session"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Environment / hardening ----------------------------------------------
    environment: str = "development"  # "production" disables /docs and turns on HSTS
    cors_allowed_origins: str = "http://localhost:5173,http://127.0.0.1:5173"  # comma-separated PWA origins
    allowed_hosts: str = ""  # comma-separated Host allow-list for production; empty = any
    max_request_body_bytes: int = 1_048_576
    session_ttl_hours: int = 12
    web_dist_dir: str = "web/dist"  # built PWA; when present the API serves it (one site, one deploy)

    # --- Sessions / alerts ----------------------------------------------------
    single_session_per_user: bool = True  # a new cashier login ends that cashier's other sessions
    return_token_in_body: bool | None = None  # None: only outside production (the PWA uses the cookie)
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_owner_chat_id: str = ""

    # --- Payment gateway switch -----------------------------------------------
    # False: no poller, webhook answers 503, bank transfers wait for owner-PIN confirmation.
    payment_gateway_enabled: bool = False

    # --- Database -----------------------------------------------------------
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/freaks_and_fab"
    sql_echo: bool = False

    # --- Moniepoint / Monnify ----------------------------------------------
    moniepoint_base_url: str = "https://sandbox.monnify.com"
    moniepoint_api_key: SecretStr = SecretStr("")
    moniepoint_secret_key: SecretStr = SecretStr("")  # also the webhook HMAC-SHA512 key
    moniepoint_virtual_account_number: str = ""  # the shop's static Reserved Virtual Account
    moniepoint_account_reference: str = ""  # the `accountReference` used when that account was created
    moniepoint_transaction_path: str = "/api/v2/transactions/{reference}"  # status by transactionReference
    moniepoint_auth_path: str = "/api/v1/auth/login"
    moniepoint_query_path: str = "/api/v1/transactions/search"  # list/search (time window); the v2 "query" path is a single-reference lookup
    moniepoint_query_page_size: int = 100
    moniepoint_query_max_pages: int = 10
    provider_timezone: str = "Africa/Lagos"  # zone of naive `paidOn` timestamps

    # --- Webhook hardening --------------------------------------------------
    # Re-fetch every webhook's transaction from Monnify before settling an order (Monnify's own advice).
    moniepoint_verify_with_api: bool = True
    # Sandbox notifications may arrive without `monnify-signature`. Only honoured when the base URL is a
    # sandbox URL AND verify-with-API is on; live mode always requires a valid signature.
    moniepoint_allow_unsigned_webhooks: bool = False
    # Comma-separated source IPs allowed to call the webhook (Monnify documents 35.242.133.146).
    # Empty = no IP check. Behind a proxy/tunnel set webhook_trust_forwarded_for=true (uses the LAST
    # X-Forwarded-For entry, i.e. assumes exactly one trusted proxy hop).
    webhook_allowed_ips: str = ""
    webhook_trust_forwarded_for: bool = False

    # --- Reconciliation -----------------------------------------------------
    reconcile_window_minutes: int = 15  # +/- window around order.created_at
    nip_grace_minutes: int = 10  # after this, an unmatched offline transfer is flagged
    reconcile_poll_interval_seconds: int = 60
    reconcile_poll_batch_size: int = 50
    reconcile_min_retry_gap_seconds: int = 30
    webhook_online_lookback_minutes: int = 360  # how old a PENDING_PAYMENT order may be
    name_match_threshold: float = 0.5
    session_id_min_suffix_len: int = 6

    # --- POS ----------------------------------------------------------------
    shop_timezone: str = "Africa/Lagos"  # used for the date part of pack serials
    qr_max_batch_size: int = 2000
    cash_variance_tolerance_kobo: int = 0
    bcrypt_rounds: int = 10
    pin_max_failures: int = 5
    pin_lockout_seconds: int = 300


    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def expose_token_in_body(self) -> bool:
        if self.return_token_in_body is None:
            return not self.is_production
        return self.return_token_in_body

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
