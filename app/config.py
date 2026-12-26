from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # MongoDB
    mongo_uri: str
    db_name: str

    # JWT
    secret_key: str
    algorithm: str
    access_token_expire_minutes: int
    # Lifetime of the signed URLs the browser uses for previews and downloads
    stream_token_expire_minutes: int = 180

    # Telegram
    telegram_api_id: int
    telegram_api_hash: str
    telegram_session_string: str
    telegram_storage_chat_id: int
    # Streams hold a slot while the browser buffers (a paused video keeps one),
    # so this must be comfortably higher than the number of parallel uploads.
    telegram_max_transmissions: int = 6

    # Email Settings (optional SMTP fallback; Resend is used by default)
    mail_username: str | None = None
    mail_password: str | None = None
    mail_from: str | None = None
    mail_port: int | None = None
    mail_server: str | None = None
    # Where links in emails point (the web app)
    base_url: str = "https://netradrive.snehkr.in"

    # Mail API Key
    resend_api_key: str

    # Comma-separated list of origins allowed to call the API from a browser
    cors_origins: str = (
        "https://netradrive.snehkr.in,"
        "https://netradrive.vercel.app,"
        "http://localhost:5173,"
        "http://localhost:3000"
    )

    # Limits
    max_upload_bytes: int = int(1.5 * 1024 * 1024 * 1024)
    # Days before binned items are deleted for good. 0 keeps them forever.
    bin_retention_days: int = 0

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def cors_origin_list(self) -> list[str]:
        return [
            o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()
        ]


settings = Settings()
