"""تنظیمات سیستم - تمام مقادیر از متغیرهای محیطی (.env) خوانده می‌شوند."""
from __future__ import annotations
import os
from pathlib import Path
from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseModel):
    # ربات
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    super_admin_ids: list[int] = Field(default_factory=list, alias="SUPER_ADMIN_IDS")
    webhook_url: str | None = Field(default=None, alias="WEBHOOK_URL")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # دیتابیس
    database_url: str = Field(
        default="sqlite:///./data/app.db", alias="DATABASE_URL"
    )

    # امنیت
    encryption_key: str = Field(default="", alias="ENCRYPTION_KEY")

    # میکروتیک پیش‌فرض (بوت‌استرپ)
    mt_default_host: str = Field(default="", alias="MIKROTIK_DEFAULT_HOST")
    mt_default_port: int = Field(default=8729, alias="MIKROTIK_DEFAULT_PORT")  # سازگاری قدیمی (= پورت API-SSL)
    mt_api_port: int = Field(default=8728, alias="MIKROTIK_API_PORT")          # پورت API معمولی روی میکروتیک
    mt_api_ssl_port: int = Field(default=8729, alias="MIKROTIK_API_SSL_PORT")  # پورت API-SSL روی میکروتیک
    mt_default_user: str = Field(default="admin", alias="MIKROTIK_DEFAULT_USER")
    mt_default_pass: str = Field(default="", alias="MIKROTIK_DEFAULT_PASS")
    mt_default_use_ssl: bool = Field(default=True, alias="MIKROTIK_DEFAULT_USE_SSL")

    # کیف پول
    wallet_min_charge: int = Field(default=10000, alias="WALLET_MIN_CHARGE")
    wallet_max_charge: int = Field(default=50000000, alias="WALLET_MAX_CHARGE")

    # کارت به کارت
    card_number: str = Field(default="", alias="CARD_NUMBER")
    card_holder: str = Field(default="", alias="CARD_HOLDER")
    card_note: str = Field(default="", alias="CARD_NOTE")

    # بکاپ
    backup_dir: str = Field(default="./data/backups", alias="BACKUP_DIR")
    backup_retention: int = Field(default=7, alias="BACKUP_RETENTION")
    backup_time: str = Field(default="03:00", alias="BACKUP_TIME")
    backup_channel_id: str = Field(default="", alias="BACKUP_CHANNEL_ID")

    @classmethod
    def load(cls) -> "Settings":
        raw = {
            "TELEGRAM_BOT_TOKEN": os.getenv("TELEGRAM_BOT_TOKEN", ""),
            "SUPER_ADMIN_IDS": [
                int(x) for x in os.getenv("SUPER_ADMIN_IDS", "").split(",") if x.strip()
            ],
            "WEBHOOK_URL": os.getenv("WEBHOOK_URL"),
            "LOG_LEVEL": os.getenv("LOG_LEVEL", "INFO"),
            "DATABASE_URL": os.getenv("DATABASE_URL", "sqlite:///./data/app.db"),
            "ENCRYPTION_KEY": os.getenv("ENCRYPTION_KEY", ""),
            "MIKROTIK_DEFAULT_HOST": os.getenv("MIKROTIK_DEFAULT_HOST", ""),
            "MIKROTIK_DEFAULT_PORT": int(os.getenv("MIKROTIK_DEFAULT_PORT", "8729")),
            "MIKROTIK_API_PORT": int(os.getenv("MIKROTIK_API_PORT", "8728")),
            "MIKROTIK_API_SSL_PORT": int(
                int(os.getenv("MIKROTIK_API_SSL_PORT", os.getenv("MIKROTIK_DEFAULT_PORT", "8729")))
            ),
            "MIKROTIK_DEFAULT_USER": os.getenv("MIKROTIK_DEFAULT_USER", "admin"),
            "MIKROTIK_DEFAULT_PASS": os.getenv("MIKROTIK_DEFAULT_PASS", ""),
            "MIKROTIK_DEFAULT_USE_SSL": os.getenv(
                "MIKROTIK_DEFAULT_USE_SSL", "true"
            ).lower()
            == "true",
            "WALLET_MIN_CHARGE": int(os.getenv("WALLET_MIN_CHARGE", "10000")),
            "WALLET_MAX_CHARGE": int(os.getenv("WALLET_MAX_CHARGE", "50000000")),
            "CARD_NUMBER": os.getenv("CARD_NUMBER", ""),
            "CARD_HOLDER": os.getenv("CARD_HOLDER", ""),
            "CARD_NOTE": os.getenv("CARD_NOTE", ""),
            "BACKUP_DIR": os.getenv("BACKUP_DIR", "./data/backups"),
            "BACKUP_RETENTION": int(os.getenv("BACKUP_RETENTION", "7")),
            "BACKUP_TIME": os.getenv("BACKUP_TIME", "03:00"),
            "BACKUP_CHANNEL_ID": os.getenv("BACKUP_CHANNEL_ID", ""),
        }
        return cls(**raw)

    @property
    def data_dir(self) -> Path:
        url = self.database_url
        if url.startswith("sqlite"):
            p = Path(url.replace("sqlite:///", ""))
            p.parent.mkdir(parents=True, exist_ok=True)
            return p.parent
        return Path(self.backup_dir)


settings = Settings.load()
