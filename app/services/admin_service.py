"""سرویس مدیریت (DB-only): CRUD محصولات/سرورها/کاربران/فروشندگان/کوپن/تیکت/آموزش/گزارش.

این لایه هیچ وابستگی به تلگرام یا MikroTik ندارد و از هندلرهای ربات فراخوانی می‌شود؛
به همین دلیل مستقیماً قابل تست است. عملیات MikroTik در لایه provisioning انجام می‌شود.
"""
from __future__ import annotations
import os
import random
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import delete as sa_delete, func, select, update as sa_update

from app.database import SessionLocal
from app.models import (
    Admin, Backup, BotButton, BotMessage, Commission, Coupon, Expense, MikroTikServer,
    Notification, Order, PaymentReceipt, Product, Seller, ServerLocation,
    ServerSyncLog, SupportTicket, SystemSetting, TestAccountConfig, TicketMessage,
    Tutorial, User, UserAccount, WalletTransaction,
)
from app.security.crypto import encrypt
from app.services import wallet as wallet_svc


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt):
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _audit(db, actor_type, actor_id, action, entity, entity_id, detail=None):
    from app.models import AuditLog
    db.add(AuditLog(actor_type=actor_type, actor_id=actor_id, action=action,
                    entity=entity, entity_id=entity_id, detail=detail or {}))


# ---------------------------------------------------------------------------
# تنظیمات و متن‌ها و دکمه‌ها
# ---------------------------------------------------------------------------
def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    with SessionLocal() as db:
        v = db.scalar(select(SystemSetting.value).where(SystemSetting.key == key))
        return default if v is None else v


def set_setting(key: str, value: str, description: Optional[str] = None) -> None:
    with SessionLocal() as db:
        row = db.scalar(select(SystemSetting).where(SystemSetting.key == key))
        if row:
            row.value = value
        else:
            db.add(SystemSetting(key=key, value=value, description=description))
        db.commit()


def toggle_setting(key: str) -> str:
    cur = get_setting(key, "false")
    new = "false" if cur == "true" else "true"
    set_setting(key, new)
    return new


def get_message_text(key: str) -> Optional[str]:
    with SessionLocal() as db:
        return db.scalar(select(BotMessage.text).where(BotMessage.key == key))


def set_message_text(key: str, text: str) -> None:
    with SessionLocal() as db:
        row = db.scalar(select(BotMessage).where(BotMessage.key == key))
        if row:
            row.text = text
        else:
            db.add(BotMessage(key=key, text=text))
        db.commit()


def list_buttons(parent: str = "main") -> list[BotButton]:
    with SessionLocal() as db:
        rows = db.scalars(select(BotButton).where(BotButton.parent == parent)
                          .order_by(BotButton.sort)).all()
        db.expunge_all()
        return list(rows)


def toggle_button(button_id: int) -> bool:
    with SessionLocal() as db:
        b = db.get(BotButton, button_id)
        if not b:
            raise ValueError("دکمه یافت نشد")
        b.is_active = not b.is_active
        db.commit()
        return bool(b.is_active)


def update_button(button_id: int, label: Optional[str] = None,
                  sort: Optional[int] = None, action: Optional[str] = None) -> None:
    with SessionLocal() as db:
        b = db.get(BotButton, button_id)
        if not b:
            raise ValueError("دکمه یافت نشد")
        if label is not None:
            b.label = label
        if sort is not None:
            b.sort = int(sort)
        if action is not None:
            b.action = action
        db.commit()


# ---------------------------------------------------------------------------
# محصولات
# ---------------------------------------------------------------------------
def list_products(include_inactive: bool = True) -> list[Product]:
    with SessionLocal() as db:
        q = select(Product).order_by(Product.sort, Product.id)
        if not include_inactive:
            q = q.where(Product.is_active.is_(True))
        rows = db.scalars(q).all()
        db.expunge_all()
        return list(rows)


def get_product(product_id: int) -> Optional[Product]:
    with SessionLocal() as db:
        p = db.get(Product, product_id)
        if p:
            db.expunge(p)
        return p


def create_product(data: dict) -> Product:
    with SessionLocal() as db:
        p = Product(
            name=str(data["name"]).strip(),
            volume_bytes=int(data.get("volume_bytes") or 0),
            duration_days=int(data.get("duration_days") or 30),
            price=int(data.get("price") or 0),
            concurrent_connections=int(data.get("concurrent_connections") or 3),
            allowed_accounts=int(data.get("allowed_accounts") or 1),
            commission_rate=float(data.get("commission_rate") or 0.0),
            um_profile_name=(str(data["um_profile_name"]).strip()
                             if data.get("um_profile_name") else None),
            description=data.get("description"),
            is_active=True, is_hidden=bool(data.get("is_hidden") or False),
            sort=int(data.get("sort") or 0),
            server_ids=data.get("server_ids") or [],
        )
        db.add(p)
        db.commit()
        db.refresh(p)
        db.expunge(p)
        return p


def _parse_int(raw: str, field_fa: str) -> int:
    try:
        return int(str(raw).replace(",", "").replace("٬", "").strip())
    except (TypeError, ValueError):
        raise ValueError(f"مقدار «{field_fa}» باید عدد باشد")


def update_product_field(product_id: int, field: str, raw: str) -> tuple[bool, str]:
    with SessionLocal() as db:
        p = db.get(Product, product_id)
        if not p:
            return False, "محصول یافت نشد"
        try:
            if field == "name":
                p.name = raw.strip()
            elif field == "price":
                p.price = _parse_int(raw, "قیمت")
            elif field == "duration_days":
                p.duration_days = _parse_int(raw, "مدت (روز)")
            elif field == "volume_gb":
                gb = float(str(raw).replace(",", "").strip())
                p.volume_bytes = int(gb * 1024**3)
            elif field == "concurrent_connections":
                v = _parse_int(raw, "تعداد اتصال همزمان")
                if v < 1 or v > 20:
                    raise ValueError("تعداد اتصال همزمان باید بین ۱ تا ۲۰ باشد")
                p.concurrent_connections = v
            elif field == "allowed_accounts":
                p.allowed_accounts = _parse_int(raw, "تعداد اکانت مجاز")
            elif field == "commission_rate":
                p.commission_rate = float(str(raw).replace(",", "").strip())
            elif field == "um_profile_name":
                v = raw.strip()
                p.um_profile_name = None if v in ("-", "هیچ", "حذف") else v[:120]
            elif field == "description":
                p.description = raw.strip()
            elif field == "sort":
                p.sort = _parse_int(raw, "ترتیب")
            else:
                return False, "فیلد ناشناخته است"
        except ValueError as e:
            return False, str(e)
        db.commit()
        return True, "ذخیره شد"


def delete_product(product_id: int) -> bool:
    """حذف کامل محصول از پنل مدیریت.

    اگر محصول اکانت یا سفارش داشته باشد حذف انجام نمی‌شود تا سوابق مالی و
    سرویس کاربران حفظ شود؛ برای توقف فروش، غیرفعال‌کردن محصول کافی است.
    """
    with SessionLocal() as db:
        p = db.get(Product, product_id)
        if not p:
            raise ValueError("محصول یافت نشد")
        acc_count = db.scalar(
            select(func.count(UserAccount.id)).where(UserAccount.product_id == product_id)) or 0
        ord_count = db.scalar(
            select(func.count(Order.id)).where(Order.product_id == product_id)) or 0
        if acc_count or ord_count:
            raise ValueError(
                f"این محصول {acc_count} اکانت و {ord_count} سفارش دارد و قابل حذف نیست؛ "
                "برای توقف فروش آن را غیرفعال کنید.")
        db.delete(p)
        db.commit()
        return True


def toggle_product(product_id: int) -> bool:
    with SessionLocal() as db:
        p = db.get(Product, product_id)
        if not p:
            raise ValueError("محصول یافت نشد")
        p.is_active = not p.is_active
        db.commit()
        return bool(p.is_active)


# ---------------------------------------------------------------------------
# سرورها و لوکیشن‌ها
# ---------------------------------------------------------------------------
def list_locations() -> list[ServerLocation]:
    with SessionLocal() as db:
        rows = db.scalars(select(ServerLocation).order_by(ServerLocation.id)).all()
        db.expunge_all()
        return list(rows)


def list_servers() -> list[MikroTikServer]:
    with SessionLocal() as db:
        rows = db.scalars(select(MikroTikServer).order_by(MikroTikServer.id)).all()
        db.expunge_all()
        return list(rows)


def get_server(server_id: int) -> Optional[MikroTikServer]:
    with SessionLocal() as db:
        s = db.get(MikroTikServer, server_id)
        if s:
            db.expunge(s)
        return s


def create_server(data: dict) -> MikroTikServer:
    with SessionLocal() as db:
        s = MikroTikServer(
            name=str(data["name"]).strip(),
            host=str(data["host"]).strip(),
            api_port=int(data.get("api_port") or 8728),
            api_ssl_port=int(data.get("api_ssl_port") or 8729),
            use_ssl=bool(data.get("use_ssl", True)),
            username=str(data.get("username") or "admin"),
            password_encrypted=encrypt(str(data.get("password") or "")),
            ovpn_port=int(data.get("ovpn_port") or 1194),
            ovpn_proto=str(data.get("ovpn_proto") or "tcp").lower(),
            location_id=data.get("location_id"),
            is_active=True,
        )
        db.add(s)
        db.commit()
        db.refresh(s)
        db.expunge(s)
        return s


def _parse_bool(raw: str) -> bool:
    v = str(raw).strip().lower()
    if v in ("true", "1", "بله", "روشن", "yes", "y"):
        return True
    if v in ("false", "0", "خیر", "نه", "خاموش", "no", "n"):
        return False
    raise ValueError("مقدار باید بله/خیر باشد")


def update_server_field(server_id: int, field: str, raw: str) -> tuple[bool, str]:
    with SessionLocal() as db:
        s = db.get(MikroTikServer, server_id)
        if not s:
            return False, "سرور یافت نشد"
        try:
            if field == "name":
                s.name = raw.strip()
            elif field == "host":
                s.host = raw.strip()
            elif field == "api_port":
                s.api_port = _parse_int(raw, "پورت API")
            elif field == "api_ssl_port":
                s.api_ssl_port = _parse_int(raw, "پورت API-SSL")
            elif field == "use_ssl":
                s.use_ssl = _parse_bool(raw)
            elif field == "username":
                s.username = raw.strip()
            elif field == "password":
                s.password_encrypted = encrypt(raw.strip())
            elif field == "ovpn_port":
                s.ovpn_port = _parse_int(raw, "پورت OpenVPN")
            elif field == "ovpn_proto":
                v = raw.strip().lower()
                if v not in ("tcp", "udp"):
                    raise ValueError("پروتکل باید tcp یا udp باشد")
                s.ovpn_proto = v
            elif field == "location_id":
                s.location_id = None if raw.strip() in ("-", "0") else _parse_int(raw, "لوکیشن")
            elif field == "notes":
                s.notes = raw.strip()
            else:
                return False, "فیلد ناشناخته است"
        except ValueError as e:
            return False, str(e)
        db.commit()
        return True, "ذخیره شد"


def toggle_server(server_id: int) -> bool:
    with SessionLocal() as db:
        s = db.get(MikroTikServer, server_id)
        if not s:
            raise ValueError("سرور یافت نشد")
        s.is_active = not s.is_active
        db.commit()
        return bool(s.is_active)


# حداکثر حجم فایل .ovpn آپلودشده توسط مدیر (بایت)
OVPN_FILE_MAX_BYTES = 1_000_000


DEFAULT_OVPN_NAME_KEY = "default_ovpn_name"
DEFAULT_OVPN_B64_KEY = "default_ovpn_b64"


def set_default_ovpn_file(filename: str, data: bytes) -> None:
    """ذخیره فایل خام .ovpn پیش‌فرض (وقتی برای سرور خاصی فایل آپلود نشده است)."""
    import base64 as _b64
    raw = bytes(data or b"")
    if not filename.lower().endswith(".ovpn"):
        raise ValueError("فایل باید پسوند .ovpn داشته باشد")
    if not raw:
        raise ValueError("فایل خالی است")
    if len(raw) > OVPN_FILE_MAX_BYTES:
        raise ValueError("حجم فایل بیش از حد مجاز است (حداکثر ۱ مگابایت)")
    set_setting(DEFAULT_OVPN_NAME_KEY, (filename or "config.ovpn")[:255])
    set_setting(DEFAULT_OVPN_B64_KEY, _b64.b64encode(raw).decode("ascii"))


def get_default_ovpn_file() -> Optional[dict]:
    import base64 as _b64
    b64 = get_setting(DEFAULT_OVPN_B64_KEY)
    if not b64:
        return None
    try:
        data = _b64.b64decode(b64.encode("ascii"))
    except Exception:  # noqa: BLE001
        return None
    if not data:
        return None
    return {"file_name": get_setting(DEFAULT_OVPN_NAME_KEY, "config.ovpn"), "data": data}


def clear_default_ovpn_file() -> None:
    with SessionLocal() as db:
        db.execute(sa_delete(SystemSetting).where(
            SystemSetting.key.in_([DEFAULT_OVPN_NAME_KEY, DEFAULT_OVPN_B64_KEY])))
        db.commit()


def set_server_ovpn_file(server_id: int, filename: str, data: bytes) -> MikroTikServer:
    """ذخیره فایل .ovpn آپلودشده مدیر برای یک سرور."""
    raw = bytes(data or b"")
    if not raw:
        raise ValueError("فایل خالی است")
    if len(raw) > OVPN_FILE_MAX_BYTES:
        raise ValueError("حجم فایل بیش از حد مجاز است (حداکثر ۱ مگابایت)")
    with SessionLocal() as db:
        s = db.get(MikroTikServer, server_id)
        if not s:
            raise ValueError("سرور یافت نشد")
        s.ovpn_file_name = (filename or "config.ovpn")[:255]
        s.ovpn_file_data = raw
        db.commit()
        db.refresh(s)
        db.expunge(s)
        return s


def clear_server_ovpn_file(server_id: int) -> bool:
    with SessionLocal() as db:
        s = db.get(MikroTikServer, server_id)
        if not s:
            raise ValueError("سرور یافت نشد")
        s.ovpn_file_name = None
        s.ovpn_file_data = None
        db.commit()
        return True


def delete_server(server_id: int) -> bool:
    """حذف کامل سرور از پنل مدیریت.

    اگر روی سرور اکانت ثبت‌شده باشد حذف انجام نمی‌شود (ابتدا اکانت‌ها را
    منتقل/حذف کنید). ارجاع سفارش‌ها و تنظیمات تست خنثی می‌شود تا سوابق
    مالی حفظ شوند و سرور از فهرست محصولات هم حذف می‌گردد.
    """
    with SessionLocal() as db:
        s = db.get(MikroTikServer, server_id)
        if not s:
            raise ValueError("سرور یافت نشد")
        acc_count = db.scalar(
            select(func.count(UserAccount.id)).where(UserAccount.server_id == server_id)) or 0
        if acc_count:
            raise ValueError(
                f"این سرور {acc_count} اکانت ثبت‌شده دارد و قابل حذف نیست؛ "
                "ابتدا اکانت‌ها را منتقل یا حذف کنید.")
        db.execute(sa_update(Order).where(Order.server_id == server_id)
                   .values(server_id=None))
        db.execute(sa_update(TestAccountConfig).where(TestAccountConfig.server_id == server_id)
                   .values(server_id=None))
        db.execute(sa_delete(ServerSyncLog).where(ServerSyncLog.server_id == server_id))
        for p in db.scalars(select(Product)).all():
            ids = [int(x) for x in (p.server_ids or [])]
            if server_id in ids:
                p.server_ids = [x for x in ids if x != server_id]
        db.delete(s)
        db.commit()
        return True


# ---------------------------------------------------------------------------
# کاربران و اکانت‌ها (مدیریت)
# ---------------------------------------------------------------------------
def _search_norm(v) -> str:
    """نرمال‌سازی برای جستجوی تقریبی نام فارسی/لاتین (ی/ك، نیم‌فاصله، اعراب)."""
    import re as _re
    s = str(v or "")
    s = s.replace("@", " ").replace("\u200c", " ").replace("\u064a", "\u06cc") \
         .replace("\u0643", "\u06a9").replace("\u0629", "\u0647")
    s = _re.sub(r"[\u064b-\u0652\u0670]", "", s)
    return " ".join(s.lower().split())


def search_users(query: str, limit: int = 20) -> list[dict]:
    """جستجوی تقریبی کاربر با بخشی از نام/نام خانوادگی/نام کاربری/شماره/یوزر OpenVPN.

    لازم نیست نام کامل را بدانید: بخشی از نام (با یا بدون فاصله، با @ یا بی‌آن،
    با حروف فارسی/عربی متفاوت) هم نتیجه می‌دهد؛ نتایج بر اساس میزان تطابق مرتب می‌شوند.
    """
    raw = (query or "").strip()
    if not raw:
        return []
    _fa = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
    q_digits = "".join(ch for ch in raw.translate(_fa) if ch.isdigit())
    q_norm = _search_norm(raw)
    q_nospace = q_norm.replace(" ", "")
    with SessionLocal() as db:
        users = db.scalars(select(User)).all()
        # نام‌های کاربری OpenVPN هر مالک (برای جستجو با بخشی از یوزر سرویس)
        acc_names: dict[int, list[str]] = {}
        for a in db.scalars(select(UserAccount).where(
                UserAccount.user_id.is_not(None))).all():
            acc_names.setdefault(a.user_id, []).append(str(a.username or ""))
        scored = []
        for u in users:
            score = 0
            uname = _search_norm(u.username)
            full = _search_norm(f"{u.first_name or ''} {u.last_name or ''}")
            if q_digits and str(u.telegram_id) == q_digits:
                score = max(score, 100)
            if q_norm and uname:
                if uname == q_norm:
                    score = max(score, 90)
                elif uname.startswith(q_norm):
                    score = max(score, 70)
                elif q_norm in uname or (q_nospace and q_nospace in uname.replace(" ", "")):
                    score = max(score, 50)
            if q_norm and full:
                if full.startswith(q_norm):
                    score = max(score, 60)
                elif q_norm in full or (q_nospace and q_nospace in full.replace(" ", "")):
                    score = max(score, 45)
            if q_digits and len(q_digits) >= 3 and u.phone_number:
                _ph = "".join(ch for ch in str(u.phone_number).translate(_fa) if ch.isdigit())
                if q_digits in _ph:
                    score = max(score, 35)
            if q_digits and len(q_digits) >= 3 and q_digits in str(u.telegram_id):
                score = max(score, 30)
            for _an in acc_names.get(u.id, []):
                _an_n = _search_norm(_an)
                if q_norm and _an_n and q_norm in _an_n:
                    score = max(score, 55)
                    break
            if score:
                scored.append((score, u))
        scored.sort(key=lambda t: (t[0], t[1].joined_at or _now(), t[1].id), reverse=True)
        return [{"id": u.id, "telegram_id": u.telegram_id, "username": u.username,
                 "first_name": u.first_name, "last_name": u.last_name,
                 "phone_number": u.phone_number, "status": u.status}
                for _sc, u in scored[:max(1, int(limit or 20))]]

def _account_dict(db, a: UserAccount) -> dict:
    srv = db.get(MikroTikServer, a.server_id)
    return {
        "id": a.id, "username": a.username, "status": a.status,
        "server_id": a.server_id, "server_name": srv.name if srv else "—",
        "product_id": a.product_id, "expires_at": _aware(a.expires_at),
        "concurrent_limit": a.concurrent_limit,
        "volume_used_bytes": int(a.volume_used_bytes or 0),
        "volume_limit_bytes": int(a.volume_limit_bytes or 0),
        "is_test": bool(a.is_test), "is_extra": bool(a.is_extra),
        "has_password": bool(a.password_encrypted),
        "user_id": a.user_id, "created_at": _aware(a.created_at),
        "last_connected_at": _aware(a.last_connected_at),
    }


def list_users(page: int = 1, per_page: int = 10) -> dict:
    """فهرست صفحه‌بندی‌شده کاربران برای انتخاب در پنل مدیریت (جدیدترین اول)."""
    page = max(1, int(page or 1))
    per_page = max(1, min(50, int(per_page or 10)))
    with SessionLocal() as db:
        total = db.scalar(select(func.count(User.id))) or 0
        rows = db.scalars(
            select(User).order_by(User.joined_at.desc(), User.id.desc())
            .offset((page - 1) * per_page).limit(per_page)).all()
        items = [{
            "id": u.id, "first_name": u.first_name, "last_name": u.last_name,
            "username": u.username, "telegram_id": u.telegram_id,
            "status": u.status, "joined_at": u.joined_at,
        } for u in rows]
        return {"items": items, "total": total, "page": page,
                "pages": max(1, (total + per_page - 1) // per_page)}


def get_test_config() -> TestAccountConfig:
    """تنظیمات اکانت تست رایگان (اگر نبود، با پیش‌فرض ساخته می‌شود)."""
    with SessionLocal() as db:
        cfg = db.scalar(select(TestAccountConfig).order_by(TestAccountConfig.id))
        if not cfg:
            cfg = TestAccountConfig(volume_bytes=500 * 1024 * 1024, duration_hours=1,
                                    max_per_user=1, is_active=False)
            db.add(cfg)
            db.commit()
            db.refresh(cfg)
        db.expunge(cfg)
        return cfg


def update_test_config(field: str, value) -> TestAccountConfig:
    """ویرایش تنظیمات تست از پنل مدیریت.

    fieldها: duration_hours (ساعت)، volume_mb (مگابایت؛ ۰=نامحدود)،
    max_per_user (سقف استفاده هر کاربر)، server_id، is_active
    """
    with SessionLocal() as db:
        cfg = db.scalar(select(TestAccountConfig).order_by(TestAccountConfig.id))
        if not cfg:
            cfg = TestAccountConfig(volume_bytes=500 * 1024 * 1024, duration_hours=1,
                                    max_per_user=1, is_active=False)
            db.add(cfg)
            db.flush()
        if field == "duration_hours":
            h = int(value)
            if h < 1 or h > 8760:
                raise ValueError("مدت تست باید بین ۱ تا ۸۷۶۰ ساعت باشد")
            cfg.duration_hours = h
        elif field == "volume_mb":
            mb = int(value)
            if mb < 0 or mb > 102400:
                raise ValueError("حجم تست باید بین ۰ تا ۱۰۲۴۰۰ مگابایت باشد (۰ = نامحدود)")
            cfg.volume_bytes = mb * 1024 * 1024
        elif field == "max_per_user":
            n = int(value)
            if n < 1 or n > 100:
                raise ValueError("سقف استفاده هر کاربر باید بین ۱ تا ۱۰۰ باشد")
            cfg.max_per_user = n
        elif field == "server_id":
            cfg.server_id = int(value) if value else None
            if cfg.server_id and not db.get(MikroTikServer, cfg.server_id):
                raise ValueError("سرور انتخاب‌شده یافت نشد")
        elif field == "um_profile_name":
            v = str(value or "").strip()
            cfg.um_profile_name = None if v in ("-", "") else v[:120]
        elif field == "is_active":
            cfg.is_active = bool(value)
        else:
            raise ValueError("فیلد ناشناخته است")
        db.commit()
        db.refresh(cfg)
        db.expunge(cfg)
        return cfg


def get_user_card(user_id: int) -> Optional[dict]:
    with SessionLocal() as db:
        u = db.get(User, user_id)
        if not u:
            return None
        accs = db.scalars(select(UserAccount).where(
            UserAccount.user_id == u.id).order_by(UserAccount.id)).all()
        return {
            "id": u.id, "telegram_id": u.telegram_id,
            "first_name": u.first_name, "last_name": u.last_name,
            "username": u.username, "status": u.status,
            "total_purchases": u.total_purchases,
            "balance": wallet_svc.compute_balance(db, u.id),
            "referrer_id": u.referrer_id, "auto_renew": bool(u.auto_renew),
            "joined_at": _aware(u.joined_at),
            "accounts": [_account_dict(db, a) for a in accs],
        }


def get_account_card(account_id: int) -> Optional[dict]:
    with SessionLocal() as db:
        a = db.get(UserAccount, account_id)
        if not a:
            return None
        d = _account_dict(db, a)
        owner_tg = None
        if a.user_id:
            owner = db.get(User, a.user_id)
            owner_tg = owner.telegram_id if owner else None
        d["owner_telegram_id"] = owner_tg
        d["claim_code"] = a.claim_code
        return d


def set_user_status(user_id: int, status: str, actor_id: Optional[int] = None) -> None:
    with SessionLocal() as db:
        u = db.get(User, user_id)
        if not u:
            raise ValueError("کاربر یافت نشد")
        u.status = status
        _audit(db, "admin", actor_id, "user_status_changed", "user", user_id,
               {"status": status})
        db.commit()


def list_unclaimed(limit: int = 50) -> list[dict]:
    with SessionLocal() as db:
        rows = db.scalars(select(UserAccount).where(
            UserAccount.user_id.is_(None)).order_by(UserAccount.id.desc())
            .limit(limit)).all()
        return [_account_dict(db, a) for a in rows]


def dashboard_counts() -> dict:
    midnight = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    with SessionLocal() as db:
        return {
            "users": db.scalar(select(func.count(User.id))) or 0,
            "active_accounts": db.scalar(select(func.count(UserAccount.id)).where(
                UserAccount.status == "active")) or 0,
            "orders_today": db.scalar(select(func.count(Order.id)).where(
                Order.created_at >= midnight.replace(tzinfo=None))) or 0,
            "pending_receipts": db.scalar(select(func.count(PaymentReceipt.id)).where(
                PaymentReceipt.status == "pending")) or 0,
            "open_tickets": db.scalar(select(func.count(SupportTicket.id)).where(
                SupportTicket.status == "open")) or 0,
        }


# ---------------------------------------------------------------------------
# فروشندگان
# ---------------------------------------------------------------------------
def list_sellers() -> list[Seller]:
    with SessionLocal() as db:
        rows = db.scalars(select(Seller).order_by(Seller.id)).all()
        db.expunge_all()
        return list(rows)


def get_seller(seller_id: int) -> Optional[Seller]:
    with SessionLocal() as db:
        s = db.get(Seller, seller_id)
        if s:
            db.expunge(s)
        return s


def create_seller(data: dict) -> Seller:
    with SessionLocal() as db:
        existing = db.scalar(select(Seller).where(
            Seller.telegram_id == int(data["telegram_id"])))
        if existing:
            raise ValueError("این فروشنده قبلاً ثبت شده است")
        s = Seller(
            telegram_id=int(data["telegram_id"]),
            full_name=str(data.get("full_name") or ""),
            commission_rate=float(data.get("commission_rate") or 0.0),
            status="active")
        db.add(s)
        db.commit()
        db.refresh(s)
        db.expunge(s)
        return s


def update_seller_rate(seller_id: int, raw: str) -> tuple[bool, str]:
    try:
        rate = float(str(raw).replace(",", "").strip())
    except ValueError:
        return False, "نرخ پورسانت باید عدد باشد (درصد)"
    with SessionLocal() as db:
        s = db.get(Seller, seller_id)
        if not s:
            return False, "فروشنده یافت نشد"
        s.commission_rate = rate
        db.commit()
        return True, "ذخیره شد"


def toggle_seller(seller_id: int) -> str:
    with SessionLocal() as db:
        s = db.get(Seller, seller_id)
        if not s:
            raise ValueError("فروشنده یافت نشد")
        s.status = "blocked" if s.status == "active" else "active"
        db.commit()
        return s.status


def seller_payout(seller_id: int, actor_id: Optional[int] = None) -> int:
    """تسویه دستی موجودی پورسانت فروشنده (ثبت در AuditLog)."""
    with SessionLocal() as db:
        s = db.get(Seller, seller_id)
        if not s:
            raise ValueError("فروشنده یافت نشد")
        amount = int(s.wallet_balance or 0)
        s.wallet_balance = 0
        _audit(db, "admin", actor_id, "seller_payout", "seller", seller_id,
               {"amount": amount})
        db.commit()
        return amount


def seller_stats(seller_id: int) -> Optional[dict]:
    with SessionLocal() as db:
        s = db.get(Seller, seller_id)
        if not s:
            return None
        seller_user_id = db.scalar(select(User.id).where(
            User.telegram_id == s.telegram_id))
        customers = 0
        if seller_user_id:
            customers = db.scalar(select(func.count(User.id)).where(
                User.referrer_id == seller_user_id)) or 0
        orders = db.scalars(select(Order).where(Order.seller_id == s.id)
                            .order_by(Order.id.desc()).limit(10)).all()
        return {
            "id": s.id, "full_name": s.full_name, "telegram_id": s.telegram_id,
            "commission_rate": s.commission_rate, "status": s.status,
            "customer_count": s.customer_count or customers,
            "total_sales": s.total_sales, "wallet_balance": s.wallet_balance or 0,
            "recent_orders": [{"id": o.id, "amount": o.amount, "status": o.status,
                               "created_at": _aware(o.created_at)} for o in orders],
        }


# ---------------------------------------------------------------------------
# کوپن‌ها
# ---------------------------------------------------------------------------
def list_coupons() -> list[Coupon]:
    with SessionLocal() as db:
        rows = db.scalars(select(Coupon).order_by(Coupon.id.desc())).all()
        db.expunge_all()
        return list(rows)


def create_coupon(code: str, percent: float, max_uses: int = 0,
                  min_amount: int = 0, fixed: int = 0) -> Coupon:
    code = code.strip().upper()
    if not code:
        raise ValueError("کد تخفیف خالی است")
    with SessionLocal() as db:
        if db.scalar(select(Coupon).where(Coupon.code == code)):
            raise ValueError("این کد تخفیف قبلاً وجود دارد")
        c = Coupon(code=code, percent=float(percent or 0), fixed=int(fixed or 0),
                   max_uses=int(max_uses or 0), min_amount=int(min_amount or 0),
                   used=0, active=True)
        db.add(c)
        db.commit()
        db.refresh(c)
        db.expunge(c)
        return c


def toggle_coupon(coupon_id: int) -> bool:
    with SessionLocal() as db:
        c = db.get(Coupon, coupon_id)
        if not c:
            raise ValueError("کوپن یافت نشد")
        c.active = not c.active
        db.commit()
        return bool(c.active)


# ---------------------------------------------------------------------------
# سفارش‌ها / تیکت‌ها / آموزش‌ها / هزینه‌ها
# ---------------------------------------------------------------------------
def list_orders(status: Optional[str] = None, limit: int = 25,
                archived: bool = False) -> list[dict]:
    with SessionLocal() as db:
        q = select(Order).where(Order.archived.is_(archived)) \
            .order_by(Order.id.desc()).limit(limit)
        if status and status != "all":
            q = q.where(Order.status == status)
        rows = db.scalars(q).all()
        out = []
        for o in rows:
            u = db.get(User, o.user_id)
            p = db.get(Product, o.product_id) if o.product_id else None
            out.append({
                "id": o.id, "amount": o.amount, "status": o.status,
                "method": o.payment_method, "created_at": _aware(o.created_at),
                "user_tg": u.telegram_id if u else None,
                "product": p.name if p else "شارژ کیف پول",
            })
        return out


def _gen_tracking(db) -> str:
    for _ in range(20):
        code = f"TKT-{random.randint(100000, 999999)}"
        if not db.scalar(select(SupportTicket.id).where(
                SupportTicket.tracking_no == code)):
            return code
    return f"TKT-{int(_now().timestamp())}"


def create_ticket(user_id: int, subject: str, text: str) -> dict:
    with SessionLocal() as db:
        t = SupportTicket(tracking_no=_gen_tracking(db), user_id=user_id,
                          subject=(subject or "تیکت پشتیبانی")[:200], status="open")
        db.add(t)
        db.flush()
        db.add(TicketMessage(ticket_id=t.id, sender="user", text=text))
        db.commit()
        return {"id": t.id, "tracking_no": t.tracking_no}


def list_user_tickets(user_id: int) -> list[dict]:
    with SessionLocal() as db:
        rows = db.scalars(select(SupportTicket).where(
            SupportTicket.user_id == user_id).order_by(SupportTicket.id.desc())).all()
        return [{"id": t.id, "tracking_no": t.tracking_no, "subject": t.subject,
                 "status": t.status, "created_at": _aware(t.created_at)} for t in rows]


def list_open_tickets(limit: int = 25) -> list[dict]:
    with SessionLocal() as db:
        rows = db.scalars(select(SupportTicket).where(
            SupportTicket.status != "closed").order_by(SupportTicket.id.desc())
            .limit(limit)).all()
        out = []
        for t in rows:
            u = db.get(User, t.user_id)
            out.append({"id": t.id, "tracking_no": t.tracking_no,
                        "subject": t.subject, "status": t.status,
                        "user_tg": u.telegram_id if u else None,
                        "created_at": _aware(t.created_at)})
        return out


def get_ticket(ticket_id: int) -> Optional[dict]:
    with SessionLocal() as db:
        t = db.get(SupportTicket, ticket_id)
        if not t:
            return None
        u = db.get(User, t.user_id)
        msgs = db.scalars(select(TicketMessage).where(
            TicketMessage.ticket_id == t.id).order_by(TicketMessage.id)).all()
        return {
            "id": t.id, "tracking_no": t.tracking_no, "subject": t.subject,
            "status": t.status, "user_id": t.user_id,
            "user_tg": u.telegram_id if u else None,
            "created_at": _aware(t.created_at),
            "messages": [{"sender": m.sender, "text": m.text or "",
                          "created_at": _aware(m.created_at)} for m in msgs],
        }


def add_ticket_message(ticket_id: int, sender: str, text: str,
                       actor_id: Optional[int] = None) -> None:
    with SessionLocal() as db:
        t = db.get(SupportTicket, ticket_id)
        if not t:
            raise ValueError("تیکت یافت نشد")
        db.add(TicketMessage(ticket_id=ticket_id, sender=sender, text=text))
        t.status = "answered" if sender == "admin" else "open"
        _audit(db, "admin" if sender == "admin" else "user", actor_id,
               "ticket_reply", "support_ticket", ticket_id, {"sender": sender})
        db.commit()


def set_ticket_status(ticket_id: int, status: str) -> None:
    with SessionLocal() as db:
        t = db.get(SupportTicket, ticket_id)
        if not t:
            raise ValueError("تیکت یافت نشد")
        t.status = status
        if status == "closed":
            t.closed_at = _now()
        db.commit()


TUTORIAL_OS = ("android", "ios", "win10", "win11", "macos", "linux")
TUTORIAL_OS_FA = {
    "android": "اندروید", "ios": "آیفون (iOS)", "win10": "ویندوز ۱۰",
    "win11": "ویندوز ۱۱", "macos": "مک (macOS)", "linux": "لینوکس",
}


def list_tutorials(os_type: Optional[str] = None) -> list[dict]:
    with SessionLocal() as db:
        q = select(Tutorial).order_by(Tutorial.os_type, Tutorial.sort, Tutorial.id)
        if os_type:
            q = q.where(Tutorial.os_type == os_type)
        rows = db.scalars(q).all()
        return [{"id": r.id, "os_type": r.os_type, "title": r.title,
                 "text": r.text or "", "download_url": r.download_url,
                 "media_type": r.media_type, "file_id": r.file_id} for r in rows]


def os_types_with_tutorials() -> list[str]:
    with SessionLocal() as db:
        rows = db.execute(select(Tutorial.os_type).distinct()).scalars().all()
        return [r for r in TUTORIAL_OS if r in rows]


def create_tutorial(os_type: str, title: str, text: str,
                    download_url: Optional[str] = None,
                    media_type: str = "text", file_id: Optional[str] = None) -> Tutorial:
    if os_type not in TUTORIAL_OS:
        raise ValueError("سیستم‌عامل نامعتبر است")
    media_type = (media_type or "text").strip().lower()
    if media_type not in ("text", "video", "animation", "image", "file"):
        raise ValueError("نوع رسانه نامعتبر است")
    if file_id:
        media_type = media_type if media_type != "text" else "video"
    with SessionLocal() as db:
        t = Tutorial(os_type=os_type, title=title.strip()[:160], media_type=media_type,
                     file_id=file_id, text=text, download_url=(download_url or None))
        db.add(t)
        db.commit()
        db.refresh(t)
        db.expunge(t)
        return t


def delete_tutorial(tutorial_id: int) -> None:
    with SessionLocal() as db:
        t = db.get(Tutorial, tutorial_id)
        if t:
            db.delete(t)
            db.commit()


def add_expense(category: str, amount: int, note: str,
                created_by: Optional[int] = None) -> Expense:
    with SessionLocal() as db:
        e = Expense(category=category.strip()[:60], amount=int(amount),
                    note=note or None, created_by=created_by)
        db.add(e)
        db.commit()
        db.refresh(e)
        db.expunge(e)
        return e


def list_expenses(limit: int = 15) -> list[dict]:
    with SessionLocal() as db:
        rows = db.scalars(select(Expense).order_by(Expense.id.desc())
                          .limit(limit)).all()
        return [{"id": e.id, "category": e.category, "amount": e.amount,
                 "note": e.note or "", "created_at": _aware(e.created_at)}
                for e in rows]


# ---------------------------------------------------------------------------
# اعلان‌ها / بکاپ‌ها / مخاطبان پیام همگانی
# ---------------------------------------------------------------------------
def create_notification(audience_filter: dict, message: str,
                        actor_id: Optional[int] = None) -> int:
    with SessionLocal() as db:
        n = Notification(audience_filter=audience_filter, message=message,
                         status="sending")
        db.add(n)
        db.flush()
        _audit(db, "admin", actor_id, "broadcast_started", "notification", n.id,
               {"audience": audience_filter})
        db.commit()
        return n.id


def finish_notification(notification_id: int, sent: int, fail: int) -> None:
    with SessionLocal() as db:
        n = db.get(Notification, notification_id)
        if n:
            n.status = "done"
            n.sent_count = sent
            n.fail_count = fail
            db.commit()


def list_backups(limit: int = 10) -> list[dict]:
    with SessionLocal() as db:
        rows = db.scalars(select(Backup).order_by(Backup.id.desc())
                          .limit(limit)).all()
        return [{"id": b.id, "filename": b.filename, "status": b.status,
                 "size_bytes": b.size_bytes or 0, "is_encrypted": bool(b.is_encrypted),
                 "path": b.path or "", "created_at": _aware(b.created_at)}
                for b in rows]


def latest_backup() -> Optional[dict]:
    rows = list_backups(limit=1)
    return rows[0] if rows else None


def audience_tg_ids(kind: str, param: Optional[int] = None) -> list[int]:
    with SessionLocal() as db:
        if kind == "all":
            return list(db.scalars(select(User.telegram_id).order_by(User.id)).all())
        if kind == "admins":
            return list(db.scalars(select(Admin.telegram_id).where(
                Admin.is_active.is_(True))).all())
        if kind == "sellers":
            return list(db.scalars(select(Seller.telegram_id).where(
                Seller.status == "active")).all())
        if kind == "active_users":
            return list(dict.fromkeys(db.scalars(
                select(User.telegram_id).join(UserAccount, UserAccount.user_id == User.id)
                .where(UserAccount.status == "active")).all()))
        if kind == "expired_users":
            rows = db.execute(
                select(User.telegram_id, UserAccount.expires_at)
                .join(UserAccount, UserAccount.user_id == User.id)
                .where(UserAccount.expires_at.isnot(None))).all()
            now = _now()
            return list(dict.fromkeys(tg for tg, exp in rows if _aware(exp) < now))
        if kind in ("server", "seller", "product") and param is not None:
            col = {"server": UserAccount.server_id, "seller": UserAccount.seller_id,
                   "product": UserAccount.product_id}[kind]
            return list(dict.fromkeys(db.scalars(
                select(User.telegram_id).join(UserAccount, UserAccount.user_id == User.id)
                .where(col == int(param))).all()))
        return []


# ---------------------------------------------------------------------------
# گزارش‌ها و مانیتورینگ
# ---------------------------------------------------------------------------
def reports() -> dict:
    now = _now()
    day_ago = now - timedelta(days=1)
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)
    with SessionLocal() as db:
        paid = db.execute(select(Order.amount, Order.paid_at, Order.created_at)
                          .where(Order.status == "paid",
                                 Order.product_id.isnot(None))).all()

        def rev_since(since):
            total = 0
            for amount, paid_at, created_at in paid:
                when = _aware(paid_at) or _aware(created_at)
                if when and when >= since:
                    total += int(amount)
            return total

        exp_rows = db.execute(select(Expense.amount, Expense.created_at)).all()
        exp_month = sum(int(a) for a, c in exp_rows
                        if _aware(c) and _aware(c) >= month_ago)
        comm_ref = db.scalar(select(func.coalesce(func.sum(Commission.amount), 0))
                             .where(Commission.type == "referrer",
                                    Commission.status == "paid")) or 0
        comm_sel = db.scalar(select(func.coalesce(func.sum(Commission.amount), 0))
                             .where(Commission.type == "seller",
                                    Commission.status == "paid")) or 0

        top_products = db.execute(
            select(Product.name, func.count(Order.id), func.coalesce(func.sum(Order.amount), 0))
            .join(Order, Order.product_id == Product.id)
            .where(Order.status == "paid")
            .group_by(Product.name).order_by(func.count(Order.id).desc()).limit(5)).all()
        top_sellers = db.execute(
            select(Seller.full_name, Seller.telegram_id, func.count(Order.id),
                   func.coalesce(func.sum(Order.amount), 0))
            .join(Order, Order.seller_id == Seller.id)
            .where(Order.status == "paid")
            .group_by(Seller.id).order_by(func.count(Order.id).desc()).limit(5)).all()
        loc_q = (select(ServerLocation.name, func.count(Order.id))
                 .join(MikroTikServer, MikroTikServer.location_id == ServerLocation.id)
                 .join(Order, Order.server_id == MikroTikServer.id)
                 .where(Order.status == "paid")
                 .group_by(ServerLocation.name)
                 .order_by(func.count(Order.id).desc()).limit(5))
        top_locations = db.execute(loc_q).all()

        return {
            "users_total": db.scalar(select(func.count(User.id))) or 0,
            "active_accounts": db.scalar(select(func.count(UserAccount.id)).where(
                UserAccount.status == "active")) or 0,
            "revenue_total": rev_since(now - timedelta(days=36500)),
            "revenue_today": rev_since(day_ago.replace(hour=0, minute=0, second=0, microsecond=0)),
            "revenue_week": rev_since(week_ago),
            "revenue_month": rev_since(month_ago),
            "wallet_liability": wallet_svc.total_liability(),
            "commissions_referrer": int(comm_ref),
            "commissions_seller": int(comm_sel),
            "expenses_month": exp_month,
            "net_profit_month": rev_since(month_ago) - exp_month,
            "top_products": [(n, int(c), int(s)) for n, c, s in top_products],
            "top_sellers": [(n or str(t), int(c), int(s)) for n, t, c, s in top_sellers],
            "top_locations": [(n, int(c)) for n, c in top_locations],
        }


def monitoring_snapshot() -> dict:
    with SessionLocal() as db:
        counts = dashboard_counts()
        servers = [{
            "id": s.id, "name": s.name, "host": s.host,
            "api_port": s.api_port, "api_ssl_port": s.api_ssl_port,
            "use_ssl": bool(s.use_ssl), "effective_port": s.effective_port,
            "ovpn_port": s.ovpn_port, "ovpn_proto": s.ovpn_proto,
            "is_active": bool(s.is_active), "last_seen": _aware(s.last_seen),
        } for s in db.scalars(select(MikroTikServer).order_by(MikroTikServer.id)).all()]
        last_backup = None
        b = db.scalar(select(Backup).order_by(Backup.id.desc()).limit(1))
        if b:
            last_backup = {"filename": b.filename, "status": b.status,
                           "created_at": _aware(b.created_at)}

        from app.config import settings as app_settings
        db_size = None
        if app_settings.database_url.startswith("sqlite"):
            f = Path(app_settings.database_url.replace("sqlite:///", ""))
            db_size = f.stat().st_size if f.exists() else 0

    try:
        du = shutil.disk_usage("/")
        disk = {"total": du.total, "used": du.used, "free": du.free}
    except OSError:
        disk = None
    try:
        load = os.getloadavg()
    except (AttributeError, OSError):
        load = None
    mem = None
    try:
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                info[k.strip()] = int(v.strip().split()[0]) * 1024
        mem = {"total": info.get("MemTotal"), "available": info.get("MemAvailable")}
    except Exception:  # noqa: BLE001
        mem = None
    return {"counts": counts, "servers": servers, "last_backup": last_backup,
            "disk": disk, "load": load, "mem": mem, "db_size_bytes": db_size}
