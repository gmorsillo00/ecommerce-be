"""Configurazione applicativa. Ogni valore arriva dall'ambiente."""

from __future__ import annotations

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- ambiente ---
    ENV: str = "development"
    DEBUG: bool = True
    VERSION: str = "1.0.0"
    API_V1_PREFIX: str = "/api/v1"
    TZ_STORE: str = "Europe/Rome"

    # --- database ---
    DATABASE_URL: str = "postgresql+psycopg://ecommerce:ecommerce@localhost:5432/ecommerce"
    DB_ECHO: bool = False
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20

    # --- sicurezza ---
    JWT_SECRET: str = "dev-only-change-me"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_TTL_SECONDS: int = 900          # 15 minuti
    REFRESH_TOKEN_TTL_SECONDS: int = 2_592_000   # 30 giorni
    COOKIE_SECURE: bool = False
    COOKIE_DOMAIN: str | None = None
    CORS_ORIGINS: str = "http://localhost:4200,http://localhost:4000"

    # --- negozio ---
    STORE_NAME: str = "Aurelia"
    CURRENCY: str = "EUR"
    DEFAULT_TAX_RATE_BP: int = 2200
    SHIPPING_FLAT_CENTS: int = 590
    SHIPPING_EXPRESS_CENTS: int = 1290
    FREE_SHIPPING_THRESHOLD_CENTS: int = 30_000  # 300 €: sotto ci sono solo i pezzi d'ingresso
    SUPPORT_EMAIL: str = "clienti@aurelia.test"
    CART_TTL_DAYS: int = 30
    STOCK_RESERVATION_MINUTES: int = 30

    # --- redis (stato condiviso: sala d'attesa, rate limit, cache) ---
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_ENABLED: bool = True
    #: TTL della cache del payload di un drop. Migliaia di countdown non devono
    #: interrogare Postgres: è il primo picco, prima di quello d'acquisto.
    DROP_CACHE_TTL_SECONDS: int = 3
    #: Durata del token di ammissione dalla sala d'attesa.
    DROP_ADMISSION_TTL_SECONDS: int = 300

    # --- pagamenti ---
    PAYMENT_PROVIDER: str = "mock"
    PAYMENT_WEBHOOK_SECRET: str = "dev-webhook-secret"
    PAYMENT_WEBHOOK_URL: str = "http://localhost:8000/api/v1/webhooks/payments"
    PAYMENT_WEBHOOK_TOLERANCE_SECONDS: int = 300

    # --- email (mailpit in sviluppo) ---
    SMTP_HOST: str = "localhost"
    SMTP_PORT: int = 1025
    SMTP_FROM: str = "no-reply@alba.test"
    SMTP_USER: str | None = None
    SMTP_PASSWORD: str | None = None
    EMAIL_ENABLED: bool = True

    # --- seed ---
    SEED_ON_START: bool = True
    ADMIN_EMAIL: str = "admin@alba.test"
    ADMIN_PASSWORD: str = "Admin1234"
    DEMO_CUSTOMER_EMAIL: str = "cliente@alba.test"
    DEMO_CUSTOMER_PASSWORD: str = "Cliente1234"

    # --- rate limit ---
    RATE_LIMIT_LOGIN_PER_MINUTE: int = 10
    RATE_LIMIT_REGISTER_PER_HOUR: int = 20

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def is_production(self) -> bool:
        return self.ENV.lower() in {"production", "prod"}

    @field_validator("JWT_SECRET")
    @classmethod
    def _secret_must_be_set_in_prod(cls, v: str, info) -> str:
        env = (info.data or {}).get("ENV", "development")
        if str(env).lower() in {"production", "prod"} and v == "dev-only-change-me":
            raise ValueError("JWT_SECRET deve essere impostato in produzione")
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
