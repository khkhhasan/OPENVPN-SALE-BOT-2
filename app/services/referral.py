"""سیستم معرف سراسری (از نسخه 1.2).

- درصد پورسانت معرف و درصد تخفیف خریدار از تنظیمات سراسری ربات خوانده می‌شود
  (کلیدهای referral_reward_percent / referral_discount_percent در SystemSetting)
  و روی محصول دیگر پرسیده نمی‌شود.
- کاربر هنگام اولین ورود با دکمه «معرف داری؟» پرسیده می‌شود؛ معرف با نام کاربری
  تلگرام (با یا بدون @) یا شماره موبایل پیدا می‌شود.
"""
from __future__ import annotations
from typing import Optional

from sqlalchemy import String, func, or_, select

from app.database import SessionLocal
from app.models import AuditLog, SystemSetting, User, UserAccount

REWARD_KEY = "referral_reward_percent"
DISCOUNT_KEY = "referral_discount_percent"
ENABLED_KEY = "referral_enabled"
RENEWAL_GIFT_EVERY_KEY = "referral_renewal_gift_every"
# هدیه دعوت (نسخه 1.3.157): به‌ازای هر ۵ دعوت‌شدهٔ خریدکننده و هر
# RENEWAL_GIFT_EVERY_KEY تمدید مجموع دعوت‌شده‌ها، یک ماه پلن ۳۰ گیگ رایگان
# در رزرو معرف فعال می‌شود.


def _setting(key: str, default: str) -> str:
    # از کش تنظیمات admin_service خوانده می‌شود (نسخه 1.3.107)
    from app.services.admin_service import get_setting
    v = get_setting(key, None)
    return default if v is None else v


def referral_enabled() -> bool:
    return _setting(ENABLED_KEY, "true") != "false"


def channel_url() -> str:
    """لینک کانال اطلاع‌رسانی (از تنظیمات پنل مدیریت؛ خالی = نمایش ندادن دکمه)."""
    return (_setting("channel_url", "") or "").strip()


def reward_percent() -> float:
    """درصد پاداش معرف از مبلغ پرداختی خریدار (سراسری)."""
    if not referral_enabled():
        return 0.0
    try:
        return max(0.0, min(100.0, float(_setting(REWARD_KEY, "5"))))
    except (TypeError, ValueError):
        return 5.0


def discount_percent() -> float:
    """درصد تخفیف خریدارِ دارای معرف (سراسری)."""
    if not referral_enabled():
        return 0.0
    try:
        return max(0.0, min(100.0, float(_setting(DISCOUNT_KEY, "0"))))
    except (TypeError, ValueError):
        return 0.0


def renewal_gift_every() -> int:
    """آستانهٔ مجموع تمدید دعوت‌شده‌ها برای هدیهٔ دوباره به معرف (نسخه 1.3.157).

    عدد از تنظیمات پنل مدیریت خوانده می‌شود؛ نامعتبر/خالی یعنی پیش‌فرض ۱۵.
    """
    try:
        v = int(float(_setting(RENEWAL_GIFT_EVERY_KEY, "15")))
    except (TypeError, ValueError):
        return 15
    return v if v > 0 else 15


def set_referrer_by_telegram_id(user_id: int, ref_tg_id: int) -> bool:
    """ثبت معرف از لینک دعوت تلگرام (payload لینک)؛ فقط اگر معرف قبلاً ثبت نشده باشد."""
    try:
        _ref_tg = int(ref_tg_id)
    except (TypeError, ValueError):
        return False
    with SessionLocal() as db:
        user = db.get(User, int(user_id))
        if not user or user.referrer_id or user.telegram_id == _ref_tg:
            return False
        ref = db.scalar(select(User).where(User.telegram_id == _ref_tg))
        if not ref or ref.id == user.id:
            return False
        user.referrer_id = ref.id
        user.referral_prompted = True
        db.commit()
        return True


def find_user_for_admin_ref(identifier, exclude_user_id: Optional[int] = None) -> Optional[User]:
    """یافتن کاربر برای تعیین معرف از پنل مدیریت (نسخه 1.3.159).

    ورودی می‌تواند آیدی عددی تلگرام، @نام‌کاربری یا شماره موبایل باشد
    (ارقام فارسی/عربی هم پذیرفته می‌شود).
    """
    s = str(identifier or "").strip().translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if s.isdigit():
        with SessionLocal() as db:
            u = db.scalar(select(User).where(User.telegram_id == int(s)))
            if u and u.id != exclude_user_id:
                db.expunge(u)
                return u
    # نام کاربری MikroTik (نام اکانت) → صاحب اکانت در ربات (نسخه 1.3.163)
    with SessionLocal() as db:
        _acc = (db.query(UserAccount)
                .filter(UserAccount.user_id.is_not(None),
                        func.lower(UserAccount.username) == s.lower())
                .order_by(UserAccount.id)
                .first())
        if _acc:
            u = db.get(User, _acc.user_id)
            if u and u.id != exclude_user_id:
                db.expunge(u)
                return u
    return find_referrer(s, exclude_user_id=exclude_user_id)


def search_users_for_ref(query, exclude_user_id: Optional[int] = None,
                         limit: int = 10) -> list[dict]:
    """جستجوی کاربران برای انتخاب معرف از پنل مدیریت (نسخه 1.3.160).

    روی بخشی از نام، نام کاربری، آیدی تلگرام یا شماره موبایل جستجو می‌کند؛
    ارقام فارسی/عربی هم انگلیسی می‌شوند. کاربر هدف از نتایج حذف می‌شود.
    """
    s = str(query or "").strip().translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if not s:
        return []
    _like = f"%{s.lower()}%"
    _digits = "".join(ch for ch in s if ch.isdigit())
    _conds = [func.lower(User.username).like(_like),
              func.lower(User.first_name).like(_like),
              func.lower(User.last_name).like(_like),
              # کاربران میکروتیک: تطابق با نام اکانت (ایمپورت‌شده/claimed) → صاحب اکانت (نسخه 1.3.163)
              User.id.in_(select(UserAccount.user_id).where(
                  UserAccount.user_id.is_not(None),
                  func.lower(UserAccount.username).like(_like)))]
    if s.isdigit():
        _conds.append(func.cast(User.telegram_id, String).like(f"%{s}%"))
    if len(_digits) >= 3:
        _conds.append(User.phone_number.like(f"%{_digits}%"))
    with SessionLocal() as db:
        rows = db.scalars(select(User).where(or_(*_conds))
                          .order_by(User.id.desc()).limit(int(limit))).all()
        out = []
        for u in rows:
            if exclude_user_id is not None and u.id == int(exclude_user_id):
                continue
            out.append({"id": u.id, "first_name": u.first_name or "",
                        "last_name": u.last_name or "", "username": u.username or "",
                        "telegram_id": u.telegram_id})
        return out


def admin_set_referrer(user_id: int, ref_user_id, actor_tg=None) -> tuple[bool, str]:
    """تعیین/تغییر/پاک‌کردن معرف کاربر از پنل مدیریت (نسخه 1.3.159).

    ref_user_id=None یعنی پاک‌کردن معرف. خودارجاعی و چرخهٔ معرف رد می‌شود.
    """
    with SessionLocal() as db:
        user = db.get(User, int(user_id))
        if not user:
            return False, "کاربر یافت نشد"
        _old159 = user.referrer_id
        if ref_user_id is None:
            user.referrer_id = None
            user.referral_prompted = True
            db.add(AuditLog(
                actor_type="admin", actor_id=actor_tg, action="referrer_cleared",
                entity="user", entity_id=user.id,
                detail={"previous_referrer_id": _old159}))
            db.commit()
            return True, "معرف کاربر پاک شد"
        ref = db.get(User, int(ref_user_id))
        if not ref:
            return False, "کاربر معرف یافت نشد"
        if ref.id == user.id:
            return False, "کاربر نمی‌تواند معرف خودش باشد"
        _cur159, _seen159 = ref, set()
        while _cur159 is not None and _cur159.id not in _seen159:
            _seen159.add(_cur159.id)
            if _cur159.id == user.id:
                return False, "این انتخاب چرخهٔ معرف ایجاد می‌کند و ممکن نیست"
            _cur159 = db.get(User, _cur159.referrer_id) if _cur159.referrer_id else None
        user.referrer_id = ref.id
        user.referral_prompted = True
        db.add(AuditLog(
            actor_type="admin", actor_id=actor_tg, action="referrer_set_by_admin",
            entity="user", entity_id=user.id,
            detail={"previous_referrer_id": _old159, "new_referrer_id": ref.id}))
        db.commit()
        return True, f"معرف کاربر تعیین شد: {ref.first_name or ref.username or ref.telegram_id}"


_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_phone(raw) -> str:
    """نرمال‌سازی شماره موبایل ایران به ۱۰ رقم پایانی (بدون صفر ابتدایی)."""
    s = str(raw or "").translate(_FA_DIGITS)
    digits = "".join(ch for ch in s if ch.isdigit())
    if digits.startswith("98") and len(digits) > 10:
        digits = digits[2:]
    if digits.startswith("0"):
        digits = digits[1:]
    return digits[-10:] if len(digits) >= 10 else digits


def canonical_phone(raw) -> Optional[str]:
    """فرمت ذخیره‌سازی: 0XXXXXXXXXX — اگر ورودی معتبر نباشد None."""
    core = normalize_phone(raw)
    return f"0{core}" if len(core) == 10 else None


def find_referrer(identifier, exclude_user_id: Optional[int] = None) -> Optional[User]:
    """یافتن کاربر معرف با نام کاربری تلگرام یا شماره موبایل."""
    ident = str(identifier or "").strip()
    if not ident:
        return None
    with SessionLocal() as db:
        # ۱) نام کاربری تلگرام (با یا بدون @، بی‌حساس به بزرگی/کوچکی)
        uname = ident.lstrip("@").lower()
        if uname:
            u = db.scalar(select(User).where(
                func.lower(User.username) == uname))
            if u and u.id != exclude_user_id:
                db.expunge(u)
                return u
        # ۲) شماره موبایل
        core = normalize_phone(ident)
        if len(core) == 10:
            for u in db.scalars(select(User).where(User.phone_number.is_not(None))).all():
                if u.id == exclude_user_id:
                    continue
                if normalize_phone(u.phone_number) == core:
                    db.expunge(u)
                    return u
    return None


def user_by_tg(tg_id: int) -> Optional[User]:
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.telegram_id == tg_id))
        if u:
            db.expunge(u)
        return u


def set_referrer_by_identifier(user_id: int, identifier) -> tuple[bool, str]:
    """ثبت معرف کاربر با نام کاربری/شماره موبایل. خروجی: (موفق، پیام)."""
    with SessionLocal() as db:
        user = db.get(User, user_id)
        if not user:
            return False, "کاربر یافت نشد"
        if user.referrer_id:
            return False, "معرف شما قبلاً ثبت شده است"
        ref = find_referrer(identifier, exclude_user_id=user_id)
        if not ref:
            return False, ("کاربری با این نام کاربری/شماره موبایل یافت نشد. "
                           "دقت کنید معرف قبلاً شماره موبایلش را در ربات ثبت کرده باشد.")
        user.referrer_id = ref.id
        user.referral_prompted = True
        db.commit()
        name = ref.first_name or ref.username or str(ref.telegram_id)
        return True, f"معرف شما ثبت شد: {name}"


def mark_prompted(user_id: int) -> None:
    with SessionLocal() as db:
        user = db.get(User, user_id)
        if user:
            user.referral_prompted = True
            db.commit()


def set_own_phone(user_id: int, raw_phone) -> tuple[bool, str]:
    canon = canonical_phone(raw_phone)
    if not canon:
        return False, "شماره موبایل معتبر نیست (مثلاً 09123456789)"
    with SessionLocal() as db:
        user = db.get(User, user_id)
        if not user:
            return False, "کاربر یافت نشد"
        user.phone_number = canon
        db.commit()
        return True, f"شماره موبایل شما ذخیره شد: {canon}"
