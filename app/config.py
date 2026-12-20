"""Application settings, loaded from environment variables / `.env`."""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Database -----------------------------------------------------------
    database_url: str
    sql_echo: bool = False

    # --- Moniepoint / Monnify ----------------------------------------------
    moniepoint_base_url: str = "https://sandbox.monnify.com"
    moniepoint_api_key: SecretStr = SecretStr("")
    moniepoint_secret_key: SecretStr = SecretStr("")  # also the webhook HMAC-SHA512 key
    moniepoint_virtual_account_number: str = ""  # the shop's static Reserved Virtual Account
    moniepoint_auth_path: str = "/api/v1/auth/login"
    moniepoint_query_path: str = "/api/v2/merchant/transactions/query"
    moniepoint_query_page_size: int = 100
    moniepoint_query_max_pages: int = 10
    provider_timezone: str = "Africa/Lagos"  # zone of naive `paidOn` timestamps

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

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return init_settings, dotenv_settings, env_settings, file_secret_settings


@lru_cache
def get_settings() -> Settings:
    return Settings()
