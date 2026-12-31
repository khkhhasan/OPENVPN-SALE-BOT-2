"""سیستم معرف سراسری (از نسخه 1.2).

- درصد پورسانت معرف و درصد بازگشت به کیف پول خریدار از تنظیمات سراسری ربات
  خوانده می‌شود (کلیدهای referral_reward_percent / referral_discount_percent
  در SystemSetting) و روی محصول دیگر پرسیده نمی‌شود. توجه (نسخه 1.3.165):
  بازگشت خریدار «تخفیف مستقیم» نیست — از مبلغ خرید کم نمی‌شود؛ پس از پرداخت
  موفق، معادل آن به کیف پول خریدار واریز می‌گردد تا در خرید بعدی فقط با
  تأیید خودش از مبلغ کسر شود.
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
    """درصد بازگشت به کیف پول خریدارِ دارای معرف/پشتیبان (سراسری؛ نسخه 1.3.165).

    این درصد «تخفیف مستقیم» نیست و از مبلغ خرید کسر نمی‌شود؛ هنگام تسویه
    پس از پرداخت موفق، به کیف پول خریدار واریز می‌گردد (ref_type=
    referral_discount) تا در خرید بعدی — فقط اگر خودش تأیید کند — از مبلغ
    سفارش کسر شود.
    """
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
    نام کامل («علی رضایی») و آیدی با @ هم پذیرفته می‌شود (نسخه 1.3.169).
    """
    s = str(query or "").strip().lstrip("@").translate(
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
                  func.lower(UserAccount.username).like(_like))),
              # جستجو با بخشی از کامنت اکانت → صاحب اکانت (نسخه 1.3.168)
              User.id.in_(select(UserAccount.user_id).where(
                  UserAccount.user_id.is_not(None),
                  func.lower(UserAccount.comment).like(_like)))]
    # نام کامل با فاصله: هر بخش جداگانه روی نام/نام خانوادگی تطابق می‌گیرد (نسخه 1.3.169)
    _words169 = [w for w in s.split() if w]
    if len(_words169) > 1:
        for _w169 in _words169:
            _conds.append(func.lower(User.first_name).like(f"%{_w169.lower()}%"))
            _conds.append(func.lower(User.last_name).like(f"%{_w169.lower()}%"))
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


def resolve_mikrotik_referrer_user(server_id: int, username: str) -> Optional[int]:
    """کاربر رباتِ نمایندهٔ کاربر میکروتیک (نسخه 1.3.164).

    اگر اکانت MikroTik مالک ربات داشته باشد همان؛ وگرنه رکورد کاربر ربات برای
    او ساخته می‌شود (telegram_id منفی یکتا، نام = نام کاربری میکروتیک) و اکانت
    ایمپورت‌شده‌اش به همان رکورد وصل می‌گردد — یعنی کاربر میکروتیک جزو کاربران
    ربات می‌آید و قابل انتخاب به‌عنوان معرف می‌شود.
    """
    _uname = str(username or "").strip()
    if not _uname:
        return None
    with SessionLocal() as db:
        acc = (db.query(UserAccount)
               .filter(UserAccount.server_id == int(server_id),
                       func.lower(UserAccount.username) == _uname.lower())
               .order_by(UserAccount.id)
               .first())
        if acc and acc.user_id:
            return int(acc.user_id)
        ph = db.scalar(select(User).where(
            User.telegram_id < 0,
            func.lower(User.first_name) == _uname.lower()))
        if ph:
            if acc and not acc.user_id:
                acc.user_id = ph.id
                db.commit()
            return int(ph.id)
        _neg = db.scalar(select(func.count(User.id)).where(User.telegram_id < 0)) or 0
        user = User(telegram_id=-(1_000_000_000 + int(_neg) + 1),
                    first_name=_uname, username=None, status="active")
        db.add(user)
        db.flush()
        if acc:
            acc.user_id = user.id
        db.add(AuditLog(
            actor_type="system", action="mikrotik_user_created_as_bot_user",
            entity="user", entity_id=user.id,
            detail={"server_id": int(server_id), "username": _uname,
                    "account_id": acc.id if acc else None}))
        db.commit()
        return int(user.id)


def admin_set_referrer_to_mikrotik_user(target_user_id: int, server_id: int,
                                        username: str, actor_tg=None) -> tuple[bool, str]:
    """تعیین معرف = کاربر میکروتیک (روی سرور) از پنل مدیریت (نسخه 1.3.164)."""
    _uid = resolve_mikrotik_referrer_user(server_id, username)
    if _uid is None:
        return False, "کاربر میکروتیک یافت نشد"
    return admin_set_referrer(target_user_id, _uid, actor_tg)


def user_set_referrer_to_mikrotik_user(user_id: int, server_id: int,
                                       username: str) -> tuple[bool, str]:
    """ثبت معرف میکروتیکی توسط خود کاربر؛ فقط وقتی هنوز معرف ندارد (نسخه 1.3.164)."""
    with SessionLocal() as db:
        _me = db.get(User, int(user_id))
        if not _me:
            return False, "کاربر یافت نشد"
        if _me.referrer_id:
            return False, "معرف شما قبلاً ثبت شده است"
    _uid = resolve_mikrotik_referrer_user(server_id, username)
    if _uid is None:
        return False, "کاربر میکروتیک یافت نشد"
    if _uid == int(user_id):
        return False, "نمی‌توانید معرف خودتان باشید"
    with SessionLocal() as db:
        _me = db.get(User, int(user_id))
        _old164 = _me.referrer_id
        _me.referrer_id = _uid
        _me.referral_prompted = True
        db.add(AuditLog(
            actor_type="user", actor_id=int(user_id), action="referrer_set_by_user_pick",
            entity="user", entity_id=int(user_id),
            detail={"previous_referrer_id": _old164, "new_referrer_id": _uid,
                    "mikrotik_username": str(username)}))
        db.commit()
    return True, "معرف شما ثبت شد"


def search_all_users_for_ref(query, exclude_user_id: Optional[int] = None,
                             limit: int = 10) -> dict:
    """جستجو در همه کاربران یکجا (نسخه 1.3.164): ربات + کاربران زنده MikroTik همه سرورها.

    برمی‌گرداند: {"bot_users": [...], "mikrotik_users": [{username, server_id,
    server_name, account_id, comment}], "live_errors": [...]}. کاربر میکروتیکی که
    صاحب ربات دارد در bot_users می‌آید؛ خطای هر سرور در live_errors ثبت می‌شود
    تا در صورت خالی بودن نتایج، علت (مثلاً قطع بودن سرور) قابل تشخیص باشد
    (نسخه 1.3.171).
    """
    _bot = search_users_for_ref(query, exclude_user_id=exclude_user_id, limit=limit)
    _bot_ids = {int(c["id"]) for c in _bot}
    _mt: list[dict] = []
    _live_errors: list[str] = []
    try:
        from app.services.admin_service import _search_norm as _norm_live164
    except Exception:  # noqa: BLE001
        def _norm_live164(v):  # noqa: ANN001 — fallback سادهٔ بدون وابستگی
            return str(v or "").strip().lower()
    _q_norm164 = _norm_live164(query)
    _q_ns164 = _q_norm164.replace(" ", "")
    if _q_norm164:
        try:
            from app.services.admin_service import list_servers
            from app.mikrotik import user_manager as _um164
            _servers = list_servers() or []
        except Exception:  # noqa: BLE001
            _servers = []
        for _srv in _servers:
            if len(_mt) >= limit:
                break
            _sid64 = _srv.get("id") if isinstance(_srv, dict) else getattr(_srv, "id", None)
            if _sid64 is None:
                continue
            _srv_name = (str(_srv.get("name") or "") if isinstance(_srv, dict)
                         else (getattr(_srv, "name", "") or ""))
            try:
                _raw_users, _ferrs = _um164.fetch_existing_users(int(_sid64))
            except Exception as _e170:  # noqa: BLE001
                _live_errors.append(f"{_srv_name or _sid64}: {_e170}")
                continue
            if _ferrs:
                _live_errors.append(
                    f"{_srv_name or _sid64}: {'؛'.join(str(x) for x in _ferrs)[:160]}")
            for _it in _raw_users or []:
                _uname = str(_it.get("username") or "")
                _cmt170 = str(_it.get("comment") or "")
                # تطابق نرمال‌شده با بخشی از نام کاربری یا کامنت زنده میکروتیک:
                # فاصله/نیم‌فاصله و حروف فارسی/عربی مثل جستجوی دیتابیس (نسخه 1.3.172)
                _un_n164 = _norm_live164(_uname)
                _cm_n164 = _norm_live164(_cmt170)
                if not ((_q_norm164 in _un_n164 or _q_norm164 in _cm_n164)
                        or (_q_ns164 and (_q_ns164 in _un_n164.replace(" ", "")
                                          or _q_ns164 in _cm_n164.replace(" ", "")))):
                    continue
                # اکانت ربات متناظر (اگر ایمپورت شده) و مالکش:
                _acc_id, _owner_id = None, None
                with SessionLocal() as _db64:
                    _a64 = (_db64.query(UserAccount)
                            .filter(UserAccount.server_id == int(_sid64),
                                    func.lower(UserAccount.username) == _uname.lower())
                            .order_by(UserAccount.id).first())
                    if _a64:
                        _acc_id = int(_a64.id)
                        _owner_id = int(_a64.user_id) if _a64.user_id else None
                if _owner_id:
                    if _owner_id not in _bot_ids and _owner_id != exclude_user_id:
                        with SessionLocal() as _db64:
                            _ou = _db64.get(User, _owner_id)
                            if _ou:
                                _bot.append({"id": _ou.id,
                                             "first_name": _ou.first_name or "",
                                             "last_name": _ou.last_name or "",
                                             "username": _ou.username or "",
                                             "telegram_id": _ou.telegram_id})
                                _bot_ids.add(_owner_id)
                    continue
                _mt.append({"username": _uname, "server_id": int(_sid64),
                            "server_name": _srv_name, "account_id": _acc_id,
                            "comment": _cmt170})
                if len(_mt) >= limit:
                    break
    return {"bot_users": _bot, "mikrotik_users": _mt, "live_errors": _live_errors}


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
