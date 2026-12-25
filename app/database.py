"""اتصال یکتا به پایگاه داده و Session."""
from __future__ import annotations
from pathlib import Path

from sqlalchemy import create_engine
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


class Base(DeclarativeBase):
    pass


def get_db() -> Session:
    """وابستگی (dependency) برای دریافت نشست دیتابیس."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
