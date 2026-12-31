"""سرویس مدیریت (DB-only): CRUD محصولات/سرورها/کاربران/فروشندگان/کوپن/تیکت/آموزش/گزارش.

این لایه هیچ وابستگی به تلگرام یا MikroTik ندارد و از هندلرهای ربات فراخوانی می‌شود؛
به همین دلیل مستقیماً قابل تست است. عملیات MikroTik در لایه provisioning انجام می‌شود.
"""
from __future__ import annotations
import os
import random
import re
import shutil
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import and_, delete as sa_delete, func, or_, select, update as sa_update

from app.config import settings
from app.database import SessionLocal
from app.models import (
    Admin, Backup, BotButton, BotMessage, Commission, Coupon, Expense, MikroTikServer,
    Notification, Order, Payment, PaymentReceipt, Product, Seller, ServerLocation,
    ServerSyncLog, SupportTicket, SystemSetting, TestAccountConfig, TicketMessage,
    Tutorial, User, UserAccount, WalletTransaction,
)
from app.security.crypto import decrypt, encrypt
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
# پشتیبان فروش اختصاصی هر کاربر (نسخه 1.3.7)
#
# هر مدیر عادی فقط کاربرانی را می‌بیند که فروششان را خودش نهایی کرده است.
# مدیر اصلی (Super Admin / SUPER_ADMIN_IDS) همه کاربران را می‌بیند و گیرنده
# نهایی تیکت‌های ارجاع‌شده است؛ یعنی اگر پشتیبان فروش پاسخ نداد، کاربر با
# دکمه ارجاع داخل تیکت، پرونده را به مدیر اصلی می‌رساند.
# ---------------------------------------------------------------------------
def _is_owner_tg_id(db, tg_id: Optional[int]) -> bool:
    if tg_id is None:
        return False
    from app.config import settings as _settings
    if tg_id in (_settings.super_admin_ids or []):
        return True
    a = db.get(Admin, _admin_id_by_tg(db, tg_id)) if _admin_id_by_tg(db, tg_id) else None
    return bool(a and a.is_super)


def _admin_id_by_tg(db, tg_id: Optional[int]) -> Optional[int]:
    if tg_id is None:
        return None
    return db.scalar(select(Admin.id).where(Admin.telegram_id == tg_id))


def _admin_by_tg(db, tg_id: Optional[int], *, active_only: bool = False) -> Optional[Admin]:
    if tg_id is None:
        return None
    q = select(Admin).where(Admin.telegram_id == tg_id)
    if active_only:
        q = q.where(Admin.is_active.is_(True))
    return db.scalar(q)


def _admin_contact(db, admin: Optional[Admin]) -> Optional[dict]:
    """مشخصات قابل نمایش/تماس یک مدیر؛ نام کاربری از رکورد User همان تلگرام خوانده می‌شود."""
    if not admin or not admin.is_active:
        return None
    u = db.scalar(select(User).where(User.telegram_id == admin.telegram_id))
    username = (u.username if u else None) or None
    user_name = " ".join(x for x in ((u.first_name if u else None), (u.last_name if u else None)) if x).strip()
    is_owner = _is_owner_tg_id(db, admin.telegram_id)
    display = (admin.full_name or "").strip()
    if is_owner and (not display or display == "مدیر اصلی"):
        display = "مدیر اصلی"
    if not display:
        display = user_name or f"مدیر #{admin.telegram_id}"
    url = f"https://t.me/{username}" if username else f"tg://user?id={admin.telegram_id}"
    return {
        "id": admin.id,
        "telegram_id": admin.telegram_id,
        "full_name": admin.full_name,
        "username": username,
        "display_name": display,
        "url": url,
        "is_owner": is_owner,
        "is_super": bool(admin.is_super or is_owner),
    }


def _resolve_support_admin_id(db, user: Optional[User]) -> Optional[int]:
    """پشتیبان فعال کاربر را برمی‌گرداند و در صورت امکان روی رکورد کاربر تثبیت (flush) می‌کند.

    ترتیب: انتساب مستقیم روی کاربر ← آخرین سفارش دارای پشتیبان ← آخرین رسید
    تأییدشده (reviewed_by) برای دیتابیس‌های قدیمی پیش از این قابلیت.
    """
    if not user:
        return None
    current = db.get(Admin, user.support_admin_id) if user.support_admin_id else None
    if current and current.is_active:
        return current.id

    candidate_id = None
    last_order = db.scalar(select(Order).where(
        Order.user_id == user.id, Order.support_admin_id.is_not(None))
        .order_by(Order.id.desc()))
    if last_order:
        candidate_id = last_order.support_admin_id
    if candidate_id is None:
        last_receipt = db.scalar(select(PaymentReceipt).where(
            PaymentReceipt.user_id == user.id,
            PaymentReceipt.status == "approved",
            PaymentReceipt.reviewed_by.is_not(None))
            .order_by(PaymentReceipt.id.desc()))
        if last_receipt:
            candidate_id = last_receipt.reviewed_by

    candidate = db.get(Admin, candidate_id) if candidate_id else None
    if candidate and candidate.is_active:
        user.support_admin_id = candidate.id
        db.flush()
        return candidate.id
    if user.support_admin_id:  # مدیر ثبت‌شده غیرفعال شده است
        user.support_admin_id = None
        db.flush()
    return None


def backfill_support_admins() -> int:
    """ثبت پشتیبان کاربران قدیمی بر اساس آخرین رسید تأییدشده هر کاربر (یک‌بار و امن)."""
    changed = 0
    with SessionLocal() as db:
        for user in db.scalars(select(User).where(User.support_admin_id.is_(None))).all():
            before = user.support_admin_id
            _resolve_support_admin_id(db, user)
            if user.support_admin_id != before:
                changed += 1
        if changed:
            db.commit()
    return changed


def _backfill_support_admins(db) -> int:
    """نسخه داخل Session برای فهرست‌ها؛ commit با فراخواننده است (نسخه 1.3.119: شمار تغییر)."""
    changed = 0
    for user in db.scalars(select(User).where(User.support_admin_id.is_(None))).all():
        _before = user.support_admin_id
        _resolve_support_admin_id(db, user)
        if user.support_admin_id != _before:
            changed += 1
    return changed


def get_support_contact(user_id: int) -> Optional[dict]:
    """پشتیبان فروش کاربر (همان مدیری که فروش او را نهایی کرده) یا None."""
    with SessionLocal() as db:
        user = db.get(User, user_id)
        if not user:
            return None
        admin_id = _resolve_support_admin_id(db, user)
        db.commit()
        return _admin_contact(db, db.get(Admin, admin_id)) if admin_id else None


# ---------------------------------------------------------------------------
# کارت پرداخت اختصاصی مدیر میانی (نسخه 1.3.94)
#
# هر مدیر می‌تواند شماره کارت خودش را ثبت کند؛ از آن پس کاربرانی که پشتیبان
# فروششان اوست، هنگام کارت‌به‌کارت کارت او را می‌بینند و رسیدشان توسط خود او
# بررسی می‌شود. اگر کارت اختصاصی ثبت نشده باشد، کارت سراسری مدیر اصلی
# (تنظیمات card_number/card_holder/card_note یا .env) نمایش داده می‌شود.
# ---------------------------------------------------------------------------
def _normalize_card_number(raw) -> str:
    return re.sub(r"\D", "", str(raw or ""))


def _global_card(db) -> dict:
    def _g(key, fallback):
        v = get_setting(key)
        return ((v if v is not None else fallback) or "").strip()

    return {
        "number": _g("card_number", settings.card_number),
        "holder": _g("card_holder", settings.card_holder),
        "note": _g("card_note", settings.card_note),
        "source": "global",
        "admin_id": None,
        "admin_telegram_id": None,
        "support_admin_id": None,
    }


def payment_card_for_user(user_id: int) -> dict:
    """کارت قابل نمایش برای پرداخت کاربر: کارت پشتیبان فروش او در صورت ثبت، وگرنه کارت سراسری."""
    with SessionLocal() as db:
        result = _global_card(db)
        user = db.get(User, user_id) if user_id else None
        if not user:
            return result
        support_id = _resolve_support_admin_id(db, user)
        db.commit()
        result["support_admin_id"] = support_id
        if support_id:
            admin = db.get(Admin, support_id)
            number = _normalize_card_number(getattr(admin, "card_number", None)) if admin else ""
            if admin and admin.is_active and number:
                result.update({
                    "number": number,
                    "holder": (admin.card_holder or "").strip() or admin.full_name or result["holder"],
                    "note": (admin.card_note or "").strip() or result["note"],
                    "source": "admin",
                    "admin_id": admin.id,
                    "admin_telegram_id": admin.telegram_id,
                })
        return result


def get_own_card(tg_id: int) -> Optional[dict]:
    """کارت اختصاصی خود مدیر (برای صفحه «کارت پرداخت من») یا None اگر مدیر نباشد."""
    with SessionLocal() as db:
        admin = _admin_by_tg(db, tg_id)
        if not admin:
            return None
        return {
            "admin_id": admin.id,
            "number": _normalize_card_number(getattr(admin, "card_number", None)),
            "holder": (getattr(admin, "card_holder", None) or "").strip(),
            "note": (getattr(admin, "card_note", None) or "").strip(),
            "full_name": admin.full_name or "",
        }


def set_own_card(tg_id: int, field: str, value: str) -> dict:
    """ثبت/ویرایش یک فیلد کارت اختصاصی مدیر (number|holder|note)."""
    if field not in ("number", "holder", "note"):
        raise ValueError("فیلد کارت نامعتبر است")
    value = str(value or "").strip()
    if field == "number":
        number = _normalize_card_number(value)
        if len(number) != 16:
            raise ValueError("شماره کارت باید دقیقاً ۱۶ رقم باشد؛ بدون فاصله یا خط تیره ارسال کنید.")
        value = number
    elif field == "holder" and not value:
        raise ValueError("نام صاحب حساب را ارسال کنید (برای حذف کارت از دکمه حذف استفاده کنید).")
    with SessionLocal() as db:
        admin = _admin_by_tg(db, tg_id)
        if not admin:
            raise ValueError("رکورد مدیر یافت نشد")
        setattr(admin, f"card_{field}", value or None)
        db.commit()
    return get_own_card(tg_id) or {}


def clear_own_card(tg_id: int) -> bool:
    """حذف کارت اختصاصی مدیر؛ پس از آن کارت مدیر اصلی به کاربرانش نمایش داده می‌شود."""
    with SessionLocal() as db:
        admin = _admin_by_tg(db, tg_id)
        if not admin:
            return False
        admin.card_number = None
        admin.card_holder = None
        admin.card_note = None
        db.commit()
        return True


def owner_admin_tg_ids() -> list[int]:
    """آیدی تلگرام مدیر/مدیران اصلی (گیرندگان نهایی تیکت‌های ارجاع‌شده)."""
    from app.config import settings as _settings
    with SessionLocal() as db:
        ids = list(_settings.super_admin_ids or [])
        ids += list(db.scalars(select(Admin.telegram_id).where(
            Admin.is_active.is_(True), Admin.is_super.is_(True))).all())
        if not ids:  # پیکربندی قدیمی/بدون Super: همه مدیران فعال گیرنده می‌شوند
            ids += list(db.scalars(select(Admin.telegram_id).where(
                Admin.is_active.is_(True))).all())
        return list(dict.fromkeys(ids))


def get_owner_contacts() -> list[dict]:
    """اطلاعات تماسی مدیر اصلی برای نمایش در بخش پشتیبانی کاربر."""
    out = []
    with SessionLocal() as db:
        for tg_id in owner_admin_tg_ids():
            admin = _admin_by_tg(db, tg_id, active_only=True)
            if admin:
                contact = _admin_contact(db, admin)
                if contact:
                    out.append(contact)
            else:  # مدیر اصلی فقط در SUPER_ADMIN_IDS است و هنوز رکورد Admin ندارد
                u = db.scalar(select(User).where(User.telegram_id == tg_id))
                username = u.username if u else None
                display = " ".join(x for x in ((u.first_name if u else None),
                                                (u.last_name if u else None)) if x).strip() or "مدیر اصلی"
                out.append({
                    "id": None, "telegram_id": tg_id, "full_name": None,
                    "username": username, "display_name": display,
                    "url": f"https://t.me/{username}" if username else f"tg://user?id={tg_id}",
                    "is_owner": True, "is_super": True,
                })
    return out


def can_admin_see_user(user_id: int, support_admin_id: Optional[int] = None) -> bool:
    """مدیر اصلی (None) همه را می‌بیند؛ مدیر عادی فقط کاربران با پشتیبان خودش را."""
    if support_admin_id is None:
        return True
    with SessionLocal() as db:
        user = db.get(User, user_id)
        if not user:
            return False
        return _resolve_support_admin_id(db, user) == support_admin_id


# ---------------------------------------------------------------------------
# تنظیمات و متن‌ها و دکمه‌ها
# ---------------------------------------------------------------------------
# کش درون‌پردازه‌ای تنظیمات و متن‌های نمایشی (نسخه 1.3.107): این مقادیر در
# تقریباً هر پیام/کالبک خوانده می‌شوند؛ کش با هر set_setting/set_message_text
# به‌روز می‌شود تا رفتار دقیقاً مثل خواندن تازه از دیتابیس بماند. کلیدهای
# پویای admin_msg_ids:* (آیدی پیام‌های ردیابی‌شده) کش نمی‌شوند چون جای دیگر
# مستقیم در دیتابیس نوشته می‌شوند.
_SETTING_CACHE: dict[str, Optional[str]] = {}
_MSG_TEXT_CACHE: dict[str, Optional[str]] = {}


def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    if not key.startswith("admin_msg_ids:") and key in _SETTING_CACHE:
        v = _SETTING_CACHE[key]
        return default if v is None else v
    with SessionLocal() as db:
        v = db.scalar(select(SystemSetting.value).where(SystemSetting.key == key))
    if not key.startswith("admin_msg_ids:"):
        _SETTING_CACHE[key] = v
    return default if v is None else v


def set_setting(key: str, value: str, description: Optional[str] = None) -> None:
    with SessionLocal() as db:
        row = db.scalar(select(SystemSetting).where(SystemSetting.key == key))
        if row:
            row.value = value
        else:
            db.add(SystemSetting(key=key, value=value, description=description))
        db.commit()
    if not key.startswith("admin_msg_ids:"):
        _SETTING_CACHE[key] = value


def toggle_setting(key: str) -> str:
    cur = get_setting(key, "false")
    new = "false" if cur == "true" else "true"
    set_setting(key, new)
    return new


# ---------------------------------------------------------------------------
# تنظیمات بکاپ روزانه: ساعت اجرا + کانال مقصد (ذخیره در دیتابیس، قابل تغییر از پنل مدیر)
# ---------------------------------------------------------------------------
BACKUP_TIME_KEY = "backup_time"
BACKUP_CHANNEL_KEY = "backup_channel_id"
_BACKUP_TIME_RE = re.compile(r"^\s*(\d{1,2})(?:[:.](\d{1,2}))?[.\s]*$")
_COLON_VARIANTS = {"：": ":", "﹕": ":"}


def _normalize_time_text(value) -> str:
    """حذف نویسه‌های نامرئی (RLM/LRM/ZWNJ و...)، یکسان‌سازی ارقام هر زبان و دو نقطه‌های صفحه‌کلید."""
    out = []
    for ch in str(value or ""):
        _cat = unicodedata.category(ch)
        if _cat in ("Cf", "Cc"):
            continue
        if ch in _COLON_VARIANTS:
            out.append(":")
        elif _cat == "Nd":
            out.append(str(unicodedata.digit(ch)))
        else:
            out.append(ch)
    return "".join(out)


def parse_backup_time(value) -> Optional[str]:
    """ساعت ساده ۱ تا ۲۴ قبول است: «22» -> «22:00»، «8» -> «08:00»، «24» -> «00:00».

    اگر دقیقه هم بدهید (03:30) همان می‌ماند؛ نامعتبر (مثل 25 یا 24:30) -> None.
    """
    m = _BACKUP_TIME_RE.match(_normalize_time_text(value))
    if not m:
        return None
    h = int(m.group(1))
    mi = int(m.group(2)) if m.group(2) else 0
    if h == 24 and mi == 0:
        return "00:00"
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    return f"{h:02d}:{mi:02d}"


def get_backup_time() -> str:
    """ساعت بکاپ روزانه (HH:MM به وقت ایران): تنظیم پنل، وگرنه env، وگرنه 03:00."""
    return (parse_backup_time(get_setting(BACKUP_TIME_KEY))
            or parse_backup_time(getattr(settings, "backup_time", ""))
            or "03:00")


def set_backup_time(value: str) -> str:
    norm = parse_backup_time(value)
    if norm is None:
        raise ValueError("format")
    set_setting(BACKUP_TIME_KEY, norm)
    return norm


BACKUP_AUTO_SEND_KEY = "backup_auto_send"


def get_backup_auto_send() -> bool:
    """ارسال خودکار بکاپ روزانه به کانال روشن است؟ (پیش‌فرض: روشن)"""
    return get_setting(BACKUP_AUTO_SEND_KEY, "true") != "false"


def set_backup_auto_send(enabled: bool) -> bool:
    set_setting(BACKUP_AUTO_SEND_KEY, "true" if enabled else "false")
    return bool(enabled)


def get_backup_channel_id() -> str:
    """مقصد ارسال بکاپ: شناسه عددی کانال (مثل -100...) یا @نام عمومی کانال."""
    for key in (BACKUP_CHANNEL_KEY, "backup_channel", "backup_chat_id"):
        v = (get_setting(key) or "").strip()
        if v:
            return v
    return (getattr(settings, "backup_channel_id", "") or "").strip()


def set_backup_channel_id(value: str) -> str:
    v = str(value or "").strip()
    set_setting(BACKUP_CHANNEL_KEY, v)
    return v


def ensure_backup_defaults() -> None:
    """مقداردهی اولیه تنظیمات بکاپ از env وقتی هنوز در دیتابیس نیستند."""
    if get_setting(BACKUP_TIME_KEY) is None:
        set_setting(BACKUP_TIME_KEY, get_backup_time())
    _chan_env = (getattr(settings, "backup_channel_id", "") or "").strip()
    if _chan_env and get_setting(BACKUP_CHANNEL_KEY) is None:
        set_setting(BACKUP_CHANNEL_KEY, _chan_env)


def get_message_text(key: str) -> Optional[str]:
    if key in _MSG_TEXT_CACHE:
        return _MSG_TEXT_CACHE[key]
    with SessionLocal() as db:
        v = db.scalar(select(BotMessage.text).where(BotMessage.key == key))
    _MSG_TEXT_CACHE[key] = v
    return v


def set_message_text(key: str, text: str) -> None:
    with SessionLocal() as db:
        row = db.scalar(select(BotMessage).where(BotMessage.key == key))
        if row:
            row.text = text
        else:
            db.add(BotMessage(key=key, text=text))
        db.commit()
    _MSG_TEXT_CACHE[key] = text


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


PRODUCT_MIN_DURATION_DAYS = 30
PRODUCT_UNLIMITED_DURATION_DAYS = 3650


def is_user_visible_product(p) -> bool:
    """آیا محصول باید در لیست محصولات کاربر نمایش داده شود؟ (نسخه 1.3.140)

    محصول زیر ۱ ماه (۳۰ روز)، یا با حجم نامحدود (volume_bytes=0)، یا با مدت عملاً
    نامحدود به کاربر نمایش داده نمی‌شود؛ در پنل مدیریت همچنان هست.
    """
    d = int(getattr(p, "duration_days", 0) or 0)
    v = int(getattr(p, "volume_bytes", 0) or 0)
    return PRODUCT_MIN_DURATION_DAYS <= d < PRODUCT_UNLIMITED_DURATION_DAYS and v > 0


def sort_products_display(products) -> list:
    """مرتب‌سازی نمایشی محصولات: مدت کم به زیاد، بعد حجم کم به زیاد (نسخه 1.3.140).

    حجم نامحدود داخل یک مدت آخر می‌آید؛ محصول جدید خودکار سر جایش قرار می‌گیرد.
    """
    def _key(p):
        v = int(getattr(p, "volume_bytes", 0) or 0)
        return (int(getattr(p, "duration_days", 0) or 0),
                v if v > 0 else 1 << 62,
                int(getattr(p, "id", 0) or 0))

    return sorted(list(products or []), key=_key)


def user_visible_products(products) -> list:
    """محصولات قابل نمایش به کاربر، مرتب‌شده (نسخه 1.3.140)."""
    return sort_products_display(
        [p for p in (products or []) if is_user_visible_product(p)])


def admin_visible_products(products) -> list:
    """محصولات قابل نمایش در پنل مدیریت (نسخه 1.3.141).

    زیر ۱ ماه و نامحدود (حجم یا زمان) در خودِ پنل مدیریت هم نمایش داده
    نمی‌شوند؛ در دیتابیس می‌مانند ولی در لیست‌ها/انتخابگرهای مدیریتی نیستند.
    """
    return user_visible_products(products)


def is_formula_product(p) -> bool:
    """آیا محصول فرمولی است (همگام‌شده از MikroTik یا اسم مدت/حجم دارد)؟ (نسخه 1.3.140)"""
    if getattr(p, "um_profile_name", None):
        return True
    return canonical_product_name(
        getattr(p, "name", ""), getattr(p, "duration_days", None),
        getattr(p, "volume_bytes", None)) is not None


def list_product_accounts(product_id: int, page: int = 1,
                          per_page: int = 10) -> Optional[dict]:
    """اکانت‌های یک محصول برای پنل محصول (مشاهده و حذف مدیر اصلی)؛ صفحه‌بندی‌شده."""
    with SessionLocal() as db:
        prod = db.get(Product, int(product_id))
        if not prod:
            return None
        per_page = max(1, int(per_page or 10))
        total = int(db.scalar(select(func.count(UserAccount.id))
                              .where(UserAccount.product_id == prod.id)) or 0)
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(max(1, int(page or 1)), pages)
        rows = db.scalars(select(UserAccount)
                          .where(UserAccount.product_id == prod.id)
                          .order_by(UserAccount.id.desc())
                          .limit(per_page).offset((page - 1) * per_page)).all()
        items = []
        for a in rows:
            d = _account_dict(db, a)
            owner = db.get(User, a.user_id) if a.user_id else None
            d["owner_name"] = (((owner.first_name or "")
                                + (f" {owner.last_name}" if owner.last_name else "")).strip()
                               if owner else "")
            d["owner_telegram_id"] = owner.telegram_id if owner else None
            items.append(d)
        return {"product": prod.name, "product_id": prod.id, "items": items,
                "total": total, "page": page, "pages": pages}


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


def parse_um_profile_name(name: str) -> dict:
    """پارس الگوی نام پروفایل UM مثل 30d-10g / 10g-30d / 1hour-1g (نسخه 1.3.137).

    برمی‌گرداند: {"days": float|None, "gb": float|None, "unlimited": bool}
    توکن سرعت مثل 5m در unlimited-5m نادیده گرفته می‌شود.
    """
    days = gb = None
    unlimited = False
    for tok in [t for t in re.split(r"[-_]+", str(name or "").strip().lower()) if t]:
        if tok in ("unlimited", "infinity", "inf"):
            unlimited = True
            continue
        m = re.fullmatch(r"(\d+(?:\.\d+)?)(d|day|days)", tok)
        if m:
            days = float(m.group(1))
            continue
        m = re.fullmatch(r"(\d+(?:\.\d+)?)(hour|hours|h)", tok)
        if m:
            days = float(m.group(1)) / 24
            continue
        m = re.fullmatch(r"(\d+(?:\.\d+)?)(g|gb)", tok)
        if m:
            gb = float(m.group(1))
            continue
    return {"days": days, "gb": gb, "unlimited": unlimited}


UM_PRICE_PER_GB_KEY = "um_profile_price_per_gb_toman"
UM_PRICE_MONTHLY_KEY = "um_profile_price_monthly_toman"


def um_profile_rates() -> tuple[int, int]:
    """نرخ‌های فرمول قیمت پروفایل UM به تومان: (قیمت هر گیگ، هزینه ماهانه سرور) — نسخه 1.3.137.

    پیش‌فرض: هر گیگ ۵٬۰۰۰ تومان + هر ماه (۳۰ روز) ۳۰٬۰۰۰ تومان؛ از پنل مدیریت قابل تغییر است.
    """
    def _pos_int(key: str, default: int) -> int:
        try:
            return max(0, int(float(str(get_setting(key, None) or default))))
        except (TypeError, ValueError):
            return default

    return (_pos_int(UM_PRICE_PER_GB_KEY, 5000),
            _pos_int(UM_PRICE_MONTHLY_KEY, 30000))


def set_um_profile_rates(per_gb_toman: Optional[int] = None,
                         monthly_toman: Optional[int] = None) -> tuple[int, int]:
    """ذخیره نرخ‌های فرمول قیمت پروفایل UM (تومان) و برگرداندن نرخ‌های جاری.

    با تغییر نرخ، همه محصولات فرمولی خودکار با فرمول جدید قیمت‌گذاری می‌شوند
    (نسخه 1.3.140).
    """
    if per_gb_toman is not None:
        set_setting(UM_PRICE_PER_GB_KEY, str(max(0, int(per_gb_toman))))
    if monthly_toman is not None:
        set_setting(UM_PRICE_MONTHLY_KEY, str(max(0, int(monthly_toman))))
    if per_gb_toman is not None or monthly_toman is not None:
        reprice_formula_products()
    return um_profile_rates()


def reprice_formula_products() -> dict:
    """به‌روزرسانی قیمت همه محصولات فرمولی با نرخ‌های جاری پنل (نسخه 1.3.140).

    محصول فرمولی = محصول همگام‌شده از پروفایل MikroTik یا با اسم مدت/حجم.
    محصولات دستی با اسم سفارشی دست نمی‌خورند.
    برمی‌گرداند: {updated: [{id, name, from_rial, to_toman}], total}
    """
    updated = []
    with SessionLocal() as db:
        prods = db.scalars(select(Product)).all()
        for p in prods:
            if not is_formula_product(p):
                continue
            want = int(um_profile_price_toman(
                int(p.duration_days or 30), int(p.volume_bytes or 0))) * 10
            if int(p.price or 0) != want:
                updated.append({"id": p.id, "name": p.name,
                                "from_rial": int(p.price or 0),
                                "to_toman": want // 10})
                p.price = want
        db.commit()
    return {"updated": updated, "total": len(updated)}


def um_profile_price_toman(duration_days: int, volume_bytes: int,
                           per_gb_toman: Optional[int] = None,
                           monthly_toman: Optional[int] = None) -> int:
    """قیمت محصول از روی پروفایل UM به تومان: هر گیگ × نرخ گیگ + هر ماه (۳۰ روز) × هزینه ماهانه.

    نرخ‌ها اگر داده نشوند از تنظیمات پنل مدیریت خوانده می‌شوند (پیش‌فرض ۵۰۰۰ و ۳۰۰۰۰).
    """
    if per_gb_toman is None or monthly_toman is None:
        _d_gb, _d_month = um_profile_rates()
        if per_gb_toman is None:
            per_gb_toman = _d_gb
        if monthly_toman is None:
            monthly_toman = _d_month
    gb = int(int(volume_bytes or 0) / 1024**3 + 0.5)
    months = max(1, -(-int(duration_days or 30) // 30))
    return gb * int(per_gb_toman) + months * int(monthly_toman)


def _um_gb_key(volume_bytes) -> int:
    """کلید حجم به گیگ صحیح (برای تشخیص پروفایل/محصول تکراری معنایی)."""
    v = int(volume_bytes or 0)
    return int(v / 1024**3 + 0.5) if v else 0


def _is_raw_um_name(name: str) -> bool:
    """آیا نام محصول همان اسم خام پروفایل UM است (مثل 30g-30d) و باید فارسی شود؟"""
    s = str(name or "").strip().lower()
    if not s:
        return False
    parsed = parse_um_profile_name(s)
    if parsed["days"] is None and parsed["gb"] is None and not parsed["unlimited"]:
        return False
    toks = [t for t in re.split(r"[-_\s]+", s) if t]
    if not toks:
        return False
    for tok in toks:
        if tok in ("unlimited", "infinity", "inf"):
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?(d|day|days|hour|hours|h|g|gb|m|mk)", tok):
            continue
        return False
    return True


def duration_days_label(duration_days) -> str:
    """برچسب مدت با قاعدهٔ هر ماه = ۳۰ روز (نسخه 1.3.145).

    ۳۰ روز ← «1 ماه»، ۱۲۰ روز ← «4 ماه»، ۴۵ روز ← «1 ماه و 15 روز»؛
    مدت زیر یک ماه همان روز نمایش داده می‌شود.
    """
    try:
        d = int(duration_days or 0)
    except (TypeError, ValueError):
        d = 0
    if d <= 0:
        return "0 روز"
    if d % 30 == 0:
        return f"{d // 30} ماه"
    if d > 30:
        return f"{d // 30} ماه و {d % 30} روز"
    return f"{d} روز"


def duration_days_e_label(duration_days) -> str:
    """فرم صفتی برچسب مدت (…روزه/…ماهه)؛ مثل duration_days_label با پسوند ه."""
    try:
        d = int(duration_days or 0)
    except (TypeError, ValueError):
        d = 0
    if d <= 0:
        return "0 روزه"
    if d % 30 == 0:
        return f"{d // 30} ماهه"
    if d > 30:
        return f"{d // 30} ماه و {d % 30} روزه"
    return f"{d} روزه"


def um_profile_display_name(duration_days: int, volume_bytes: int,
                            validity_seconds=None, parsed=None) -> str:
    """نام نمایشی فارسی محصول همگام‌شده از پروفایل UM (نسخه 1.3.138).

    مثال: پروفایل 30g-30d می‌شود «1 ماه - 30 گیگ» (هر ماه = ۳۰ روز)؛ مدت کمتر
    از یک روز به ساعت (1hour-1g ← «1 ساعت - 1 گیگ») و حجم نامحدود «نامحدود».
    اسم خام پروفایل همچنان در um_profile_name برای اتصال به MikroTik می‌ماند.
    """
    parsed = parsed or {}
    dur = None
    if validity_seconds:
        sec = int(validity_seconds)
        if sec < 86400:
            dur = f"{max(1, round(sec / 3600))} ساعت"
    if dur is None and parsed.get("days") is not None and float(parsed["days"]) < 1:
        dur = f"{max(1, round(float(parsed['days']) * 24))} ساعت"
    if dur is None:
        dur = duration_days_label(duration_days or 30)
    vol_bytes = int(volume_bytes or 0)
    if vol_bytes:
        gb = vol_bytes / 1024**3
        gbi = int(gb + 0.5)
        vol = f"{gbi} گیگ" if abs(gb - gbi) <= 0.2 else f"{gb:.1f} گیگ"
    elif parsed.get("gb"):
        gb = float(parsed["gb"])
        vol = f"{int(gb)} گیگ" if gb == int(gb) else f"{gb:.1f} گیگ"
    else:
        vol = "نامحدود"
    return f"{dur} - {vol}"


_FA_DIGIT_TABLE = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _fa_to_en_digits(s) -> str:
    return (str(s or "").translate(_FA_DIGIT_TABLE)
            .replace("٫", ".").replace("٬", "").replace(",", "").strip())


def parse_persian_volume_name(name: str) -> Optional[dict]:
    """پارس نام فارسی مدت/حجم مثل «20گیگ-30روز» یا «1 ماه - 20 گیگ» (نسخه 1.3.139).

    واحد ماه هم پذیرفته می‌شود و به روز تبدیل می‌شود (هر ماه = ۳۰ روز،
    نسخه 1.3.145). برمی‌گرداند: {"days": float|None, "hours": float|None,
    "gb": float|None, "unlimited": bool} یا None اگر کل اسم دقیقاً همین فرم
    نباشد (اسم‌های بازاری مثل «بسته 30 روزه» دست نمی‌خورند).
    """
    s = _fa_to_en_digits(name).lower()
    if not s:
        return None
    num = r"(\d+(?:\.\d+)?)"
    unit = r"(روز|ساعت|ماهه|ماه)"

    def _days(unit_s: str, val: float):
        if unit_s in ("ماه", "ماهه"):
            return val * 30
        return val if unit_s == "روز" else None

    m = re.fullmatch(num + r"\s*" + unit + r"\s*-\s*" + num + r"\s*گیگ", s)
    if m:
        return {"days": _days(m.group(2), float(m.group(1))),
                "hours": float(m.group(1)) if m.group(2) == "ساعت" else None,
                "gb": float(m.group(3)), "unlimited": False}
    m = re.fullmatch(num + r"\s*گیگ\s*-\s*" + num + r"\s*" + unit, s)
    if m:
        return {"days": _days(m.group(3), float(m.group(2))),
                "hours": float(m.group(2)) if m.group(3) == "ساعت" else None,
                "gb": float(m.group(1)), "unlimited": False}
    m = re.fullmatch(num + r"\s*" + unit + r"\s*-\s*نامحدود", s)
    if m:
        return {"days": _days(m.group(2), float(m.group(1))),
                "hours": float(m.group(1)) if m.group(2) == "ساعت" else None,
                "gb": None, "unlimited": True}
    m = re.fullmatch(r"نامحدود\s*-\s*" + num + r"\s*" + unit, s)
    if m:
        return {"days": _days(m.group(2), float(m.group(1))),
                "hours": float(m.group(1)) if m.group(2) == "ساعت" else None,
                "gb": None, "unlimited": True}
    return None


def _is_measurement_name(name: str) -> bool:
    """آیا اسم محصول فقط مدت/حجم است (لاتین خام یا فارسی با هر ترتیب/فاصله‌ای)؟"""
    return bool(_is_raw_um_name(name) or parse_persian_volume_name(name))


def canonical_product_name(name: str, duration_days=None,
                           volume_bytes=None) -> Optional[str]:
    """فرم یکدست نام محصول «1 ماه - 20 گیگ» (هر ماه = ۳۰ روز؛ نسخه 1.3.145).

    اگر اسم فعلی فرم مدت/حجم داشته باشد (هر ترتیب و فاصله‌ای، فارسی یا لاتین)
    نام یکدست برمی‌گرداند وگرنه None. مدت/حجم ذخیره‌شده محصول معتبرتر از
    عدد داخل اسم است؛ واحد ساعت از اسم حفظ می‌شود.
    """
    parsed_fa = parse_persian_volume_name(name)
    if parsed_fa is not None:
        parsed = {"days": (parsed_fa["hours"] / 24 if parsed_fa["hours"]
                           else parsed_fa["days"]),
                  "gb": parsed_fa["gb"], "unlimited": parsed_fa["unlimited"]}
    elif _is_raw_um_name(name):
        parsed = parse_um_profile_name(name)
    else:
        return None
    dur = int(duration_days or 0)
    if not dur and parsed.get("days"):
        _d = float(parsed["days"])
        dur = max(1, int(_d) if _d == int(_d) else int(_d) + 1)
    vol = int(volume_bytes or 0)
    if not vol and parsed.get("gb"):
        vol = int(float(parsed["gb"]) * 1024**3)
    return um_profile_display_name(dur or 30, vol, None, parsed)


def normalize_product_names() -> dict:
    """یکدست‌سازی نام همه محصولات با فرمت مدت/حجم (نسخه 1.3.139).

    اسم‌هایی مثل «20گیگ-30روز» به «1 ماه - 20 گیگ» تبدیل می‌شوند؛ اسم‌های
    سفارشی غیرمدت/حجم دست نمی‌خورند. برمی‌گرداند: {renamed: [{id, from, to}], total}
    """
    renamed = []
    with SessionLocal() as db:
        prods = db.scalars(select(Product).order_by(Product.id)).all()
        for p in prods:
            canon = canonical_product_name(p.name, p.duration_days,
                                           p.volume_bytes)
            if canon and canon != p.name:
                renamed.append({"id": p.id, "from": p.name, "to": canon})
                p.name = canon
        db.commit()
    return {"renamed": renamed, "total": len(renamed)}


def um_profile_token_name(duration_days: int, volume_bytes: int) -> str:
    """نام توکنی پروفایل UM از روی مدت/حجم برای ساخت خودکار (نسخه 1.3.143).

    مثال: ۱۲۰ روز و ۳۰ گیگ ← «120d-30g»؛ حجم نامحدود ← «120d-unlimited».
    """
    d = max(1, int(duration_days or 30))
    v = int(volume_bytes or 0)
    if not v:
        return f"{d}d-unlimited"
    return f"{d}d-{int(v / 1024**3 + 0.5)}g"


UM_PRODUCT_RATE_RX = "7M"
UM_PRODUCT_RATE_TX = "7M"


def _um_rate_ok(v) -> bool:
    """آیا نرخ لیمیتیشن دقیقاً استاندارد محصول (7M) است؟ (نسخه 1.3.146)"""
    return str(v or "").strip().upper().replace(" ", "") == "7M"


def preview_um_profiles(server_id: int) -> list[dict]:
    """پیش‌نمایش همگام‌سازی پروفایل‌های UM یک سرور به محصول (نسخه 1.3.138).

    مدت از validity پروفایل و حجم از transfer-limit لیمیتیشن لینک‌شده خوانده
    می‌شود؛ نام پروفایل فقط جای خالی‌ها را پر می‌کند. پروفایل‌هایی که از نظر
    مدت+حجم یکی‌اند (مثل 30d-30g و 30g-30d) یک مورد یکتا شمرده می‌شوند و
    بقیه «تکراری» اعلام می‌شوند. نام نمایشی محصول فارسی و ماهانه است (1 ماه - 30 گیگ).
    exists یعنی محصول همگام‌شده‌ای با اتصال به همین پروفایل از قبل در ربات هست.
    """
    from app.mikrotik import user_manager as um
    rows = um.list_um_profiles_detailed(int(server_id))
    with SessionLocal() as db:
        prods = db.scalars(select(Product)).all()

    def _srv_ok(p) -> bool:
        return (not p.server_ids or int(server_id) in p.server_ids)

    def _vol_key(v) -> object:
        v = int(v or 0)
        return _um_gb_key(v) if v else "inf"

    raw_items = []
    for r in rows:
        parsed = parse_um_profile_name(r["name"])
        if r.get("validity_seconds"):
            duration_days = max(1, -(-int(r["validity_seconds"]) // 86400))
        elif parsed["days"]:
            _d = float(parsed["days"])
            duration_days = max(1, int(_d) if _d == int(_d) else int(_d) + 1)
        else:
            duration_days = 30
        volume = int(r.get("transfer_limit") or 0)
        if not volume and parsed["gb"]:
            volume = int(float(parsed["gb"]) * 1024**3)
        rate = ""
        _lims137 = list(r.get("limitations") or [])
        if _lims137:
            _l0 = _lims137[0]
            if _l0.get("rate_rx") or _l0.get("rate_tx"):
                rate = f"{_l0.get('rate_rx') or '0'}/{_l0.get('rate_tx') or '0'}"
        _rate_ok = bool(_lims137) and all(
            _um_rate_ok(_l.get("rate_rx")) and _um_rate_ok(_l.get("rate_tx"))
            for _l in _lims137)
        raw_items.append({
            "name": r["name"], "validity": r.get("validity") or "",
            "duration_days": duration_days, "volume_bytes": volume,
            "gb": round(volume / 1024**3, 1) if volume else (float(parsed["gb"]) if parsed["gb"] else 0),
            "price_toman": um_profile_price_toman(duration_days, volume),
            "rate": rate, "rate_ok": bool(_rate_ok),
            "rate_fix_needed": not bool(_rate_ok),
            # حجم واقعی هر لیمیتیشن لینک‌شده برای تشخیص ناهماهنگی با حجم محصول (1.3.147)
            "transfer_limits": [int(_l.get("transfer_limit") or 0) for _l in _lims137],
            "display_name": um_profile_display_name(
                duration_days, volume, r.get("validity_seconds"), parsed),
        })
    # گروه‌بندی پروفایل‌های تکراری معنایی (مدت+حجم یکسان، اسم متفاوت)
    groups: dict = {}
    order: list = []
    for ri in raw_items:
        key = (int(ri["duration_days"]), _vol_key(ri["volume_bytes"]))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(ri)
    items = []
    for key in order:
        grp = groups[key]
        names = [ri["name"] for ri in grp]
        # نماینده گروه: پروفایلی که محصول موجود به آن وصل است اولویت دارد
        rep = grp[0]
        for ri in grp:
            if any(p.um_profile_name == ri["name"] and _srv_ok(p) for p in prods):
                rep = ri
                break
        def _is_candidate(p) -> bool:
            # فقط محصول همگام‌شده قبلی کاندید است: وصل به یکی از پروفایل‌های
            # گروه، یا اسمش اسم خام/فارسی‌شده همان پروفایل است (محصول دستیِ
            # هم‌مدت/هم‌حجم دست نمی‌خورد تا اشتباهی تکراری شمرده نشود).
            if not _srv_ok(p):
                return False
            if p.um_profile_name in names or p.name in names:
                return True
            return (str(p.name or "") == rep["display_name"]
                    and int(p.duration_days or 0) == int(rep["duration_days"])
                    and _vol_key(p.volume_bytes) == key[1])

        exact = sorted((p for p in prods if _is_candidate(p)),
                       key=lambda p: p.id)
        keeper = exact[0] if exact else None
        exact_ids = {p.id for p in exact}
        dup_prods = []
        seen_ids = set()
        for p in exact:
            if keeper and p.id == keeper.id:
                continue
            if p.id in seen_ids:
                continue
            seen_ids.add(p.id)
            dup_prods.append(p)
        fix_eligible = bool(keeper and (keeper.id in exact_ids
                                        or _is_raw_um_name(keeper.name)))
        cur_rial = int(keeper.price or 0) if keeper else None
        price_toman = int(rep["price_toman"])
        # حجم هدف روی MikroTik: اگر محصول متصل هست حجم خود محصول منبع حقیقت است،
        # وگرنه حجم خوانده‌شده از پروفایل (که محصول تازه با همان ساخته می‌شود) (1.3.147)
        _vol_target = int(keeper.volume_bytes or 0) if keeper else int(rep["volume_bytes"])
        _volume_fix_needed = any(
            (not ri.get("transfer_limits"))
            or any(int(_t or 0) != _vol_target for _t in (ri.get("transfer_limits") or []))
            for ri in grp)
        items.append({
            "name": rep["name"], "profile_names": names,
            "duplicate_profiles": [n for n in names if n != rep["name"]],
            "display_name": rep["display_name"],
            "validity": rep["validity"],
            "duration_days": int(rep["duration_days"]),
            "volume_bytes": int(rep["volume_bytes"]), "gb": rep["gb"],
            "price_toman": price_toman, "exists": bool(keeper),
            "user_visible": bool(
                PRODUCT_MIN_DURATION_DAYS <= int(rep["duration_days"])
                < PRODUCT_UNLIMITED_DURATION_DAYS
                and int(rep["volume_bytes"]) > 0),
            "rate": rep["rate"],
            "rate_ok": not any(ri.get("rate_fix_needed") for ri in grp),
            "rate_fix_needed": any(ri.get("rate_fix_needed") for ri in grp),
            "volume_target_bytes": int(_vol_target),
            "volume_fix_needed": bool(_volume_fix_needed),
            "product_id": keeper.id if keeper else None,
            "current_price_rial": cur_rial,
            "fix_needed": bool(fix_eligible and keeper
                               and cur_rial != price_toman * 10),
            "rename_needed": bool(
                keeper and (keeper.name in names
                            or _is_measurement_name(keeper.name))
                and keeper.name != rep["display_name"]),
            "duplicate_products": [
                {"id": p.id, "name": p.name, "price": int(p.price or 0)}
                for p in dup_prods],
        })
    return items


def import_um_profiles(server_id: int, names: Optional[list] = None) -> dict:
    """ساخت/اصلاح محصولات ربات از پروفایل‌های UM سرور (نسخه 1.3.138).

    پروفایل‌های جدید با نام نمایشی فارسی و قیمت فرمول (نرخ‌های پنل مدیریت)
    ساخته و به پروفایل و سرور متصل می‌شوند؛ محصول موجودِ متصل اگر قیمتش با
    فرمول نمی‌خواند اصلاح و اسم خامش فارسی می‌شود. سرعت لیمیتیشن همه
    پروفایل‌های این گروه روی MikroTik هم استاندارد محصول (7M/7M) می‌شود و
    اگر رعایت نشده بود همان‌جا اصلاح می‌گردد (نسخه 1.3.146). محصولات تکراری
    (همان مدت+حجم روی سرور) حذف می‌شوند؛ اگر سابقه اکانت/سفارش داشته باشند
    فقط غیرفعال می‌شوند. برمی‌گرداند: {created, skipped, fixed, removed_duplicates,
    renamed, merged, rate_fixed, rate_errors, server_id}
    """
    from app.mikrotik import user_manager as _um_rates
    created, skipped, fixed = [], [], []
    removed_duplicates, renamed, merged = [], [], []
    rate_fixed, rate_errors = [], []
    volume_fixed, volume_errors = [], []
    for it in preview_um_profiles(int(server_id)):
        if names is not None and it["name"] not in names \
                and not any(n in names for n in it.get("profile_names") or []):
            continue
        display = it.get("display_name") or it["name"]
        if it.get("duplicate_profiles"):
            merged.append({"name": display,
                           "profiles": list(it.get("profile_names") or [])})
        if it.get("rate_fix_needed") or it.get("volume_fix_needed"):
            _vt147 = it.get("volume_target_bytes")
            _vt147 = int(it.get("volume_bytes") or 0) if _vt147 is None else int(_vt147)
            for _pn146 in list(it.get("profile_names") or [it["name"]]):
                try:
                    # هم سرعت استاندارد 7M/7M و هم حجم دقیق محصول (transfer-limit)
                    # روی لیمیتیشن‌های این پروفایل روی MikroTik اصلاح می‌شود (1.3.147)
                    _rr146 = _um_rates.ensure_profile_rates(
                        int(server_id), str(_pn146),
                        UM_PRODUCT_RATE_RX, UM_PRODUCT_RATE_TX,
                        volume_bytes=_vt147)
                    _rate_ch146 = ((_rr146 or {}).get("rate_changed")
                                   if isinstance(_rr146, dict) and "rate_changed" in _rr146
                                   else None)
                    for _ln146 in (_rate_ch146 if _rate_ch146 is not None
                                   else ((_rr146 or {}).get("changed") or [])):
                        rate_fixed.append({"name": display, "profile": str(_pn146),
                                           "limitation": str(_ln146)})
                    for _ln147 in (_rr146 or {}).get("volume_changed") or []:
                        volume_fixed.append({"name": display, "profile": str(_pn146),
                                             "limitation": str(_ln147),
                                             "volume_bytes": int(_vt147)})
                except Exception as _e146:  # noqa: BLE001 — خطای یک پروفایل سینک را نخواباند
                    rate_errors.append({"name": display, "profile": str(_pn146),
                                        "error": str(_e146)[:200]})
                    if it.get("volume_fix_needed") and not it.get("rate_fix_needed"):
                        volume_errors.append({"name": display, "profile": str(_pn146),
                                              "error": str(_e146)[:200]})
        if it["exists"]:
            skipped.append(display)
            if it.get("product_id") and (it.get("fix_needed")
                                         or it.get("rename_needed")
                                         or not it.get("user_visible", True)):
                _want = int(it["price_toman"]) * 10
                with SessionLocal() as db:
                    _kp = db.get(Product, int(it["product_id"]))
                    if _kp:
                        if it.get("rename_needed"):
                            renamed.append({"from": _kp.name, "to": display})
                            _kp.name = display
                        if it.get("fix_needed"):
                            _old = int(_kp.price or 0)
                            _kp.price = _want
                            fixed.append({"name": display, "from_rial": _old,
                                          "to_toman": int(it["price_toman"])})
                        if not it.get("user_visible", True):
                            _kp.is_hidden = True
                    db.commit()
            for _dup in it.get("duplicate_products") or []:
                try:
                    delete_product(int(_dup["id"]))
                    removed_duplicates.append(
                        {"name": _dup["name"], "mode": "deleted"})
                except Exception:  # noqa: BLE001
                    _mode = "deleted"
                    with SessionLocal() as db:
                        _dp = db.get(Product, int(_dup["id"]))
                        if _dp:
                            _dp.is_active = False
                            db.commit()
                            _mode = "deactivated"
                    removed_duplicates.append(
                        {"name": _dup["name"], "mode": _mode})
            continue
        p = create_product({
            "name": display, "price": int(it["price_toman"]) * 10,
            "duration_days": int(it["duration_days"]),
            "volume_bytes": int(it["volume_bytes"]),
            "um_profile_name": it["name"], "server_ids": [int(server_id)],
            "is_hidden": not bool(it.get("user_visible", True)),
            "description": f"همگام‌سازی خودکار از پروفایل MikroTik سرور #{int(server_id)} (نسخه 1.3.138)",
        })
        created.append({"name": p.name, "profile": it["name"],
                        "price_toman": int(it["price_toman"]),
                        "duration_days": int(it["duration_days"]),
                        "volume_bytes": int(it["volume_bytes"])})
    return {"created": created, "skipped": skipped, "fixed": fixed,
            "removed_duplicates": removed_duplicates, "renamed": renamed,
            "merged": merged, "rate_fixed": rate_fixed,
            "rate_errors": rate_errors,
            "volume_fixed": volume_fixed, "volume_errors": volume_errors,
            "server_id": int(server_id)}


def fix_all_product_profile_rates(server_id: Optional[int] = None) -> dict:
    """اعمال سرعت استاندارد (7M/7M، نسخه 1.3.146) و حجم دقیق هر محصول روی MikroTik (نسخه 1.3.147).

    برای هر محصول، پروفایل متصلش (یا لیمیتیشن پروفایل خودکار قدیمی vpn-…)
    روی سرورهای مرتبطش خوانده می‌شود؛ اگر نرخ لیمیتیشن‌های لینک‌شده‌اش 7M/7M
    نبود یا transfer-limit آن با حجم خود محصول نمی‌خواند، همان‌جا روی
    MikroTik اصلاح می‌شود (حجم محصول منبع حقیقت است). خطای یک سرور بقیه را
    متوقف نمی‌کند.
    برمی‌گرداند: {changed: [{server_id, profile, limitation}],
                   volume_changed: [{server_id, profile, limitation, volume_bytes}],
                   errors: [...], servers, profiles}
    """
    from app.mikrotik import user_manager as um
    with SessionLocal() as db:
        if server_id is None:
            _servers = [int(s.id) for s in db.scalars(
                select(MikroTikServer).where(MikroTikServer.is_active.is_(True))).all()]
        else:
            _servers = [int(server_id)]
        _active = set(_servers)
        _prods = sorted(db.scalars(select(Product)).all(),
                        key=lambda _p: int(getattr(_p, "id", 0) or 0))
        # نام پروفایل/لیمیت ← حجم محصول (هر سطر هدف مالک مشخص دارد تا حجمش اعمال شود)
        _targets: dict[int, dict] = {int(_sid): {} for _sid in _servers}
        _lim_targets: dict[int, dict] = {int(_sid): {} for _sid in _servers}
        for _p in _prods:
            _sids = [int(x) for x in (_p.server_ids or []) if int(x) in _active] \
                if _p.server_ids else list(_servers)
            _bound146 = str(getattr(_p, "um_profile_name", None) or "").strip()
            _pvol147 = int(getattr(_p, "volume_bytes", 0) or 0)
            for _sid146 in _sids:
                if _bound146:
                    _targets.setdefault(int(_sid146), {}).setdefault(_bound146, _pvol147)
                else:
                    _legacy146 = f"vpn-{_p.name}".replace(" ", "_")[:50]
                    _lim_targets.setdefault(int(_sid146), {}).setdefault(
                        f"{_legacy146}-lim", _pvol147)
    _changed, _errors, _vol_changed = [], [], []
    _n_profiles = 0
    for _sid146 in _servers:
        for _pn146, _pvol146 in sorted((_targets.get(int(_sid146)) or {}).items()):
            _n_profiles += 1
            try:
                _rr146 = um.ensure_profile_rates(
                    int(_sid146), str(_pn146),
                    UM_PRODUCT_RATE_RX, UM_PRODUCT_RATE_TX,
                    volume_bytes=int(_pvol146))
                for _ln146 in (_rr146 or {}).get("changed") or []:
                    _changed.append({"server_id": int(_sid146),
                                     "profile": str(_pn146),
                                     "limitation": str(_ln146)})
                for _ln147 in (_rr146 or {}).get("volume_changed") or []:
                    _vol_changed.append({"server_id": int(_sid146),
                                         "profile": str(_pn146),
                                         "limitation": str(_ln147),
                                         "volume_bytes": int(_pvol146)})
            except Exception as _e146:  # noqa: BLE001 — سرور/پروفایل بعدی هم امتحان شود
                _errors.append({"server_id": int(_sid146), "profile": str(_pn146),
                                "error": str(_e146)[:200]})
        for _ln146, _lvol146 in sorted((_lim_targets.get(int(_sid146)) or {}).items()):
            try:
                if um.ensure_limitation_rates(
                        int(_sid146), str(_ln146),
                        UM_PRODUCT_RATE_RX, UM_PRODUCT_RATE_TX,
                        volume_bytes=int(_lvol146)):
                    _changed.append({"server_id": int(_sid146), "profile": None,
                                     "limitation": str(_ln146)})
            except Exception as _e146:  # noqa: BLE001
                _errors.append({"server_id": int(_sid146), "profile": None,
                                "limitation": str(_ln146),
                                "error": str(_e146)[:200]})
    return {"changed": _changed, "volume_changed": _vol_changed, "errors": _errors,
            "servers": len(_servers), "profiles": _n_profiles}


def parse_positive_int(raw, field_fa: str = "مقدار") -> int:
    """پارس ورودی عددی مدیر به‌صورت صحیحِ مثبت (نسخه 1.3.148).

    فقط رقم‌های صحیح بزرگ‌تر از صفر پذیرفته‌اند: اعشار (مثل 1.5)، صفر، منفی
    و متن رد می‌شوند. ارقام فارسی/عربی به انگلیسی برمی‌گردند و فاصله/ویرگول
    جداکننده هزار حذف می‌شود؛ پس «۳۰» و «30» هر دو ۳۰‌اند.
    """
    _t = (_fa_to_en_digits(raw).replace(" ", "").replace("_", ""))
    if not re.fullmatch(r"[0-9]+", _t or ""):
        raise ValueError(f"مقدار «{field_fa}» باید یک عدد صحیح مثبت باشد؛ مثلاً 4")
    _v = int(_t)
    if _v <= 0:
        raise ValueError(f"مقدار «{field_fa}» باید یک عدد صحیح مثبت باشد؛ مثلاً 4")
    return _v


def duration_months_to_days(raw, field_fa: str = "مدت (ماه)") -> int:
    """تبدیل تعداد ماهِ ورودی مدیر به روز ذخیره‌شده (هر ماه = ۳۰ روز؛ نسخه 1.3.145).

    از نسخه 1.3.148 ماه فقط به‌صورت عدد صحیح مثبت گرفته می‌شود (اعشار مثل
    1.5 و صفر/منفی رد می‌شوند)؛ ارقام فارسی هم پذیرفته‌اند.
    """
    return parse_positive_int(raw, field_fa) * 30


def _parse_int(raw: str, field_fa: str) -> int:
    try:
        return int(str(raw).replace(",", "").replace("٬", "").strip())
    except (TypeError, ValueError):
        raise ValueError(f"مقدار «{field_fa}» باید عدد باشد")


def parse_price_delta(raw: str) -> int:
    """پارس مبلغ تغییر دسته‌جمعی قیمت (نسخه 1.3.121): علامت‌دار؛ بدون علامت = افزایش.
    ورودی به تومان است و به ریال برگردانده می‌شود (نسخه 1.3.131)."""
    t = (str(raw or "").strip().replace(",", "").replace("٬", "")
         .replace(" ", "").replace("−", "-"))
    try:
        v = int(t)
    except (TypeError, ValueError):
        raise ValueError("مبلغ باید عدد باشد؛ مثلاً 10000 برای افزایش یا -5000 برای کاهش")
    if v == 0:
        raise ValueError("مبلغ صفر تغییری ایجاد نمی‌کند")
    return v * 10


def bulk_adjust_product_prices(delta_rial: int) -> dict:
    """اضافه/کسر مبلغ ثابت (ریال) به قیمت همه محصولات (نسخه 1.3.121).

    قیمت هیچ محصولی کمتر از صفر نمی‌شود؛ محصولاتی که به کف صفر می‌رسند شمرده
    می‌شوند. خروجی: {"changed": تعداد تغییرکرده، "clamped": تعداد رسیده به صفر، "total": کل}.
    """
    delta = int(delta_rial or 0)
    if delta == 0:
        raise ValueError("مبلغ صفر تغییری ایجاد نمی‌کند")
    with SessionLocal() as db:
        rows = db.scalars(select(Product)).all()
        changed = clamped = 0
        for p in rows:
            raw_new = int(p.price or 0) + delta
            new_price = max(0, raw_new)
            if new_price != int(p.price or 0):
                p.price = new_price
                changed += 1
                if raw_new < 0:
                    clamped += 1
        db.commit()
        return {"changed": changed, "clamped": clamped, "total": len(rows)}


def update_product_field(product_id: int, field: str, raw: str) -> tuple[bool, str]:
    with SessionLocal() as db:
        p = db.get(Product, product_id)
        if not p:
            return False, "محصول یافت نشد"
        try:
            if field == "name":
                p.name = raw.strip()
            elif field == "price":
                p.price = _parse_int(raw, "قیمت") * 10
            elif field == "duration_days":
                # مدت در پنل به ماه گرفته می‌شود و به روز ذخیره می‌شود (1.3.145)
                p.duration_days = duration_months_to_days(raw, "مدت (ماه)")
            elif field == "volume_gb":
                # حجم فقط عدد صحیح مثبت (گیگابایت) است (نسخه 1.3.148)
                gb = parse_positive_int(raw, "حجم (گیگابایت)")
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
        if field in ("name", "duration_days", "volume_gb"):
            # اسم مدت/حجم با مدت/حجم جدید دوباره یکدست و ماهانه می‌شود (1.3.145)
            _canon_upd = canonical_product_name(
                p.name, p.duration_days, p.volume_bytes)
            if _canon_upd:
                p.name = _canon_upd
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
            select(func.count(UserAccount.id)).where(
                or_(UserAccount.product_id == product_id,
                    UserAccount.reserve_product_id == product_id))) or 0
        ord_count = db.scalar(
            select(func.count(Order.id)).where(Order.product_id == product_id)) or 0
        if acc_count or ord_count:
            raise ValueError(
                f"این محصول {acc_count} اکانت و {ord_count} سفارش دارد و قابل حذف نیست؛ "
                "برای توقف فروش آن را غیرفعال کنید.")
        db.delete(p)
        db.commit()
        return True


def get_order_summary(order_id: int) -> Optional[dict]:
    """خلاصه یک سفارش برای صفحه تأیید حذف در پنل مدیریت."""
    with SessionLocal() as db:
        o = db.get(Order, int(order_id))
        if not o:
            return None
        u = db.get(User, o.user_id) if o.user_id else None
        prod = db.get(Product, o.product_id) if o.product_id else None
        return {"id": o.id, "product": prod.name if prod else "—",
                "product_id": o.product_id, "amount": o.amount, "method": o.payment_method,
                "status": o.status, "user_tg": u.telegram_id if u else None,
                "account_id": o.account_id, "created_at": _aware(o.created_at)}


def list_product_orders(product_id: int, page: int = 1,
                        per_page: int = 10) -> Optional[dict]:
    """سفارش‌های یک محصول برای پنل محصول (حذف مدیر اصلی)؛ صفحه‌بندی‌شده."""
    with SessionLocal() as db:
        prod = db.get(Product, int(product_id))
        if not prod:
            return None
        per_page = max(1, int(per_page or 10))
        total = int(db.scalar(select(func.count(Order.id))
                              .where(Order.product_id == prod.id)) or 0)
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(max(1, int(page or 1)), pages)
        rows = db.scalars(select(Order).where(Order.product_id == prod.id)
                          .order_by(Order.id.desc()).limit(per_page)
                          .offset((page - 1) * per_page)).all()
        items = []
        for o in rows:
            u = db.get(User, o.user_id) if o.user_id else None
            items.append({"id": o.id, "amount": o.amount, "method": o.payment_method,
                          "status": o.status,
                          "user_tg": u.telegram_id if u else None,
                          "created_at": _aware(o.created_at)})
        return {"product": prod.name, "product_id": prod.id, "items": items,
                "total": total, "page": page, "pages": pages}


def delete_order_for_admin(order_id: int, actor_id: Optional[int] = None) -> dict:
    """حذف رکورد سفارش و وابسته‌هایش (فقط مدیر اصلی از پنل مدیریت صدا می‌زند).

    پرداخت/رسید/پورسانت وابسته حذف و ارجاع اکانت ساخته‌شده خالی می‌شود؛ موجودی
    کیف پول و خود اکانت دست نمی‌خورند. حذف در گزارش ممیزی ثبت می‌شود تا محصول
    (بعد از حذف اکانت‌هایش) قابل حذف شود.
    """
    with SessionLocal() as db:
        o = db.get(Order, int(order_id))
        if not o:
            raise ValueError("سفارش یافت نشد")
        _oid, _pid = o.id, o.product_id
        _amount, _status = o.amount, o.status
        db.execute(sa_update(UserAccount).where(UserAccount.order_id == _oid)
                   .values(order_id=None))
        for _m in (Payment, PaymentReceipt, Commission):
            db.execute(sa_delete(_m).where(_m.order_id == _oid))
        db.delete(o)
        _audit(db, "admin" if actor_id else "system", actor_id, "order_deleted",
               "order", _oid, {"product_id": _pid, "amount": _amount, "status": _status})
        db.commit()
        return {"order_id": _oid, "product_id": _pid}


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
    _SETTING_CACHE.pop(DEFAULT_OVPN_NAME_KEY, None)
    _SETTING_CACHE.pop(DEFAULT_OVPN_B64_KEY, None)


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


def search_users(query: str, limit: int = 20,
                 support_admin_id: Optional[int] = None) -> list[dict]:
    """جستجوی تقریبی کاربر با بخشی از نام/نام خانوادگی/نام کاربری/شماره/یوزر OpenVPN/کامنت اکانت.

    لازم نیست نام کامل را بدانید: بخشی از نام (با یا بدون فاصله، با @ یا بی‌آن،
    با حروف فارسی/عربی متفاوت) یا بخشی از کامنت اکانت (نسخه 1.3.168) هم نتیجه
    می‌دهد؛ نتایج بر اساس میزان تطابق مرتب می‌شوند.
    """
    raw = (query or "").strip()
    if not raw:
        return []
    _fa = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
    q_digits = "".join(ch for ch in raw.translate(_fa) if ch.isdigit())
    q_norm = _search_norm(raw)
    q_nospace = q_norm.replace(" ", "")
    with SessionLocal() as db:
        _backfill_support_admins(db)
        _users_q = select(User)
        if support_admin_id is not None:
            _users_q = _users_q.where(User.support_admin_id == support_admin_id)
        users = db.scalars(_users_q).all()
        # نام‌های کاربری OpenVPN و کامنت‌های هر مالک (برای جستجو با بخشی از یوزر سرویس
        # یا بخشی از کامنت اکانت — نسخه 1.3.168)
        acc_names: dict[int, list[str]] = {}
        acc_comments: dict[int, list[str]] = {}
        for a in db.scalars(select(UserAccount).where(
                UserAccount.user_id.is_not(None))).all():
            acc_names.setdefault(a.user_id, []).append(str(a.username or ""))
            acc_comments.setdefault(a.user_id, []).append(str(getattr(a, "comment", "") or ""))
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
                    # دقیق (۹۰) و پیشوند (۶۵) بالاتر از تطابق جزئی (۵۵) می‌آیند تا
                    # یوزرنیم کامل بین ده‌ها اکانت هم‌پیشوند گم نشود (نسخه 1.3.170)
                    if _an_n == q_norm:
                        score = max(score, 90)
                    elif _an_n.startswith(q_norm):
                        score = max(score, 65)
                    else:
                        score = max(score, 55)
            # جستجو با بخشی از کامنت اکانت (نسخه 1.3.168)
            for _cm in acc_comments.get(u.id, []):
                _cm_n = _search_norm(_cm)
                if q_norm and _cm_n and (q_norm in _cm_n
                                         or (q_nospace and q_nospace in _cm_n.replace(" ", ""))):
                    score = max(score, 40)
                    break
            if score:
                scored.append((score, u))
        scored.sort(key=lambda t: (t[0], t[1].joined_at or _now(), t[1].id), reverse=True)
        return [{"id": u.id, "telegram_id": u.telegram_id, "username": u.username,
                 "first_name": u.first_name, "last_name": u.last_name,
                 "phone_number": u.phone_number, "status": u.status,
                 "support_admin_id": u.support_admin_id}
                for _sc, u in scored[:max(1, int(limit or 20))]]

def search_unclaimed_accounts(query: str, limit: int = 20) -> list[dict]:
    """جستجو در اکانت‌های ایمپورت‌شده از MikroTik که هنوز مالک تلگرام ندارند (user_id خالی).

    این اکانت‌ها کاربر تلگرام نیستند پس در search_users دیده نمی‌شوند؛ جستجو با بخشی از
    نام کاربری OpenVPN یا بخشی از کامنت اکانت (نسخه 1.3.168) آن‌ها را پیدا می‌کند
    تا مدیر شعبه اکانت را باز و کد Claim بسازد.
    """
    raw = (query or "").strip()
    if not raw:
        return []
    q_norm = _search_norm(raw)
    q_nospace = q_norm.replace(" ", "")
    if not q_norm:
        return []
    with SessionLocal() as db:
        rows = db.scalars(select(UserAccount).where(
            UserAccount.user_id.is_(None)).order_by(UserAccount.id)).all()
        out = []
        for a in rows:
            n = _search_norm(a.username)
            c = _search_norm(getattr(a, "comment", "") or "")
            if (n and (q_norm in n or (q_nospace and q_nospace in n.replace(" ", "")))) or \
               (c and (q_norm in c or (q_nospace and q_nospace in c.replace(" ", "")))):
                out.append(_account_dict(db, a))
        return out[:max(1, int(limit or 20))]


def search_accounts_for_claim(query: str, telegram_id: int, limit: int = 20) -> list[dict]:
    """جستجوی اکانت OpenVPN توسط کاربر تازه‌وارد (بخش «ثبت اکانت قبلی»).

    با بخشی از نام کاربری، همه اکانت‌ها جز اکانت‌های خودِ همین کاربر پیدا می‌شوند
    (بدون مالکِ ایمپورت‌شده یا متعلق به حساب تلگرام دیگر) تا کاربر اکانتش را انتخاب و
    ثبت کند؛ تحویل کانفیگ/رمز برای اکانت ثبت‌شده با جستجو تا ۲ تمدید قفل می‌ماند.
    فقط نام کاربری و نام سرور برگردانده می‌شود، نه مالک یا رمز.
    """
    raw = (query or "").strip()
    if not raw:
        return []
    q_norm = _search_norm(raw)
    q_nospace = q_norm.replace(" ", "")
    if not q_norm:
        return []
    with SessionLocal() as db:
        uid = db.scalar(select(User.id).where(User.telegram_id == int(telegram_id)))
        rows = db.scalars(select(UserAccount).order_by(UserAccount.id)).all()
        out = []
        for a in rows:
            if uid is not None and a.user_id == uid:
                continue
            n = _search_norm(a.username)
            if n and (q_norm in n or (q_nospace and q_nospace in n.replace(" ", ""))):
                srv = db.get(MikroTikServer, a.server_id)
                out.append({"account_id": a.id, "username": a.username,
                            "server_name": srv.name if srv else "—", "status": a.status})
        return out[:max(1, int(limit or 20))]


def _account_dict(db, a: UserAccount) -> dict:
    srv = db.get(MikroTikServer, a.server_id)
    d = {
        "id": a.id, "username": a.username, "status": a.status,
        "server_id": a.server_id, "server_name": srv.name if srv else "—",
        "product_id": a.product_id, "expires_at": _aware(a.expires_at),
        "concurrent_limit": a.concurrent_limit,
        "volume_used_bytes": int(a.volume_used_bytes or 0),
        "download_used_bytes": int(a.download_used_bytes or 0),
        "upload_used_bytes": int(a.upload_used_bytes or 0),
        "volume_limit_bytes": int(a.volume_limit_bytes or 0),
        "is_test": bool(a.is_test), "is_extra": bool(a.is_extra),
        "is_imported": bool(getattr(a, "is_imported", False)),
        "search_claimed": bool(getattr(a, "search_claimed", False)),
        "identity_verified": bool(getattr(a, "identity_verified", False)),
        "renewals_count": int(getattr(a, "renewals_count", 0) or 0),
        "has_password": bool(a.password_encrypted),
        "user_id": a.user_id, "created_at": _aware(a.created_at),
        "last_connected_at": _aware(a.last_connected_at),
        "reserve_product_id": a.reserve_product_id,
        "reserve_product_name": None,
        "reserve_duration_days": int(getattr(a, "reserve_duration_days", 0) or 0),
        "reserve_volume_bytes": int(getattr(a, "reserve_volume_bytes", 0) or 0),
        "volume_warned_90": bool(getattr(a, "volume_warned_90", False)),
        "comment": str(getattr(a, "comment", "") or ""),
    }
    if a.reserve_product_id:
        _rp = db.get(Product, a.reserve_product_id)
        d["reserve_product_name"] = _rp.name if _rp else None
    return d


def list_users(page: int = 1, per_page: int = 10,
               support_admin_id: Optional[int] = None,
               account_filter: str = "all") -> dict:
    """فهرست صفحه‌بندی‌شده کاربران برای انتخاب در پنل مدیریت (جدیدترین اول).

    با support_admin_id فقط کاربران همان مدیر برگردانده می‌شوند؛ مدیر اصلی
    با None همه کاربران را می‌بیند.

    account_filter (نسخه 1.3.112): all | active | blocked | has_active | no_active
    یعنی به‌ترتیب همه، فعال/مسدود در ربات، دارای اکانت VPN فعال، بدون اکانت فعال.
    دسته‌بندی نسخه 1.3.113: cat_active | cat_inactive | cat_blocked یعنی
    کاربران فعال (فعال در ربات و دارای اکانت VPN فعال)، کاربران غیرفعال
    (فعال در ربات ولی بدون اکانت فعال) و کاربران مسدود در ربات؛ این سه
    دسته روی هم همه کاربران محدوده را بدون هم‌پوشانی پوشش می‌دهند.
    دسته‌بندی انقضا نسخه 1.3.114: exp_valid | exp_expired | exp_noaccount
    یعنی غیرمنقضی (دست‌کم یک اکانت فعالِ تاریخ‌نگذشته دارد)، منقضی
    (اکانت دارد ولی هیچ اکانت فعالِ تاریخ‌نگذشته‌ای ندارد) و بدون اکانت؛
    این سه هم همه کاربران محدوده را بدون هم‌پوشانی پوشش می‌دهند.
    خروجی علاوه بر آیتم‌ها، شمار اکانت‌های هر کاربر (accounts_*) و خلاصه وضعیت
    کل محدوده (summary: فعال/مسدود در ربات، دارای/بدون اکانت فعال، اکانت بدون مالک)
    را هم دارد تا بخش «همه کاربران یکجا» وضعیت هر کاربر را نشان دهد.
    """
    page = max(1, int(page or 1))
    per_page = max(1, min(200, int(per_page or 10)))
    flt = str(account_filter or "all")
    if flt not in ("all", "active", "blocked", "has_active", "no_active",
                  "cat_active", "cat_inactive", "cat_blocked",
                  "exp_valid", "exp_expired", "exp_noaccount"):
        flt = "all"
    with SessionLocal() as db:
        # بهینه‌سازی 1.3.119: برای مدیر اصلی (بدون محدوده) نیازی به اسکن انتساب‌ها نیست؛
        # برای مدیر میانی تغییرها همان‌جا commit می‌شوند تا در هر بازشدن لیست تکرار نشوند.
        if support_admin_id is not None and _backfill_support_admins(db):
            db.commit()

        def _scoped_q(user_status: Optional[str] = None):
            _sq = select(User)
            if support_admin_id is not None:
                _sq = _sq.where(User.support_admin_id == support_admin_id)
            if user_status:
                _sq = _sq.where(User.status == user_status)
            return _sq

        def _count(q) -> int:
            return int(db.scalar(select(func.count()).select_from(q.subquery())) or 0)

        # شمار اکانت‌های هر کاربر به تفکیک وضعیت (برای وضعیت اکانت VPN هر کاربر)
        _acc_q = (select(UserAccount.user_id, UserAccount.status,
                         func.count(UserAccount.id))
                  .join(User, User.id == UserAccount.user_id)
                  .group_by(UserAccount.user_id, UserAccount.status))
        if support_admin_id is not None:
            _acc_q = _acc_q.where(User.support_admin_id == support_admin_id)
        acc_by_user: dict[int, dict[str, int]] = {}
        for _uid, _st, _c in db.execute(_acc_q).all():
            if _uid is not None:
                acc_by_user.setdefault(int(_uid), {})[str(_st)] = int(_c or 0)
        active_ids = {uid for uid, m in acc_by_user.items() if m.get("active")}
        _scope_status = {int(i): str(st) for i, st in db.execute(
            _scoped_q().with_only_columns(User.id, User.status)).all()}
        # بهینه‌سازی 1.3.119: شمار کل/فعال/مسدود از همین نقشه گرفته می‌شود (بدون کوئری شمارش جدا)
        total_all = len(_scope_status)
        _bot_active_n = sum(1 for _st in _scope_status.values() if _st == "active")
        _bot_blocked_n = sum(1 for _st in _scope_status.values() if _st == "blocked")
        _cat_active_ids = {uid for uid in active_ids
                           if _scope_status.get(uid) == "active"}
        _cat_inactive_ids = {uid for uid, st in _scope_status.items()
                             if st == "active" and uid not in active_ids}
        # دسته‌های انقضا (نسخه 1.3.114): اکانت فعالِ تاریخ‌نگذشته =
        # وضعیت active و (بدون تاریخ انقضا یا انقضا در آینده) — هم‌سو با جاب انقضا.
        _now_exp = _now()
        # فقط اکانت‌های active می‌توانند «معتبر» باشند؛ بقیه در کوئری گروهی بالا شمرده شده‌اند
        _exp_q = (select(UserAccount.user_id, UserAccount.expires_at)
                  .where(UserAccount.status == "active")
                  .join(User, User.id == UserAccount.user_id))
        if support_admin_id is not None:
            _exp_q = _exp_q.where(User.support_admin_id == support_admin_id)
        _valid_by_user: dict[int, int] = {}
        for _uid2, _exp2 in db.execute(_exp_q).all():
            if _uid2 is None:
                continue
            if _exp2 is None or _aware(_exp2) > _now_exp:
                _uid2 = int(_uid2)
                _valid_by_user[_uid2] = _valid_by_user.get(_uid2, 0) + 1
        _exp_valid_ids = set(_valid_by_user)
        _exp_expired_ids = {uid for uid in acc_by_user
                            if uid not in _exp_valid_ids}
        _exp_noacc_ids = {uid for uid in _scope_status
                          if uid not in acc_by_user}
        _q = _scoped_q()
        if flt == "active":
            _q = _q.where(User.status == "active")
        elif flt == "blocked":
            _q = _q.where(User.status == "blocked")
        elif flt == "cat_active":
            _q = _q.where(User.status == "active",
                          User.id.in_(sorted(_cat_active_ids) or [-1]))
        elif flt == "cat_inactive":
            _q = _q.where(User.status == "active",
                          User.id.in_(sorted(_cat_inactive_ids) or [-1]))
        elif flt == "cat_blocked":
            _q = _q.where(User.status == "blocked")
        elif flt == "exp_valid":
            _q = _q.where(User.id.in_(sorted(_exp_valid_ids) or [-1]))
        elif flt == "exp_expired":
            _q = _q.where(User.id.in_(sorted(_exp_expired_ids) or [-1]))
        elif flt == "exp_noaccount":
            _q = _q.where(User.id.in_(sorted(_exp_noacc_ids) or [-1]))
        elif flt == "has_active":
            _q = _q.where(User.id.in_(sorted(active_ids) or [-1]))
        elif flt == "no_active":
            _scope_ids = [int(i) for i in db.scalars(
                _scoped_q().with_only_columns(User.id)).all()]
            _no_ids = [i for i in _scope_ids if i not in active_ids]
            _q = _q.where(User.id.in_(_no_ids or [-1]))
        total = _count(_q)
        rows = db.scalars(
            _q.order_by(User.joined_at.desc(), User.id.desc())
            .offset((page - 1) * per_page).limit(per_page)).all()
        items = []
        for u in rows:
            _m = acc_by_user.get(u.id, {})
            items.append({
                "id": u.id, "first_name": u.first_name, "last_name": u.last_name,
                "username": u.username, "telegram_id": u.telegram_id,
                "status": u.status, "joined_at": u.joined_at,
                "support_admin_id": u.support_admin_id,
                "accounts_total": sum(_m.values()),
                "accounts_active": int(_m.get("active") or 0),
                "accounts_expired": int(_m.get("expired") or 0),
                "accounts_suspended": int(_m.get("suspended") or 0),
                "accounts_disabled": int(_m.get("disabled") or 0),
                "has_active_account": bool(_m.get("active")),
                "accounts_valid": int(_valid_by_user.get(u.id, 0)),
                "has_valid_account": bool(_valid_by_user.get(u.id)),
                "expiry_category": ("valid" if _valid_by_user.get(u.id)
                                    else ("expired" if _m else "none")),
            })
        summary = {
            "total": total_all,
            "bot_active": _bot_active_n,
            "bot_blocked": _bot_blocked_n,
            "cat_active": len(_cat_active_ids),
            "cat_inactive": len(_cat_inactive_ids),
            "cat_blocked": _bot_blocked_n,
            "exp_valid": len(_exp_valid_ids),
            "exp_expired": len(_exp_expired_ids),
            "exp_noaccount": len(_exp_noacc_ids),
            "with_active_account": len(active_ids),
            "without_active_account": max(total_all - len(active_ids), 0),
            "unclaimed_accounts": int(db.scalar(
                select(func.count(UserAccount.id)).where(
                    UserAccount.user_id.is_(None))) or 0),
        }
        return {"items": items, "total": total, "page": page,
                "pages": max(1, (total + per_page - 1) // per_page),
                "filter": flt, "summary": summary}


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


def get_user_card(user_id: int,
                  support_admin_id: Optional[int] = None) -> Optional[dict]:
    with SessionLocal() as db:
        u = db.get(User, user_id)
        if not u:
            return None
        if _resolve_support_admin_id(db, u) != support_admin_id and support_admin_id is not None:
            return None
        support_admin = _admin_contact(db, db.get(Admin, u.support_admin_id)) if u.support_admin_id else None
        _ref159 = db.get(User, u.referrer_id) if u.referrer_id else None
        accs = db.scalars(select(UserAccount).where(
            UserAccount.user_id == u.id).order_by(UserAccount.id)).all()
        return {
            "id": u.id, "telegram_id": u.telegram_id,
            "first_name": u.first_name, "last_name": u.last_name,
            "username": u.username, "status": u.status,
            "total_purchases": u.total_purchases,
            "balance": wallet_svc.compute_balance(db, u.id),
            "referrer_id": u.referrer_id, "auto_renew": bool(u.auto_renew),
            "referrer": ({"id": _ref159.id, "first_name": _ref159.first_name,
                         "username": _ref159.username,
                         "telegram_id": _ref159.telegram_id} if _ref159 else None),
            "support_admin_id": u.support_admin_id,
            "support_admin": support_admin,
            "joined_at": _aware(u.joined_at),
            "accounts": [_account_dict(db, a) for a in accs],
        }


def get_account_card(account_id: int,
                     support_admin_id: Optional[int] = None) -> Optional[dict]:
    with SessionLocal() as db:
        a = db.get(UserAccount, account_id)
        if not a:
            return None
        d = _account_dict(db, a)
        owner_tg = None
        support_admin = None
        if a.user_id:
            owner = db.get(User, a.user_id)
            owner_tg = owner.telegram_id if owner else None
            owner_support_id = _resolve_support_admin_id(db, owner) if owner else None
            if support_admin_id is not None and owner_support_id != support_admin_id:
                return None
            support_admin = (_admin_contact(db, db.get(Admin, owner_support_id))
                             if owner_support_id else None)
            d["support_admin_id"] = owner_support_id
        else:
            d["support_admin_id"] = None
        d["owner_telegram_id"] = owner_tg
        d["support_admin"] = support_admin
        d["claim_code"] = a.claim_code
        # رمز برای نمایش قابل‌کپی در صفحه اکانت پنل مدیریت؛ خرابی/نبود رمز ذخیره‌شده
        # فقط یعنی خالی، تا خواندن کارت هرگز ابزار خطا نشود.
        d["password"] = ""
        if a.password_encrypted:
            try:
                d["password"] = decrypt(a.password_encrypted)
            except Exception:  # noqa: BLE001
                d["password"] = ""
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


def dashboard_counts(support_admin_id: Optional[int] = None) -> dict:
    midnight = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    with SessionLocal() as db:
        _backfill_support_admins(db)
        users_q = select(func.count(User.id))
        accounts_q = select(func.count(UserAccount.id)).where(UserAccount.status == "active")
        orders_q = (select(func.count(Order.id)).select_from(Order)
                    .join(User, User.id == Order.user_id)
                    .where(Order.created_at >= midnight.replace(tzinfo=None)))
        receipts_q = (select(func.count(PaymentReceipt.id)).select_from(PaymentReceipt)
                      .join(User, User.id == PaymentReceipt.user_id)
                      .where(PaymentReceipt.status == "pending"))
        tickets_q = (select(func.count(SupportTicket.id)).select_from(SupportTicket)
                     .join(User, User.id == SupportTicket.user_id)
                     .where(SupportTicket.status == "open"))
        if support_admin_id is not None:
            users_q = users_q.where(User.support_admin_id == support_admin_id)
            accounts_q = (accounts_q.join(User, User.id == UserAccount.user_id)
                          .where(User.support_admin_id == support_admin_id))
            orders_q = orders_q.where(or_(
                User.support_admin_id == support_admin_id,
                Order.support_admin_id == support_admin_id))
            # مدیر عادی رسید کاربران خودش و کاربران بدون پشتیبان (فروش جدید) را می‌بیند.
            receipts_q = receipts_q.where(or_(
                User.support_admin_id.is_(None),
                User.support_admin_id == support_admin_id))
            tickets_q = tickets_q.where(
                SupportTicket.escalated_at.is_(None),
                or_(SupportTicket.assigned_admin_id == support_admin_id,
                    and_(SupportTicket.assigned_admin_id.is_(None),
                         User.support_admin_id == support_admin_id)))
        return {
            "users": db.scalar(users_q) or 0,
            "active_accounts": db.scalar(accounts_q) or 0,
            "orders_today": db.scalar(orders_q) or 0,
            "pending_receipts": db.scalar(receipts_q) or 0,
            "open_tickets": db.scalar(tickets_q) or 0,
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
        if existing and existing.status == "active":
            raise ValueError("این فروشنده قبلاً ثبت شده است")
        if existing:
            # نماینده قبلاً حذف/مسدود شده بود؛ با ثبت دوباره فعال می‌شود (نسخه 1.3.110)
            existing.status = "active"
            existing.full_name = str(data.get("full_name") or existing.full_name or "")
            existing.commission_rate = float(data.get("commission_rate") or 0.0)
            s = existing
        else:
            s = Seller(
                telegram_id=int(data["telegram_id"]),
                full_name=str(data.get("full_name") or ""),
                commission_rate=float(data.get("commission_rate") or 0.0),
                status="active")
            db.add(s)
            db.flush()
        # رکورد کاربر نماینده هم ساخته می‌شود تا لینک دعوت او (ref=telegram_id)
        # از همان ابتدا مشتریانش را درست به او منتسب کند (نسخه 1.3.104)
        if not db.scalar(select(User.id).where(
                User.telegram_id == s.telegram_id)):
            db.add(User(telegram_id=s.telegram_id,
                        first_name=s.full_name or None))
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


def delete_seller(seller_id: int) -> tuple[bool, str]:
    """حذف نماینده از پنل مدیریت (نسخه 1.3.110).

    اگر نماینده سابقه فروش (سفارش)، رسید تأییدشده یا موجودی/فروش ثبت‌شده داشته
    باشد، رکورد برای حفظ گزارش‌ها نگه داشته می‌شود و فقط مسدود می‌گردد؛ در غیر
    این صورت رکورد کاملاً حذف می‌شود.
    """
    with SessionLocal() as db:
        s = db.get(Seller, seller_id)
        if not s:
            return False, "نماینده یافت نشد."
        _has_hist = (db.scalar(select(Order.id).where(Order.seller_id == s.id))
                     or db.scalar(select(PaymentReceipt.id).where(
                         PaymentReceipt.reviewed_by_seller_id == s.id))
                     or (s.wallet_balance or 0) > 0 or (s.total_sales or 0) > 0)
        if _has_hist:
            s.status = "blocked"
            db.commit()
            return True, ("این نماینده سابقه فروش دارد؛ برای حفظ گزارش‌ها حذف کامل نشد "
                          "و فقط مسدود شد.")
        db.delete(s)
        db.commit()
        return True, "نماینده حذف شد."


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


def get_coupon(coupon_id: int) -> Optional[Coupon]:
    with SessionLocal() as db:
        c = db.get(Coupon, coupon_id)
        if c:
            db.expunge(c)
        return c


def delete_coupon(coupon_id: int) -> tuple[bool, str]:
    """حذف کامل کوپن (نسخه 1.3.110).

    کوپنی که مصرف شده یا در سفارشی ثبت شده حذف نمی‌شود تا سابقه مالی بماند؛
    برای توقف فروش آن، غیرفعال‌کردن (⏯) کافی است.
    """
    with SessionLocal() as db:
        c = db.get(Coupon, coupon_id)
        if not c:
            return False, "کوپن یافت نشد."
        if (c.used or 0) > 0 or db.scalar(
                select(Order.id).where(Order.coupon_id == c.id)):
            return False, ("این کوپن قبلاً مصرف شده و قابل حذف نیست؛ "
                           "برای توقف فروش آن را غیرفعال کنید.")
        db.delete(c)
        db.commit()
        return True, "کوپن حذف شد."


# ---------------------------------------------------------------------------
# سفارش‌ها / تیکت‌ها / آموزش‌ها / هزینه‌ها
# ---------------------------------------------------------------------------
def list_orders(status: Optional[str] = None, limit: int = 25,
                archived: bool = False,
                support_admin_id: Optional[int] = None) -> list[dict]:
    with SessionLocal() as db:
        _backfill_support_admins(db)
        q = select(Order).where(Order.archived.is_(archived))
        if support_admin_id is not None:
            q = (q.join(User, User.id == Order.user_id)
                 .where(or_(User.support_admin_id == support_admin_id,
                            Order.support_admin_id == support_admin_id)))
        q = q.order_by(Order.id.desc()).limit(limit)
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
                "user_id": o.user_id,
                "user_tg": u.telegram_id if u else None,
                "support_admin_id": o.support_admin_id,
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
        user = db.get(User, user_id)
        assigned_admin_id = _resolve_support_admin_id(db, user)
        t = SupportTicket(
            tracking_no=_gen_tracking(db), user_id=user_id,
            assigned_admin_id=assigned_admin_id,
            subject=(subject or "تیکت پشتیبانی")[:200], status="open")
        db.add(t)
        db.flush()
        db.add(TicketMessage(ticket_id=t.id, sender="user", text=text))
        _audit(db, "user", user_id, "ticket_created", "support_ticket", t.id,
               {"assigned_admin_id": assigned_admin_id})
        db.commit()
        return {"id": t.id, "tracking_no": t.tracking_no,
                "assigned_admin_id": assigned_admin_id,
                "escalated_at": None}


def list_user_tickets(user_id: int) -> list[dict]:
    with SessionLocal() as db:
        rows = db.scalars(select(SupportTicket).where(
            SupportTicket.user_id == user_id).order_by(SupportTicket.id.desc())).all()
        out = []
        for t in rows:
            assigned = (_admin_contact(db, db.get(Admin, t.assigned_admin_id))
                        if t.assigned_admin_id else None)
            out.append({
                "id": t.id, "tracking_no": t.tracking_no, "subject": t.subject,
                "status": t.status, "assigned_admin_id": t.assigned_admin_id,
                "assigned_admin": assigned,
                "escalated_at": _aware(t.escalated_at),
                "escalated": bool(t.escalated_at),
                "created_at": _aware(t.created_at),
            })
        return out


def list_open_tickets(limit: int = 25,
                      support_admin_id: Optional[int] = None) -> list[dict]:
    with SessionLocal() as db:
        _backfill_support_admins(db)
        q = (select(SupportTicket).where(SupportTicket.status != "closed")
             .order_by(SupportTicket.id.desc()).limit(limit))
        if support_admin_id is not None:
            q = (q.join(User, User.id == SupportTicket.user_id)
                 .where(SupportTicket.escalated_at.is_(None), or_(
                     SupportTicket.assigned_admin_id == support_admin_id,
                     and_(SupportTicket.assigned_admin_id.is_(None),
                          User.support_admin_id == support_admin_id))))
        rows = db.scalars(q).all()
        out = []
        for t in rows:
            u = db.get(User, t.user_id)
            assigned = (_admin_contact(db, db.get(Admin, t.assigned_admin_id))
                        if t.assigned_admin_id else None)
            out.append({"id": t.id, "tracking_no": t.tracking_no,
                        "subject": t.subject, "status": t.status,
                        "assigned_admin_id": t.assigned_admin_id,
                        "assigned_admin": assigned,
                        "escalated_at": _aware(t.escalated_at),
                        "escalated": bool(t.escalated_at),
                        "user_id": t.user_id,
                        "user_tg": u.telegram_id if u else None,
                        "created_at": _aware(t.created_at)})
        return out


def get_ticket(ticket_id: int,
               support_admin_id: Optional[int] = None) -> Optional[dict]:
    with SessionLocal() as db:
        t = db.get(SupportTicket, ticket_id)
        if not t:
            return None
        u = db.get(User, t.user_id)
        owner_support_id = _resolve_support_admin_id(db, u) if u else None
        if not t.assigned_admin_id and owner_support_id:
            t.assigned_admin_id = owner_support_id
            db.flush()
        if support_admin_id is not None:
            # مدیر عادی فقط تیکت خودش را می‌بیند؛ تیکت ارجاع‌شده به مدیر اصلی
            # از فهرست او خارج می‌شود (مدیر اصلی همه تیکت‌ها را می‌بیند).
            if t.escalated_at or t.assigned_admin_id != support_admin_id:
                return None
        assigned = (_admin_contact(db, db.get(Admin, t.assigned_admin_id))
                    if t.assigned_admin_id else None)
        msgs = db.scalars(select(TicketMessage).where(
            TicketMessage.ticket_id == t.id).order_by(TicketMessage.id)).all()
        return {
            "id": t.id, "tracking_no": t.tracking_no, "subject": t.subject,
            "status": t.status, "user_id": t.user_id,
            "assigned_admin_id": t.assigned_admin_id,
            "assigned_admin": assigned,
            "escalated_at": _aware(t.escalated_at),
            "escalated": bool(t.escalated_at),
            "user_tg": u.telegram_id if u else None,
            "user_support_admin_id": owner_support_id,
            "created_at": _aware(t.created_at),
            "messages": [{
                "sender": m.sender, "text": m.text or "",
                "sender_admin_id": m.sender_admin_id,
                "sender_admin": (_admin_contact(db, db.get(Admin, m.sender_admin_id))
                                 if m.sender_admin_id else None),
                "created_at": _aware(m.created_at),
            } for m in msgs],
        }


def add_ticket_message(ticket_id: int, sender: str, text: str,
                       actor_id: Optional[int] = None) -> None:
    with SessionLocal() as db:
        t = db.get(SupportTicket, ticket_id)
        if not t:
            raise ValueError("تیکت یافت نشد")
        sender_admin = None
        if sender == "admin" and actor_id:
            sender_admin = (_admin_by_tg(db, actor_id, active_only=True)
                            or db.get(Admin, actor_id))
            if sender_admin and not sender_admin.is_active:
                sender_admin = None
        if sender_admin and not t.assigned_admin_id:
            t.assigned_admin_id = sender_admin.id
        db.add(TicketMessage(
            ticket_id=ticket_id, sender=sender, text=text,
            sender_admin_id=sender_admin.id if sender_admin else None))
        t.status = "answered" if sender == "admin" else "open"
        _audit(db, "admin" if sender == "admin" else "user", actor_id,
               "ticket_reply", "support_ticket", ticket_id,
               {"sender": sender,
                "sender_admin_id": sender_admin.id if sender_admin else None})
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


def escalate_ticket(ticket_id: int, user_id: int) -> dict:
    """ارجاع تیکت کاربر به مدیر اصلی؛ وقتی پشتیبان فروش پاسخ نداده است."""
    with SessionLocal() as db:
        t = db.get(SupportTicket, ticket_id)
        if not t or t.user_id != user_id:
            raise ValueError("تیکت یافت نشد")
        if t.status == "closed":
            raise ValueError("این تیکت بسته شده است")
        if not t.escalated_at:
            t.escalated_at = _now()
            t.status = "open"
            _audit(db, "user", user_id, "ticket_escalated", "support_ticket",
                   ticket_id, {"assigned_admin_id": t.assigned_admin_id})
            db.commit()
    result = get_ticket(ticket_id)
    if not result:
        raise ValueError("تیکت یافت نشد")
    return result


def ticket_recipient_tg_ids(ticket_id: int) -> list[int]:
    """گیرندگان اعلان تیکت: پشتیبان فروش، یا مدیر اصلی پس از ارجاع/نبود پشتیبان."""
    with SessionLocal() as db:
        t = db.get(SupportTicket, ticket_id)
        if not t:
            return []
        if t.escalated_at:
            db.expunge(t)
            return owner_admin_tg_ids()
        assigned = db.get(Admin, t.assigned_admin_id) if t.assigned_admin_id else None
        if assigned and assigned.is_active:
            return [assigned.telegram_id]
        db.expunge(t)
        return owner_admin_tg_ids()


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


def delete_expense(expense_id: int) -> tuple[bool, str]:
    """حذف یک رکورد هزینه عملیاتی (نسخه 1.3.110)."""
    with SessionLocal() as db:
        e = db.get(Expense, expense_id)
        if not e:
            return False, "هزینه یافت نشد."
        db.delete(e)
        db.commit()
        return True, "هزینه حذف شد."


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


def audience_tg_ids(kind: str, param: Optional[int] = None,
                    support_admin_id: Optional[int] = None) -> list[int]:
    with SessionLocal() as db:
        _backfill_support_admins(db)

        def _own(q):
            return q.where(User.support_admin_id == support_admin_id) \
                if support_admin_id is not None else q

        if kind == "all":
            return list(db.scalars(_own(
                select(User.telegram_id).order_by(User.id))).all())
        if kind == "admins":
            return list(db.scalars(select(Admin.telegram_id).where(
                Admin.is_active.is_(True))).all())
        if kind == "sellers":
            return list(db.scalars(select(Seller.telegram_id).where(
                Seller.status == "active")).all())
        if kind == "active_users":
            return list(dict.fromkeys(db.scalars(_own(
                select(User.telegram_id).join(UserAccount, UserAccount.user_id == User.id)
                .where(UserAccount.status == "active"))).all()))
        if kind == "expired_users":
            rows = db.execute(_own(
                select(User.telegram_id, UserAccount.expires_at)
                .join(UserAccount, UserAccount.user_id == User.id)
                .where(UserAccount.expires_at.isnot(None)))).all()
            now = _now()
            return list(dict.fromkeys(tg for tg, exp in rows if _aware(exp) < now))
        if kind in ("server", "seller", "product") and param is not None:
            col = {"server": UserAccount.server_id, "seller": UserAccount.seller_id,
                   "product": UserAccount.product_id}[kind]
            return list(dict.fromkeys(db.scalars(_own(
                select(User.telegram_id).join(UserAccount, UserAccount.user_id == User.id)
                .where(col == int(param)))).all()))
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

        # فروش‌های تأییدشده توسط مدیران میانی/نمایندگان (نسخه 1.3.103): فقط
        # رسیدهای تأییدشده‌ای که تأییدکننده‌شان مدیر میانی (مدیر غیر اصلی) یا
        # نماینده بوده است، به تفکیک تأییدکننده و محصول + جمع مبالغ.
        _rep_rows = db.execute(
            select(PaymentReceipt.reviewed_by, PaymentReceipt.reviewed_by_seller_id,
                   Product.name, Order.amount)
            .join(Order, PaymentReceipt.order_id == Order.id)
            .join(Product, Order.product_id == Product.id)
            .where(PaymentReceipt.status == "approved",
                   Order.product_id.isnot(None),
                   Order.status == "paid")).all()
        _rep_map: dict = {}
        _rep_names: dict = {}
        for _adm_id, _sel_id, _pname, _amt in _rep_rows:
            if _sel_id:
                _key = ("seller", _sel_id)
                if _key not in _rep_names:
                    _srow = db.get(Seller, _sel_id)
                    _rep_names[_key] = ((_srow.full_name if _srow else "") or "نماینده", "نماینده")
            elif _adm_id:
                _key = ("admin", _adm_id)
                if _key not in _rep_names:
                    _arow = db.get(Admin, _adm_id)
                    if not _arow or _is_owner_tg_id(db, _arow.telegram_id):
                        continue  # تأیید مدیر اصلی در این بخش نمی‌آید
                    _rep_names[_key] = (
                        (_arow.full_name or "").strip() or f"مدیر {_arow.telegram_id}",
                        "مدیر میانی")
            else:
                continue
            _entry = _rep_map.setdefault(_key, {
                "name": _rep_names[_key][0], "kind": _rep_names[_key][1],
                "count": 0, "total": 0, "products": {}})
            _entry["count"] += 1
            _entry["total"] += int(_amt or 0)
            _pe = _entry["products"].setdefault(_pname or "—", [0, 0])
            _pe[0] += 1
            _pe[1] += int(_amt or 0)
        rep_approved = []
        for _e in _rep_map.values():
            _e["products"] = [(pn, pc, ps) for pn, (pc, ps)
                              in sorted(_e["products"].items(), key=lambda kv: -kv[1][1])]
            rep_approved.append(_e)
        rep_approved.sort(key=lambda x: -x["total"])
        rep_approved = rep_approved[:20]
        rep_approved_total = sum(e["total"] for e in rep_approved)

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
            "rep_approved": rep_approved,
            "rep_approved_total": rep_approved_total,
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
