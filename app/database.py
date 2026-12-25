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

    روی دیتابیس موجود (مثلاً نسخه 1.0 روی سرور کاربر) create_all ستون جدید
    اضافه نمی‌کند؛ این تابع ستون‌های گمشده mikrotik_servers را با ALTER TABLE
    اضافه می‌کند تا آپدیت ربات بدون گام دستی انجام شود.
    """
    wanted_sqlite = {
        "ovpn_file_name": "VARCHAR(255)",
        "ovpn_file_data": "BLOB",
    }
    wanted_pg = {
        "ovpn_file_name": "VARCHAR(255)",
        "ovpn_file_data": "BYTEA",
    }
    try:
        insp = inspect(engine)
        if "mikrotik_servers" not in insp.get_table_names():
            return
        existing = {c["name"] for c in insp.get_columns("mikrotik_servers")}
        if engine.dialect.name == "postgresql":
            wanted = wanted_pg
            stmts = [
                f'ALTER TABLE mikrotik_servers ADD COLUMN IF NOT EXISTS "{n}" {t}'
                for n, t in wanted.items() if n not in existing
            ]
        elif engine.dialect.name == "sqlite":
            wanted = wanted_sqlite
            stmts = [
                f'ALTER TABLE mikrotik_servers ADD COLUMN "{n}" {t}'
                for n, t in wanted.items() if n not in existing
            ]
        else:
            return
        if stmts:
            with engine.begin() as conn:
                for stmt in stmts:
                    conn.execute(text(stmt))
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
