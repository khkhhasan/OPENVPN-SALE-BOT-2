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
    pool_pre_ping=not settings.database_url.startswith("sqlite"),
    connect_args=connect_args,
)

if settings.database_url.startswith("sqlite"):
    # پرگماهای اتصال SQLite برای سبک‌تر و سریع‌تر شدن کار با دیتابیس (نسخه 1.3.107):
    # WAL یعنی خواندن و نوشتن هم‌زمان قفل هم را نمی‌شکنند؛ بکاپ قبل از کپی فایل
    # wal_checkpoint(TRUNCATE) می‌زند تا کپی خام کامل باشد.
    from sqlalchemy import event as _sa_event

    @_sa_event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):  # noqa: ANN001
        try:
            _cur = dbapi_connection.cursor()
            _cur.execute("PRAGMA journal_mode=WAL")
            _cur.execute("PRAGMA synchronous=NORMAL")
            _cur.execute("PRAGMA busy_timeout=5000")
            _cur.execute("PRAGMA cache_size=-8000")
            _cur.execute("PRAGMA temp_store=MEMORY")
            _cur.execute("PRAGMA mmap_size=268435456")
            _cur.close()
        except Exception:  # noqa: BLE001
            pass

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
        "admins": {
            "card_number": "VARCHAR(32)",
            "card_holder": "VARCHAR(160)",
            "card_note": "VARCHAR(255)",
        },
        "orders": {
            "support_admin_id": "INTEGER",
        },
        "payment_receipts": {
            "reviewed_by_seller_id": "INTEGER",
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
            "reserve_product_id": "INTEGER",
            "reserve_duration_days": "INTEGER",
            "reserve_volume_bytes": "BIGINT",
            "reserve_order_id": "INTEGER",
            "volume_warned_90": "BOOLEAN",
            "comment": "TEXT",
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
        "payment_receipts": {
            "reviewed_by_seller_id": "INTEGER",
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
            "reserve_product_id": "INTEGER",
            "reserve_duration_days": "INTEGER",
            "reserve_volume_bytes": "BIGINT",
            "reserve_order_id": "INTEGER",
            "volume_warned_90": "BOOLEAN",
            "comment": "TEXT",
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
        # جدول درخواست‌های تأیید هویت (۱.۳.۲۶): روی دیتابیس قبلی create_all آن را
        # نمی‌سازد و فقط init_db آن را ایجاد می‌کرد؛ اگر سرور فقط با main اجرا شود
        # جدول غایب می‌ماند و صفحه اصلی پنل مدیریت (خواندن شمارنده درخواست‌ها) خطا می‌داد.
        if ("identity_verification_requests" not in tables
                and {"user_accounts", "users", "admins"} <= tables):
            if engine.dialect.name == "postgresql":
                _ct = (
                    "CREATE TABLE IF NOT EXISTS identity_verification_requests ("
                    "id SERIAL PRIMARY KEY, "
                    "account_id INTEGER NOT NULL REFERENCES user_accounts(id), "
                    "user_id INTEGER NOT NULL REFERENCES users(id), "
                    "requested_to_admin_id INTEGER REFERENCES admins(id), "
                    "status VARCHAR(20) NOT NULL, "
                    "reviewed_by_tg BIGINT, "
                    "created_at TIMESTAMP NOT NULL, "
                    "reviewed_at TIMESTAMP)"
                )
            elif engine.dialect.name == "sqlite":
                _ct = (
                    "CREATE TABLE IF NOT EXISTS identity_verification_requests ("
                    "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                    "account_id INTEGER NOT NULL REFERENCES user_accounts(id), "
                    "user_id INTEGER NOT NULL REFERENCES users(id), "
                    "requested_to_admin_id INTEGER REFERENCES admins(id), "
                    "status VARCHAR(20) NOT NULL, "
                    "reviewed_by_tg BIGINT, "
                    "created_at DATETIME NOT NULL, "
                    "reviewed_at DATETIME)"
                )
            else:
                _ct = None
            if _ct:
                with engine.begin() as conn:
                    conn.execute(text(_ct))
                    for _col in ("account_id", "user_id", "requested_to_admin_id"):
                        conn.execute(text(
                            f"CREATE INDEX IF NOT EXISTS ix_identity_verification_requests_{_col} "
                            f"ON identity_verification_requests ({_col})"))
                tables.add("identity_verification_requests")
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

def _ensure_indexes() -> None:
    """ایندکس‌های مرکب مسیرهای داغ روی دیتابیس موجود (نسخه 1.3.107).

    idempotent است (IF NOT EXISTS) و روی SQLite و PostgreSQL هر دو کار می‌کند؛
    جدول‌های موجود روی دیتابیس قدیمی ایندکس‌های جدید مدل را نمی‌گیرند، پس
    ایندکس‌های پرکاربرد جاب‌ها و گزارش‌ها اینجا ساخته می‌شوند.
    """
    wanted = [
        ("ix_opt_user_accounts_status_expires", "user_accounts", "status, expires_at"),
        ("ix_opt_users_referrer_id", "users", "referrer_id"),
        ("ix_opt_orders_status_created", "orders", "status, created_at"),
        ("ix_opt_payment_receipts_status", "payment_receipts", "status"),
        ("ix_opt_commissions_beneficiary_status", "commissions",
         "beneficiary_user_id, status"),
    ]
    try:
        _tables = set(inspect(engine).get_table_names())
        with engine.begin() as conn:
            for _name, _table, _cols in wanted:
                if _table in _tables:
                    conn.execute(text(
                        f"CREATE INDEX IF NOT EXISTS {_name} ON {_table} ({_cols})"))
    except Exception:  # noqa: BLE001 — مهاجرت نباید جلوی استارت ربات را بگیرد
        pass


_ensure_added_columns()
_ensure_indexes()


class Base(DeclarativeBase):
    pass


def get_db() -> Session:
    """وابستگی (dependency) برای دریافت نشست دیتابیس."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
