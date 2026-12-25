"""اتصال یکتا به پایگاه داده و Session."""
from __future__ import annotations
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase, Session
from app.config import settings

connect_args = {}
if settings.database_url.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
    # پوشه فایل دیتابیس را قبل از ساخت Engine بساز (مثلاً ./data برای sqlite:///./data/app.db)
    _db_file = settings.database_url.replace("sqlite:///", "", 1)
    if _db_file and _db_file != ":memory:":
        Path(_db_file).parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(
    settings.database_url,
    echo=False,
    pool_pre_ping=True,
    connect_args=connect_args,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _ensure_added_columns() -> None:
    """مهاجرت سبک خودکار برای ستون‌های اضافه‌شده در نسخه‌های جدید.

    روی دیتابیس موجود create_all ستون جدید اضافه نمی‌کند؛ این تابع ستون‌های
    گمشده جدول‌های mikrotik_servers / products / users را با ALTER TABLE
    اضافه می‌کند تا آپدیت ربات بدون گام دستی انجام شود.
    """
    wanted_sqlite = {
        "mikrotik_servers": {
            "ovpn_file_name": "VARCHAR(255)",
            "ovpn_file_data": "BLOB",
        },
        "products": {
            "um_profile_name": "VARCHAR(120)",
        },
        "users": {
            "phone_number": "VARCHAR(32)",
            "referral_prompted": "BOOLEAN",
            "support_admin_id": "INTEGER",
        },
        "orders": {
            "support_admin_id": "INTEGER",
        },
        "support_tickets": {
            "assigned_admin_id": "INTEGER",
            "escalated_at": "TIMESTAMP",
        },
        "ticket_messages": {
            "sender_admin_id": "INTEGER",
        },
        "test_account_config": {
            "um_profile_name": "VARCHAR(120)",
        },
        "user_accounts": {
            "download_used_bytes": "BIGINT",
            "upload_used_bytes": "BIGINT",
            "is_imported": "BOOLEAN",
            "renewals_count": "INTEGER",
            "search_claimed": "BOOLEAN",
            "identity_verified": "BOOLEAN",
        },
    }
    wanted_pg = {
        "mikrotik_servers": {
            "ovpn_file_name": "VARCHAR(255)",
            "ovpn_file_data": "BYTEA",
        },
        "products": {
            "um_profile_name": "VARCHAR(120)",
        },
        "users": {
            "phone_number": "VARCHAR(32)",
            "referral_prompted": "BOOLEAN",
            "support_admin_id": "INTEGER",
        },
        "orders": {
            "support_admin_id": "INTEGER",
        },
        "support_tickets": {
            "assigned_admin_id": "INTEGER",
            "escalated_at": "TIMESTAMP",
        },
        "ticket_messages": {
            "sender_admin_id": "INTEGER",
        },
        "test_account_config": {
            "um_profile_name": "VARCHAR(120)",
        },
        "user_accounts": {
            "download_used_bytes": "BIGINT",
            "upload_used_bytes": "BIGINT",
            "is_imported": "BOOLEAN",
            "renewals_count": "INTEGER",
            "search_claimed": "BOOLEAN",
            "identity_verified": "BOOLEAN",
        },
    }
    try:
        insp = inspect(engine)
        tables = set(insp.get_table_names())
        stmts = []
        for table, cols in wanted_sqlite.items():
            if table not in tables:
                continue
            existing = {c["name"] for c in insp.get_columns(table)}
            if engine.dialect.name == "postgresql":
                stmts += [
                    f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS "{n}" {t}'
                    for n, t in cols.items() if n not in existing
                ]
            elif engine.dialect.name == "sqlite":
                stmts += [
                    f'ALTER TABLE {table} ADD COLUMN "{n}" {t}'
                    for n, t in cols.items() if n not in existing
                ]
        if stmts:
            with engine.begin() as conn:
                for stmt in stmts:
                    conn.execute(text(stmt))
        # بک‌فیل اکانت‌های ایمپورت‌شده قبلی (رمز ذخیره‌شده ندارند) تا قفل تحویل
        # کانفیگ/رمز تا ۲ تمدید روی آن‌ها هم اعمال شود.
        if "user_accounts" in tables:
            _true = "true" if engine.dialect.name == "postgresql" else "1"
            with engine.begin() as conn:
                conn.execute(text(
                    "UPDATE user_accounts SET is_imported = " + _true +
                    " WHERE (password_encrypted IS NULL OR password_encrypted = '')"
                    " AND is_imported IS NOT " + _true))
    except Exception:  # noqa: BLE001 — مهاجرت نباید جلوی استارت ربات را بگیرد
        pass

_ensure_added_columns()


class Base(DeclarativeBase):
    pass


def get_db() -> Session:
    """وابستگی (dependency) برای دریافت نشست دیتابیس."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
