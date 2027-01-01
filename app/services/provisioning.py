"""پروویژنینگ اکانت روی MikroTik: ایجاد کاربر جدید یا تمدید کاربر موجود.

هر دو عملیات Idempotent هستند:
- اگر برای سفارش قبلاً اکانت ساخته شده باشد، همان اکانت برگردانده می‌شود (فروش مضاعف ممنوع).
- تمدید روی همان نام کاربری انجام می‌شود و مالکیت حفظ می‌گردد.
"""
from __future__ import annotations
import math
import random
import re
import secrets
import string
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import delete, func, select, update

from app.database import SessionLocal
from app.config import settings
from app.models import (Admin, IdentityVerificationRequest, MikroTikServer,
                        Order, Product, Seller, User, UserAccount, AuditLog)
from app.mikrotik import user_manager as um
from app.mikrotik.client import MikroTikClientError
from app.security.crypto import encrypt, decrypt


def _gen_username() -> str:
    # محدودیت نام کاربری OpenVPN در میکروتیک: حداکثر ۲۷ کاراکتر
    return "vpn" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))


def _account_username_base(user, max_len: int = 17) -> str:
    """پایه یوزرنیم کانفیگ از یوزرنیم تلگرام کاربر (نسخه 1.3.98؛ برش با max_len از 1.3.108).

    یوزرنیم تلگرام یکتاست؛ همان به‌عنوان پایه استفاده می‌شود. اگر کاربر
    یوزرنیم تلگرام نداشته باشد، کلمه «id» به‌همراه آیدی تلگرام او پایه قرار
    می‌گیرد (مثلاً id98103). طول پایه به max_len بریده می‌شود تا جا برای
    بخش _admin و پسوند تصادفی در سقف ۲۷ کاراکتر بماند.
    """
    raw = ((getattr(user, "username", None) or "") if user else "").strip().lstrip("@")
    base = re.sub(r"[^a-zA-Z0-9_]", "", raw).lower()
    if not base:
        tg = getattr(user, "telegram_id", None)
        base = f"id{tg}" if tg else "vpnuser"
    if len(base) > max_len:
        base = base[:max_len].rstrip("_") or base[:max_len]
    return base

def _responsible_admin_num(db, user, seller_id=None):
    """شماره مسئول فروش در ربات (id رکورد نماینده/مدیر) برای بخش admin یوزرنیم (نسخه 1.3.109).

    اولویت: نماینده فروش سفارش ← نماینده فروشِ معرف کاربر ← مدیر میانیِ معرف
    کاربر ← مدیر میانی پشتیبان فروش کاربر ← مدیر اصلی. خروجی، شماره رکورد در
    دیتابیس است (مثلاً admin2 یعنی نماینده شماره ۲ سیستم) نه آیدی تلگرام.
    """
    if seller_id:
        _s = db.get(Seller, seller_id)
        if _s:
            return int(_s.id)
    if user is not None:
        if getattr(user, "referrer_id", None):
            _ref = db.get(User, user.referrer_id)
            if _ref and _ref.telegram_id:
                _srow = db.scalar(select(Seller).where(
                    Seller.telegram_id == _ref.telegram_id))
                if _srow:
                    return int(_srow.id)
                _arow = db.scalar(select(Admin).where(
                    Admin.telegram_id == _ref.telegram_id))
                if _arow:
                    return int(_arow.id)
        if getattr(user, "support_admin_id", None):
            _a = db.get(Admin, user.support_admin_id)
            if _a:
                return int(_a.id)
    _supers = db.scalars(select(Admin).where(
        Admin.is_super.is_(True)).order_by(Admin.id)).all()
    if _supers:
        _super_tgs = {int(x) for x in (settings.super_admin_ids or [])}
        for _a in _supers:
            if _a.telegram_id in _super_tgs:
                return int(_a.id)
        return int(_supers[0].id)
    return None

def _random_username_suffix() -> str:
    """شش کاراکتر تصادفی حرف+عدد (همیشه حداقل یک حرف و یک عدد)."""
    _alphabet = string.ascii_lowercase + string.digits
    while True:
        _suf = "".join(secrets.choice(_alphabet) for _ in range(6))
        if any(c.isalpha() for c in _suf) and any(c.isdigit() for c in _suf):
            return _suf


def gen_account_username(db, user, server_id: int, seller_id=None) -> str:
    """یوزرنیم کانفیگ: پایه + _admin{شماره مسئول فروش در ربات} + _ + شش حرف و عدد (نسخه 1.3.109).

    مثال: khkhhasan_admin2_a3f9k2 — پایه یوزرنیم تلگرام کاربر است و اگر نباشد
    «id» + آیدی عددی تلگرام او (مثلاً id98103_admin1_a3f9k2). بخش admin شماره
    رکورد مسئول فروش در بات است (نماینده شماره ۲، مدیر میانی شماره X، مدیر اصلی
    شماره ۱...) تا از روی نام، فروشنده/مدیر هر اکانت مشخص باشد. سقف طول ۲۷
    کاراکتر نگه داشته می‌شود و پایه به‌اندازه جا برای بخش admin و پسوند تصادفی
    کوتاه می‌گردد. هم برای خرید و اکانت اضافی و هم اکانت تست رایگان استفاده
    می‌شود؛ تمدید همان یوزرنیم قبلی را حفظ می‌کند (روی اکانت موجود نام جدید
    ساخته نمی‌شود).
    """
    _resp_num = _responsible_admin_num(db, user, seller_id)
    _admin_part = f"_admin{_resp_num}" if _resp_num else "_admin"
    _base = _account_username_base(user, max_len=max(1, 27 - len(_admin_part) - 7))
    _candidate = f"{_base}{_admin_part}_{_random_username_suffix()}"
    for _ in range(100):
        if not db.scalar(select(UserAccount.id).where(
                UserAccount.server_id == server_id,
                UserAccount.username == _candidate)):
            return _candidate
        _candidate = f"{_base}{_admin_part}_{_random_username_suffix()}"
    return _candidate

def _gen_password() -> str:
    return "".join(random.choices(string.ascii_letters + string.digits, k=16))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """SQLite دیتایم را naive برمی‌گرداند؛ برای مقایسه با now باید aware شود.**
    مقادیر ذخیره‌شده همیشه UTC هستند."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _concurrent_or_default(value) -> int:
    """تعداد اتصال همزمان معتبر (۱ تا ۲۰)؛ مقدار نامعتبر/خالی پیش‌فرض ۳ می‌شود."""
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        n = 0
    return n if 1 <= n <= 20 else 3


# قانون shared-users: هر کاربری که ربات می‌سازد (خرید/اکانت اضافی/تمدید به هر پلن)
# روی MikroTik سه‌کاربره می‌شود؛ اکانت تست از این قانون مستثناست و همیشه ۱ می‌ماند.
_BOT_CREATED_SHARED_USERS = 3
_TEST_SHARED_USERS = 1


def _bound_profile(product: Product) -> Optional[str]:
    """نام پروفایل UM متصل به محصول (اگر مدیر وصل کرده باشد)."""
    name = (getattr(product, "um_profile_name", None) or "").strip()
    return name or None


def _ensure_bound_profile(server_id: int, product: Product) -> str:
    """اطمینان از وجود پروفایل متصل محصول روی سرور؛ در صورت نبودن خودکار ساخته می‌شود (نسخه 1.3.143).

    پروفایل + لیمیتیشن هم‌نام (با حجم محصول) + لینک پروفایل‌لیمیت روی همان
    سرور ساخته می‌شوند تا ساخت/تمدید اکانت به‌خاطر نبودن پروفایل گیر نکند.
    اگر پروفایل موجود باشد دست نمی‌خورد (نسخه 1.3.179): اصلاح سرعت/حجم
    پروفایل‌های محصول در سینک روزانه ساعت ۲۴ انجام می‌شود تا مسیر فروش و
    تأیید رسید با چاپ‌های اضافه روی MikroTik معطل نشود.
    نام پروفایل (دقیقاً نام متصل محصول) برمی‌گردد.
    """
    bound = _bound_profile(product)
    profiles = um.list_um_profiles(server_id)
    if profiles and bound in profiles:
        # مسیر پروویژنینگ (خرید/تأیید رسید/تمدید) عمداً سبک است (نسخه 1.3.179):
        # اصلاح سرعت/حجم پروفایل‌های محصول در سینک روزانه ساعت ۲۴ انجام می‌شود،
        # نه در هر فروش؛ تا فعال‌سازی سرویس با چند چاپ اضافه از MikroTik معطل نشود.
        return bound
    return um.ensure_profile_exact(
        server_id, bound, int(product.volume_bytes or 0),
        f"{int(product.duration_days or 30)}d")


def _result(acc: UserAccount, server: MikroTikServer, password: str,
            usage_zeroed: bool = False) -> dict:
    return {
        "usage_zeroed": bool(usage_zeroed),
        "account_id": acc.id,
        "username": acc.username,
        "password": password,
        "server_id": server.id,
        "server_name": server.name,
        "host": server.host,
        "ovpn_port": server.ovpn_port,
        "ovpn_proto": server.ovpn_proto,
        "expires_at": acc.expires_at,
        "volume_limit_bytes": acc.volume_limit_bytes,
        "concurrent_limit": acc.concurrent_limit,
        "is_imported": bool(getattr(acc, "is_imported", False)),
        "search_claimed": bool(getattr(acc, "search_claimed", False)),
        "identity_verified": bool(getattr(acc, "identity_verified", False)),
        "renewals_count": int(getattr(acc, "renewals_count", 0) or 0),
    }


def _provision_order_impl(order_id: int) -> dict:
    """سفارش پرداخت‌شده را روی میکروتیک فعال می‌کند.

    اگر سفارش تمدید باشد (account_id دارد) همان اکانت تمدید می‌شود؛
    در غیر این صورت اکانت جدید ساخته می‌شود. فراخوانی مجدد = بدون اثر تکراری.
    MikroTikClientError در صورت خطای سرور پرتاب می‌شود (پول باید برگردانده شود).
    """
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if not order:
            raise ValueError("سفارش یافت نشد")
        product = db.get(Product, order.product_id)
        if not product:
            raise ValueError("محصول سفارش یافت نشد")

        if order.account_id:
            acc = db.get(UserAccount, order.account_id)
            if not acc:
                raise MikroTikClientError("اکانت موردنظر برای تمدید یافت نشد")
            # خرید «بسته رزرو» (نسخه 1.3.128): سفارش روی اکانت ثبت می‌شود ولی تا
            # تمام‌شدن بسته فعلی دست نمی‌خورد؛ فعال‌سازی خودکار/دستی جداگانه انجام می‌شود.
            if dict(order.commission_snapshot or {}).get("reserve_account_id"):
                _done_r = db.scalar(
                    select(AuditLog.id).where(
                        AuditLog.action == "reserve_attached",
                        AuditLog.entity_id == acc.id,
                        AuditLog.detail["order_id"].as_integer() == order.id,
                    )
                )
                if _done_r:
                    server = db.get(MikroTikServer, acc.server_id)
                    return _result(acc, server, decrypt(acc.password_encrypted))
                if acc.reserve_product_id:
                    # اسلات رزرو پر است: خرید تازه به‌صورت تمدید فوری اعمال می‌شود تا پول کاربر نسوزد.
                    return _renew_account_db(db, order, acc, product)
                return _attach_reserve_db(db, order, acc, product)
            # Idempotency تمدید: اگر این سفارش قبلاً همین اکانت را تمدید کرده، تکرار نکن
            done = db.scalar(
                select(AuditLog.id).where(
                    AuditLog.action == "account_renewed",
                    AuditLog.entity_id == acc.id,
                    AuditLog.detail["order_id"].as_integer() == order.id,
                )
            )
            if done:
                server = db.get(MikroTikServer, acc.server_id)
                return _result(acc, server, decrypt(acc.password_encrypted))
            return _renew_account_db(db, order, acc, product)

        # --- خرید جدید ---
        # Idempotency: اگر برای این سفارش اکانت قبلاً ساخته شده، همان را برگردان
        existing = db.scalar(select(UserAccount).where(UserAccount.order_id == order.id))
        if existing:
            server = db.get(MikroTikServer, existing.server_id)
            return _result(existing, server, decrypt(existing.password_encrypted))

        server_id = order.server_id or (product.server_ids or [None])[0]
        if not server_id:
            raise MikroTikClientError("سروری برای این سفارش انتخاب نشده است")
        server = db.get(MikroTikServer, server_id)
        if not server:
            raise MikroTikClientError("سرور انتخاب‌شده یافت نشد")

        username = gen_account_username(db, db.get(User, order.user_id), server.id,
                                    seller_id=order.seller_id)
        password = _gen_password()
        bound = _bound_profile(product)
        try:
            if bound:
                # محصول به پروفایل مشخص MikroTik وصل است: همان پروفایل فعال می‌شود
                # و shared-users هم صریحاً ۳ ست می‌شود تا یوزر سه‌کاربره شود.
                bound = _ensure_bound_profile(server.id, product)
                um.create_user(server.id, username, password, bound,
                               _BOT_CREATED_SHARED_USERS)
            else:
                profile = um.ensure_profile_and_limitation(
                    server.id, product.name, product.volume_bytes, f"{product.duration_days}d")
                um.create_user(server.id, username, password, profile,
                               _BOT_CREATED_SHARED_USERS)
        except MikroTikClientError:
            raise
        except Exception as e:  # noqa: BLE001 — خطای واقعی روتر باید به کاربر/مدیر گزارش شود
            raise MikroTikClientError(
                f"ایجاد کاربر روی MikroTik ناموفق بود: {e}") from e

        expiry = _now() + timedelta(days=product.duration_days)
        acc = UserAccount(
            user_id=order.user_id, username=username,
            password_encrypted=encrypt(password),
            server_id=server.id, product_id=product.id,
            status="active", expires_at=expiry,
            volume_limit_bytes=product.volume_bytes,
            concurrent_limit=_BOT_CREATED_SHARED_USERS,
            seller_id=order.seller_id, referrer_id=order.referrer_id,
            order_id=order.id,
        )
        db.add(acc)
        db.flush()
        db.add(AuditLog(
            actor_type="system", action="account_created",
            entity="user_account", entity_id=acc.id,
            detail={"order_id": order.id, "username": username, "server_id": server.id},
        ))
        db.commit()
        db.refresh(acc)
        return _result(acc, server, password)


def provision_order(order_id: int) -> dict:
    """پروویژنینگ سفارش با اولویت دروازهٔ API سرور (نسخه 1.3.178).

    هنگام تأیید رسید/خرید، ارتباطات خواندنی و کارهای پس‌زمینهٔ همان سرور
    موقتاً پشت دروازه می‌مانند تا MikroTik زیر فشار هم‌زمانی تایم‌اوت ندهد
    و فعال‌سازی سرویس بلافاصله جلو بیفتد.
    """
    try:
        from app.mikrotik import client as _mt_client178
        _ctx178 = _mt_client178.priority_api_mode()
    except Exception:  # noqa: BLE001 — نبود کلاینت نباید پروویژنینگ را متوقف کند
        return _provision_order_impl(order_id)
    with _ctx178:
        return _provision_order_impl(order_id)


def _server_password(server_id: int, username: str) -> Optional[str]:
    """رمز فعلی کاربر از MikroTik بدون هیچ تغییری روی سرور؛ None یعنی خوانده نشد.

    رمز کاربر هرگز عوض نمی‌شود (نسخه 1.3.127): بازسازی کاربر UM برای صفرشدن مصرف فقط
    با رمز ذخیره‌شده در ربات یا همین رمز فعلیِ خوانده‌شده از سرور انجام می‌شود.
    """
    try:
        return um.get_user_password(server_id, username) or None
    except Exception:  # noqa: BLE001
        return None


def _recreate_password(acc: UserAccount, server_id: int) -> tuple[Optional[str], bool]:
    """رمز بازسازی کاربر UM بدون عوض‌کردن رمز (نسخه 1.3.127+1.3.128).

    اول رمز ذخیره‌شده در ربات، وگرنه رمز فعلی خوانده‌شده از سرور. خروجی:
    (رمز یا None، آیا از سرور خوانده شد).
    """
    _pw = decrypt(acc.password_encrypted) if acc.password_encrypted else None
    if _pw:
        return _pw, False
    _srv_pw = _server_password(server_id, acc.username)
    return _srv_pw, bool(_srv_pw)


def _renew_account_db(db, order: Order, acc: UserAccount, product: Product) -> dict:
    """تمدید اکانت موجود (داخل یک Session)."""
    server = db.get(MikroTikServer, acc.server_id)
    if not server or not acc:
        raise MikroTikClientError("اکانت یا سرور یافت نشد")

    bound = _bound_profile(product)
    now = _now()
    # تمدید با پلن پولی است: shared-users همیشه ۳ می‌شود؛ حتی اکانت تست پس از
    # تمدید پولی دیگر تست نیست و روی ۱ نمی‌ماند (پایین is_test=False می‌شود).
    _shared = _BOT_CREATED_SHARED_USERS
    # رمز کاربر هرگز عوض نمی‌شود (نسخه 1.3.127): بازسازی UM فقط با رمز ذخیره‌شده یا
    # رمز فعلیِ خوانده‌شده از خود سرور انجام می‌شود؛ اگر هیچ‌کدام معلوم نبود، رمز
    # دست نمی‌خورد و کاربر روی سرور بازسازی نمی‌شود (پس مصرف سرور صفر نمی‌شود).
    _renewals_new = int(getattr(acc, "renewals_count", 0) or 0) + 1
    _pw = decrypt(acc.password_encrypted) if acc.password_encrypted else None
    _pw_from_server = False
    if not _pw:
        _pw = _server_password(server.id, acc.username)
        _pw_from_server = bool(_pw)
    try:
        if bound:
            # تمدید با پروفایل متصل: انتساب قبلی حذف و همان پروفایل دوباره فعال می‌شود
            # (validity پروفایل از همین لحظه شروع می‌شود)؛ پس انقضای دیتابیس هم از امروز است.
            bound = _ensure_bound_profile(server.id, product)
            um.renew_user(server.id, acc.username, bound, _shared, password=_pw)
        else:
            profile = um.ensure_profile_and_limitation(
                server.id, product.name, product.volume_bytes, f"{product.duration_days}d")
            um.renew_user(server.id, acc.username, profile, _shared, password=_pw)
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(
            f"تمدید کاربر روی MikroTik ناموفق بود: {e}") from e
    if bound:
        acc.expires_at = now + timedelta(days=product.duration_days)
    else:
        exp = _aware(acc.expires_at)
        base = exp if (exp and exp > now) else now
        acc.expires_at = base + timedelta(days=product.duration_days)
    acc.product_id = product.id
    acc.status = "active"
    acc.volume_limit_bytes = product.volume_bytes
    # تمدید با هر محصولی (همان روال تمدید مدیر): مصرف دوره قبل صفر می‌شود — فقط وقتی
    # کاربر روی سرور با رمز معلوم بازسازی شده باشد؛ وگرنه (رمز از هیچ‌جا معلوم نیست و
    # نباید عوض شود) مصرف دیتابیس هم دست نمی‌خورد تا با مصرف واقعی سرور یکی بماند.
    if _pw:
        acc.volume_used_bytes = 0
        acc.download_used_bytes = 0
        acc.upload_used_bytes = 0
    acc.renewals_count = _renewals_new
    acc.volume_warned_90 = False  # دوره جدید: هشدار ۹۰٪ دوباره می‌تواند ارسال شود (نسخه 1.3.128)
    if _pw_from_server:
        # رمز فعلی از سرور خوانده شد (بدون هیچ تغییری روی سرور) و در ربات ذخیره می‌شود
        # تا تحویل کانفیگ و تمدیدهای بعدی با همان رمز (بدون تغییر) انجام شود.
        acc.password_encrypted = encrypt(_pw)
    acc.concurrent_limit = _shared
    acc.is_test = False  # تمدید پولی: اکانت از حالت تست خارج و عادی می‌شود
    if order.seller_id:
        acc.seller_id = order.seller_id
    db.add(AuditLog(
        actor_type="system", action="account_renewed",
        entity="user_account", entity_id=acc.id,
        detail={"order_id": order.id, "username": acc.username,
                "product": product.name, "new_expiry": acc.expires_at.isoformat()},
    ))
    db.commit()
    db.refresh(acc)
    return _result(acc, server, decrypt(acc.password_encrypted), usage_zeroed=bool(_pw))


def _attach_reserve_db(db, order: Order, acc: UserAccount, product: Product) -> dict:
    """ثبت بسته رزرو روی اکانت (نسخه 1.3.128): خرید جدید روی سرور اثر نمی‌گذارد؛
    با تمام‌شدن بسته فعلی (حجم یا زمان) یا به‌صورت دستی فعال می‌شود."""
    server = db.get(MikroTikServer, acc.server_id)
    if not server:
        raise MikroTikClientError("سرور اکانت یافت نشد")
    acc.reserve_product_id = product.id
    acc.reserve_duration_days = int(product.duration_days or 0)
    acc.reserve_volume_bytes = int(product.volume_bytes or 0)
    acc.reserve_order_id = order.id
    db.add(AuditLog(
        actor_type="user", actor_id=order.user_id, action="reserve_attached",
        entity="user_account", entity_id=acc.id,
        detail={"order_id": order.id, "username": acc.username,
                "product": product.name, "duration_days": product.duration_days,
                "volume_bytes": product.volume_bytes},
    ))
    db.commit()
    db.refresh(acc)
    return _result(acc, server, decrypt(acc.password_encrypted))


def attach_reserve_for_admin(account_id: int, product_id: int,
                             actor_id: Optional[int] = None) -> dict:
    """ایجاد بسته رزرو برای اکانت از پنل مدیریت (نسخه 1.3.132).

    مثل خرید رزرو توسط کاربر، فقط روی دیتابیس ثبت می‌شود و روی سرور اثری ندارد؛
    بسته هنگام تمام‌شدن بسته فعلی یا با فعال‌سازی دستی جایگزین می‌شود.
    هر اکانت فقط یک بسته رزرو هم‌زمان دارد؛ اگر از قبل داشته باشد خطا می‌دهد.
    برمی‌گرداند: {account_id, username, product, duration_days, volume_bytes}
    """
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        if not acc:
            raise ValueError("اکانت یافت نشد")
        product = db.get(Product, int(product_id))
        if not product or not product.is_active:
            raise ValueError("محصول یافت نشد یا غیرفعال است")
        if acc.reserve_product_id:
            _cur = db.get(Product, acc.reserve_product_id)
            raise ValueError(
                "این اکانت همین حالا بسته رزرو دارد"
                + (f" («{_cur.name}»)" if _cur else "")
                + "؛ برای تغییر، اول آن را فعال کنید")
        acc.reserve_product_id = product.id
        acc.reserve_duration_days = int(product.duration_days or 0)
        acc.reserve_volume_bytes = int(product.volume_bytes or 0)
        acc.reserve_order_id = None
        db.add(AuditLog(
            actor_type="admin", actor_id=actor_id, action="reserve_attached_admin",
            entity="user_account", entity_id=acc.id,
            detail={"username": acc.username, "product": product.name,
                    "duration_days": product.duration_days,
                    "volume_bytes": product.volume_bytes, "source": "admin_panel"},
        ))
        db.commit()
        return {"account_id": acc.id, "username": acc.username,
                "product": product.name,
                "duration_days": acc.reserve_duration_days,
                "volume_bytes": acc.reserve_volume_bytes}


def grant_invite_gift_reserve(referrer_user_id: int, kind: str, milestone: int) -> Optional[dict]:
    """فعال‌کردن هدیهٔ دعوت در رزرو معرف (نسخه 1.3.157): یک ماه پلن ۳۰ گیگ رایگان.

    محصول هدیه = محصول فعال ۳۰ روزه با حجم ۳۰ گیگابایت. روی قدیمی‌ترین اکانت
    فعال معرف که رزرو خالی دارد ثبت می‌شود؛ اگر محصول یا اکانت مناسبی نبود
    None برمی‌گردد (و رویداد ثبت نمی‌شود تا در فرصت بعدی دوباره تلاش شود).
    برمی‌گرداند: {account_id, username, product, telegram_id}.
    """
    with SessionLocal() as db:
        product = (db.query(Product)
                   .filter(Product.is_active.is_(True),
                           Product.duration_days == 30,
                           Product.volume_bytes == 30 * 1024 ** 3)
                   .order_by(Product.id)
                   .first())
        if not product:
            return None
        accounts = (db.query(UserAccount)
                    .filter(UserAccount.user_id == int(referrer_user_id),
                            UserAccount.status == "active",
                            UserAccount.is_extra.is_(False),
                            UserAccount.is_test.is_(False))
                    .order_by(UserAccount.id)
                    .all())
        acc = next((a for a in accounts if not a.reserve_product_id), None)
        if not acc:
            return None
        ref_user = db.get(User, int(referrer_user_id))
        acc.reserve_product_id = product.id
        acc.reserve_duration_days = int(product.duration_days or 0)
        acc.reserve_volume_bytes = int(product.volume_bytes or 0)
        acc.reserve_order_id = None
        db.add(AuditLog(
            actor_type="system", action="invite_gift_granted",
            entity="user_account", entity_id=acc.id,
            detail={"referrer_user_id": int(referrer_user_id), "kind": kind,
                    "milestone": int(milestone), "username": acc.username,
                    "product": product.name,
                    "duration_days": acc.reserve_duration_days,
                    "volume_bytes": acc.reserve_volume_bytes,
                    "source": "invite_gift"}))
        db.commit()
        return {"account_id": acc.id, "username": acc.username,
                "product": product.name,
                "telegram_id": ref_user.telegram_id if ref_user else None}


def activate_reserve_package(account_id: int, actor_type: str = "system",
                             actor_id: Optional[int] = None) -> dict:
    """فعال‌کردن بسته رزروِ ثبت‌شده روی اکانت (نسخه 1.3.128).

    بسته فعلی تمام می‌شود و بسته رزرو جای آن می‌نشیند: کاربر UM با همان رمز (ذخیره‌شده
    یا خوانده‌شده از سرور — رمز هرگز عوض نمی‌شود) بازسازی، مصرف صفر و پروفایل/حجم/مدت
    بسته رزرو از همین لحظه اعمال می‌شود. اگر رمز معلوم نباشد، فعال‌سازی انجام نمی‌شود
    (MikroTikClientError) تا هم رمز کاربر عوض نشود و هم مصرف واقعاً صفر شود.
    برمی‌گرداند: _result با usage_zeroed=True و کلید activated_product.
    """
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        if not acc:
            raise ValueError("اکانت یافت نشد")
        if not acc.reserve_product_id:
            raise ValueError("بسته رزروی برای این اکانت ثبت نشده است")
        server = db.get(MikroTikServer, acc.server_id)
        if not server:
            raise MikroTikClientError("سرور اکانت یافت نشد")
        product = db.get(Product, acc.reserve_product_id)
        _duration = int(product.duration_days or 0) if product else int(acc.reserve_duration_days or 0)
        _volume = int(product.volume_bytes or 0) if product else int(acc.reserve_volume_bytes or 0)
        _pname = product.name if product else "بسته رزرو"
        _reserve_order_id = acc.reserve_order_id
        _pw, _pw_from_server = _recreate_password(acc, server.id)
        if not _pw:
            raise MikroTikClientError(
                "رمز فعلی این اکانت نه در ربات ذخیره شده و نه از سرور خوانده شد؛ "
                "برای اینکه رمز کاربر عوض نشود، فعال‌سازی بسته رزرو انجام نشد.")
        _uname, _sid = acc.username, server.id
    # --- عملیات روی سرور (خارج از تراکنش خواندن) ---
    bound = _bound_profile(product) if product else None
    try:
        if bound:
            bound = _ensure_bound_profile(_sid, product)
            um.renew_user(_sid, _uname, bound, _BOT_CREATED_SHARED_USERS, password=_pw)
        else:
            profile = um.ensure_profile_and_limitation(_sid, _pname, _volume, f"{_duration}d")
            um.renew_user(_sid, _uname, profile, _BOT_CREATED_SHARED_USERS, password=_pw)
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(
            f"فعال‌سازی بسته رزرو روی MikroTik ناموفق بود: {e}") from e
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        acc.product_id = acc.reserve_product_id
        acc.volume_limit_bytes = _volume
        acc.expires_at = _now() + timedelta(days=_duration)
        acc.volume_used_bytes = 0
        acc.download_used_bytes = 0
        acc.upload_used_bytes = 0
        acc.renewals_count = int(acc.renewals_count or 0) + 1
        acc.concurrent_limit = _BOT_CREATED_SHARED_USERS
        acc.is_test = False
        acc.status = "active"
        acc.volume_warned_90 = False
        if _pw_from_server:
            acc.password_encrypted = encrypt(_pw)
        if _reserve_order_id:
            _rord = db.get(Order, _reserve_order_id)
            if _rord is not None and _rord.seller_id:
                acc.seller_id = _rord.seller_id
        acc.reserve_product_id = None
        acc.reserve_duration_days = 0
        acc.reserve_volume_bytes = 0
        acc.reserve_order_id = None
        db.add(AuditLog(
            actor_type=actor_type, actor_id=actor_id, action="reserve_activated",
            entity="user_account", entity_id=acc.id,
            detail={"username": acc.username, "product": _pname,
                    "duration_days": _duration, "volume_bytes": _volume,
                    "reserve_order_id": _reserve_order_id},
        ))
        db.commit()
        db.refresh(acc)
        _res = _result(acc, server, decrypt(acc.password_encrypted), usage_zeroed=True)
    _res["activated_product"] = _pname
    return _res


def renew_account(account_id: int, product_id: int, order_id: int) -> dict:
    """تمدید مستقیم یک اکانت با یک محصول (وقتی سفارش از قبل در جای دیگری ثبت شده)."""
    with SessionLocal() as db:
        acc = db.get(UserAccount, account_id)
        product = db.get(Product, product_id)
        if not acc or not product:
            raise ValueError("اکانت یا محصول یافت نشد")
        order = db.get(Order, order_id)
        return _renew_account_db(db, order, acc, product)


# ---------------------------------------------------------------------------
# عملیات تکمیلی اکانت (فاز ۲)
# ---------------------------------------------------------------------------
def _owned_account(db, account_id: int, user_id: Optional[int] = None) -> UserAccount:
    acc = db.get(UserAccount, account_id)
    if not acc:
        raise ValueError("اکانت یافت نشد")
    if user_id is not None and acc.user_id != user_id:
        raise ValueError("این اکانت متعلق به شما نیست")
    return acc


def _remaining_validity(acc: UserAccount) -> str:
    """باقی‌مانده اعتبار اکانت به فرمت RouterOS برای پروفایل UM جدید."""
    exp = _aware(acc.expires_at)
    if not exp:
        return "30d"
    days = math.ceil((exp - _now()).total_seconds() / 86400)
    return f"{max(1, days)}d"


def set_account_concurrent(account_id: int, concurrent: int,
                           actor_id: Optional[int] = None) -> dict:
    """تعیین تعداد اتصال همزمان یک اکانت توسط مدیر (همگام با MikroTik/UM)."""
    concurrent = int(concurrent)
    if concurrent < 1 or concurrent > 20:
        raise ValueError("تعداد اتصال همزمان باید بین ۱ تا ۲۰ باشد")
    with SessionLocal() as db:
        acc = _owned_account(db, account_id)
        server = db.get(MikroTikServer, acc.server_id)
        old = acc.concurrent_limit
        um.set_concurrent_limit(server.id, acc.username, concurrent)
        acc.concurrent_limit = concurrent
        db.add(AuditLog(
            actor_type="admin" if actor_id else "system", actor_id=actor_id,
            action="account_concurrent_set", entity="user_account", entity_id=acc.id,
            detail={"username": acc.username, "from": old, "to": concurrent}))
        db.commit()
        return {"account_id": acc.id, "username": acc.username,
                "concurrent_limit": concurrent, "server_id": server.id}


def repair_concurrent_limits() -> dict:
    """اصلاح shared-users اکانت‌های قبلیِ ساخته‌شده توسط ربات روی MikroTik.

    فقط اکانت‌هایی که ربات ساخته است مشمول‌اند؛ اکانت تستِ خالص (بدون هیچ پلن
    پولی، همیشه ۱) و اکانت‌های ایمپورت‌شده از MikroTik دست نمی‌خورند
    (ایمپورت‌شده هنگام تمدید از طریق ربات به هر پلنی shared-users=3 می‌شود).
    استثنا: اکانت تستی که قبلاً با پلن پولی تمدید شده ولی هنوز پرچم تست دارد
    (product_id گرفته) — آن هم ۳ می‌شود و از حالت تست خارج می‌گردد.
    برای اکانت ربات‌ساز، مقدار دیتابیس (۳) روی UM اعمال می‌شود و فقط موارد
    ناهماهنگ set می‌شوند؛ تنظیم دستی بعدی مدیر چون در دیتابیس ذخیره می‌شود
    حفظ می‌گردد. خروجی: {checked, fixed, missing, failed}.
    """
    with SessionLocal() as db:
        rows = []
        for a in (db.query(UserAccount)
                  .filter(UserAccount.status != "disabled").all()):
            if getattr(a, "is_imported", False):
                continue
            converted_test = bool(getattr(a, "is_test", False)
                                  and getattr(a, "product_id", None) is not None)
            if getattr(a, "is_test", False) and not converted_test:
                continue  # تست خالص: همیشه ۱ می‌ماند
            target = (_BOT_CREATED_SHARED_USERS if converted_test
                      else _concurrent_or_default(a.concurrent_limit))
            rows.append((a.id, a.server_id, a.username, target,
                         int(a.concurrent_limit or 0), converted_test))
    by_server: dict[int, list] = {}
    for row in rows:
        by_server.setdefault(row[1], []).append(row)
    checked = fixed = missing = failed = 0
    db_fixes: list[tuple[int, int, bool]] = []
    for server_id, items in by_server.items():
        try:
            raw, errors = um.fetch_existing_users(server_id)
        except Exception:  # noqa: BLE001 - یک سرور خطادار بقیه را متوقف نکند
            failed += len(items)
            continue
        if any(str(e).startswith("User Manager") for e in (errors or [])):
            failed += len(items)
            continue
        shared_map: dict[str, int] = {}
        for u in raw or []:
            if u.get("source") != "user-manager":
                continue
            try:
                shared_map[str(u.get("username"))] = int(u.get("shared_users") or 1)
            except (TypeError, ValueError):
                shared_map[str(u.get("username"))] = 1
        for acc_id, _sid, username, target, db_value, converted_test in items:
            checked += 1
            if db_value != target or converted_test:
                db_fixes.append((acc_id, target, converted_test))
            current = shared_map.get(username)
            if current is None:
                missing += 1
                continue
            if current == target:
                continue
            try:
                um.set_concurrent_limit(server_id, username, target)
                fixed += 1
            except Exception:  # noqa: BLE001
                failed += 1
    if db_fixes:
        with SessionLocal() as db:
            for acc_id, target, converted_test in db_fixes:
                acc = db.get(UserAccount, acc_id)
                if acc:
                    acc.concurrent_limit = target
                    if converted_test:
                        acc.is_test = False
            db.commit()
    return {"checked": checked, "fixed": fixed, "missing": missing, "failed": failed}


def suspend_account(account_id: int, user_id: Optional[int] = None,
                    actor_id: Optional[int] = None) -> dict:
    """تعلیق موقت اکانت (قطع دسترسی روی میکروتیک بدون حذف)."""
    with SessionLocal() as db:
        acc = _owned_account(db, account_id, user_id)
        um.disable_user(acc.server_id, acc.username)
        acc.status = "suspended"
        db.add(AuditLog(
            actor_type="admin" if actor_id else "user", actor_id=actor_id or user_id,
            action="account_suspended", entity="user_account", entity_id=acc.id,
            detail={"username": acc.username}))
        db.commit()
        return {"account_id": acc.id, "username": acc.username, "status": acc.status}


def resume_account(account_id: int, user_id: Optional[int] = None,
                   actor_id: Optional[int] = None) -> dict:
    """فعال‌سازی مجدد اکانت معلق (اگر منقضی نشده باشد)."""
    with SessionLocal() as db:
        acc = _owned_account(db, account_id, user_id)
        exp = _aware(acc.expires_at)
        if exp and exp <= _now():
            raise ValueError("این سرویس منقضی شده است؛ ابتدا تمدید کنید")
        um.enable_user(acc.server_id, acc.username)
        acc.status = "active"
        db.add(AuditLog(
            actor_type="admin" if actor_id else "user", actor_id=actor_id or user_id,
            action="account_resumed", entity="user_account", entity_id=acc.id,
            detail={"username": acc.username}))
        db.commit()
        return {"account_id": acc.id, "username": acc.username, "status": acc.status}


def renew_mikrotik_user_for_admin(server_id: int, username: str,
                                  profile_name: str,
                                  actor_id: Optional[int] = None) -> dict:
    """تمدید/فعال‌سازی کاربر میکروتیک با پروفایل انتخابی مدیر (نسخه 1.3.116).

    انتساب‌های پروفایل قبلی حذف و پروفایل انتخابی فعال می‌شود؛ با این کار
    اعتبار پروفایل از نو شروع و شمارنده‌های مصرف کاربر (تب Users در UM)
    برای دوره جدید صفر می‌شود و کاربر از حالت disabled خارج می‌گردد.
    اگر اکانت رباتِ هم‌نامی روی همین سرور باشد: وضعیتش active و تاریخ انقضایش از
    روی سرور خوانده و ثبت می‌شود؛ مصرف ذخیره‌شده فقط وقتی صفر می‌شود که کاربر روی
    سرور با رمز معلوم (ذخیره‌شده یا خوانده‌شده از سرور) بازسازی شده باشد — رمز کاربر
    هرگز عوض نمی‌شود (نسخه 1.3.127).
    """
    server_id = int(server_id)
    username = str(username or "").strip()
    profile_name = str(profile_name or "").strip()
    if not username:
        raise ValueError("نام کاربری خالی است")
    if not profile_name:
        raise ValueError("پروفایل انتخاب نشده است")
    with SessionLocal() as db:
        acc = db.scalar(select(UserAccount).where(
            UserAccount.server_id == server_id,
            UserAccount.username == username))
        _conc = acc.concurrent_limit if acc else None
        _stored_pw = (decrypt(acc.password_encrypted)
                      if acc and acc.password_encrypted else None)
    # رمز کاربر هرگز عوض نمی‌شود (نسخه 1.3.127): بازسازی UM برای صفرشدن مصرف فقط با
    # رمز ذخیره‌شده در ربات یا رمز فعلیِ خوانده‌شده از خود سرور (بدون هیچ تغییری روی
    # سرور) انجام می‌شود؛ اگر رمز از هیچ‌کدام معلوم نبود، رمز دست نمی‌خورد و کاربر
    # روی سرور بازسازی نمی‌شود (فقط پروفایل/انقضا عوض می‌شود و مصرف سرور صفر نمی‌شود).
    if _stored_pw:
        _pw_admin, _pw_source = _stored_pw, "stored"
    else:
        _srv_pw_admin = _server_password(server_id, username)
        _pw_admin = _srv_pw_admin
        _pw_source = "server" if _srv_pw_admin else "unknown"
    um.renew_user(server_id, username, profile_name,
                  concurrent_connections=_conc, password=_pw_admin)
    try:
        _new_exp = um.get_user_expiry(server_id, username)
    except Exception:  # noqa: BLE001 — خواندن انقضای تازه از سرور نشد؛ قبلی می‌ماند
        _new_exp = None
    _in_bot = False
    with SessionLocal() as db:
        acc = db.scalar(select(UserAccount).where(
            UserAccount.server_id == server_id,
            UserAccount.username == username))
        _in_bot = acc is not None
        if acc is not None:
            acc.status = "active"
            acc.expires_at = _aware(_new_exp) if _new_exp is not None else None
            # مصرف دیتابیس ربات فقط وقتی صفر می‌شود که کاربر روی سرور با رمز معلوم
            # بازسازی شده باشد (نسخه 1.3.123+1.3.127)؛ وگرنه مصرف واقعی سرور می‌ماند.
            if _pw_admin:
                acc.volume_used_bytes = 0
                acc.download_used_bytes = 0
                acc.upload_used_bytes = 0
                if _pw_source == "server":
                    acc.password_encrypted = encrypt(_pw_admin)
        db.add(AuditLog(
            actor_type="admin" if actor_id else "system", actor_id=actor_id,
            action="mikrotik_user_renewed", entity="user_account",
            entity_id=acc.id if acc else None,
            detail={"username": username, "server_id": server_id,
                    "profile": profile_name, "recreated": bool(_pw_admin),
                    "password_source": _pw_source}))
        db.commit()
    return {"username": username, "profile_name": profile_name,
            "expires_at": _new_exp, "in_bot": _in_bot,
            "new_password": None, "usage_zeroed": bool(_pw_admin),
            "password_source": _pw_source}


def set_mikrotik_user_disabled_for_admin(server_id: int, username: str,
                                         disabled: bool,
                                         actor_id: Optional[int] = None) -> dict:
    """فعال/غیرفعال‌کردن کاربر میکروتیک از پنل مدیریت (نسخه 1.3.116).

    اول روی سرور انجام می‌شود (UM و PPP Secret هم‌نام)؛ اگر اکانت رباتِ
    هم‌نامی روی همین سرور داشته باشد وضعیتش هم هم‌گام می‌شود: غیرفعال‌سازیِ
    اکانتِ فعال آن را «suspended» می‌کند و فعال‌سازی، اکانت معلق را برمی‌گرداند.
    فعال‌کردنِ اکانت رباتِ تاریخ‌گذشته فقط با تمدید ممکن است (مثل
    resume_account) و قبل از هر تغییری روی سرور خطا داده می‌شود.
    """
    server_id = int(server_id)
    username = str(username or "").strip()
    if not username:
        raise ValueError("نام کاربری خالی است")
    with SessionLocal() as db:
        acc = db.scalar(select(UserAccount).where(
            UserAccount.server_id == server_id,
            UserAccount.username == username))
        if acc is not None and not disabled:
            exp = _aware(acc.expires_at)
            if exp and exp <= _now():
                raise ValueError(
                    "این اکانت منقضی شده است؛ فعال‌سازی ساده ممکن نیست — از لیست میکروتیک با انتخاب پروفایل تمدیدش کنید")
    um.set_user_disabled(server_id, username, bool(disabled))
    with SessionLocal() as db:
        acc = db.scalar(select(UserAccount).where(
            UserAccount.server_id == server_id,
            UserAccount.username == username))
        _in_bot = acc is not None
        if acc is not None:
            if disabled and acc.status == "active":
                acc.status = "suspended"
            elif not disabled and acc.status in ("suspended", "disabled", "expired"):
                acc.status = "active"
        db.add(AuditLog(
            actor_type="admin" if actor_id else "system", actor_id=actor_id,
            action="mikrotik_user_toggled", entity="user_account",
            entity_id=acc.id if acc else None,
            detail={"username": username, "server_id": server_id,
                    "disabled": bool(disabled)}))
        db.commit()
        return {"username": username, "server_id": server_id,
                "disabled": bool(disabled), "in_bot": _in_bot,
                "account_id": acc.id if acc else None}


def delete_account_for_admin(account_id: int, actor_id: Optional[int] = None) -> dict:
    """حذف کامل اکانت (فقط مدیر اصلی از پنل مدیریت صدا می‌زند).

    اول کاربر از روی MikroTik حذف می‌شود؛ اگر سرور خطا بدهد دیتابیس دست‌نخورده
    می‌ماند و خطا به فراخواننده برمی‌گردد. ارجاع‌های دیتابیس (سفارش‌ها و درخواست‌های
    تأیید هویت) قبل از حذف سطر اکانت پاک/خالی می‌شوند تا قید کلید خارجی نماند.
    """
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        if not acc:
            raise ValueError("اکانت یافت نشد")
        _acc_id = acc.id
        _username = acc.username
        _server_id = acc.server_id
        _user_id = acc.user_id
        server = db.get(MikroTikServer, _server_id)
        if server:
            um.delete_user(server.id, _username)
        db.execute(update(Order).where(Order.account_id == _acc_id)
                   .values(account_id=None))
        db.execute(delete(IdentityVerificationRequest)
                   .where(IdentityVerificationRequest.account_id == _acc_id))
        db.delete(acc)
        db.add(AuditLog(
            actor_type="admin" if actor_id else "system", actor_id=actor_id,
            action="account_deleted", entity="user_account", entity_id=_acc_id,
            detail={"username": _username, "server_id": _server_id}))
        db.commit()
        return {"account_id": _acc_id, "username": _username, "server_id": _server_id,
                "user_id": _user_id}


def _auto_import_unmatched(db, server_id: int, merged: dict, names: list,
                           by_name: dict, by_lower: dict) -> int:
    """ثبت خودکار کاربران زنده میکروتیکِ بدون اکانت ربات (نسخه 1.3.122).

    هر کاربر زنده‌ای که هنوز در ربات اکانت ندارد، دقیقاً مثل ایمپورت دستی بدون
    مالک ثبت می‌شود (وضعیت و اتصال همزمان از روی سرور؛ سقف حجم و تاریخ انقضا/
    شروع هم مثل ایمپورت دستی از UM خوانده می‌شود و خطای خواندنشان ایمپورت را
    نمی‌خواباند) تا از این به بعد «کاربر میکروتیک» جدا از «کاربر ربات» وجود
    نداشته باشد — همه کاربران سرور، اکانت ربات هم داشته باشند.
    """
    volume_limits: dict[str, int] = {}
    expiries: dict[str, datetime] = {}
    starts: dict[str, datetime] = {}
    if any("user-manager" in (merged[n].get("sources") or []) for n in names):
        try:
            volume_limits = um.get_all_volume_limits(server_id) or {}
        except Exception:  # noqa: BLE001
            volume_limits = {}
        try:
            expiries = um.get_all_expiries(server_id) or {}
        except Exception:  # noqa: BLE001
            expiries = {}
        try:
            starts = um.get_all_starts(server_id) or {}
        except Exception:  # noqa: BLE001
            starts = {}
    created = 0
    for name in names:
        m = merged[name]
        try:
            shared = int(m.get("shared_users") or 1)
        except (TypeError, ValueError):
            shared = 1
        _kw = dict(
            user_id=None, username=name[:64], password_encrypted="",
            server_id=server_id, product_id=None,
            status="disabled" if m.get("disabled") else "active",
            concurrent_limit=max(1, shared),
            volume_limit_bytes=int(volume_limits.get(name) or 0),
            expires_at=expiries.get(name),
            volume_used_bytes=0, is_extra=False, is_imported=True,
            comment=str(m.get("comment") or "")[:1000])
        _start = starts.get(name)
        if _start is not None:
            _kw["created_at"] = _start
        acc = UserAccount(**_kw)
        db.add(acc)
        db.flush()
        _info = {"account_id": acc.id, "user_id": None,
                 "owner_telegram_id": None, "bot_status": acc.status,
                 "bot_expires_at": acc.expires_at}
        by_name[str(acc.username)] = _info
        by_lower[str(acc.username).lower()] = _info
        created += 1
    if created:
        db.add(AuditLog(
            actor_type="system", actor_id=None, action="users_imported",
            entity="mikrotik_server", entity_id=server_id,
            detail={"auto_imported": created}))
        db.commit()
    return created


def _merge_mikrotik_users(raw) -> dict:
    """ادغام ردیف‌های خام UM+PPP به‌ازای نام کاربری (منطق مشترک فهرست زنده و سینک روزانه)."""
    merged: dict[str, dict] = {}
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        _raw_name = item.get("username")
        name = "" if _raw_name is None else str(_raw_name).strip()
        if not name:
            continue
        m = merged.setdefault(name, {"username": name, "disabled": True,
                                     "sources": [], "shared_users": None,
                                     "um_states": [], "um_profiles": [], "comment": ""})
        _src = str(item.get("source") or "").strip()
        if _src and _src not in m["sources"]:
            m["sources"].append(_src)
        if not item.get("disabled"):
            m["disabled"] = False
        try:
            _sh = int(item.get("shared_users") or 0)
        except (TypeError, ValueError):
            _sh = 0
        if _sh and (m["shared_users"] is None or _sh > m["shared_users"]):
            m["shared_users"] = _sh
        for _k116 in ("um_states", "um_profiles"):
            for _v116 in item.get(_k116) or []:
                if _v116 not in m[_k116]:
                    m[_k116].append(_v116)
        # کامنت: میکروتیک (UM) اولویت دارد؛ PPP فقط اگر UM کامنتی نداشت (نسخه 1.3.151)
        _cmt151 = str(item.get("comment") or "").strip()
        if _cmt151 and (_src == "user-manager" or not m.get("comment")):
            m["comment"] = _cmt151
    return merged


def _list_bot_accounts_for_admin(server_id: int) -> dict:
    """فهرست کاربران سرور از دیتابیس ربات (نسخه 1.3.179) — بدون هیچ خواندن زنده‌ای.

    کاربران MikroTik در سینک روزانه ساعت ۲۴ به اکانت ربات تبدیل می‌شوند، پس
    فهرست‌ها و جستجوها از دیتابیس خوانده می‌شوند و ربات برای نمایش اطلاعات
    مجبور نیست هر بار به MikroTik وصل شود.
    """
    server_id = int(server_id)
    with SessionLocal() as db:
        server = db.get(MikroTikServer, server_id)
        server_name = server.name if server else f"سرور #{server_id}"
        items = []
        for a in db.scalars(select(UserAccount).where(
                UserAccount.server_id == server_id)).all():
            owner_tg = None
            if a.user_id:
                _owner = db.get(User, a.user_id)
                owner_tg = _owner.telegram_id if _owner else None
            reserve_name = None
            if a.reserve_product_id:
                _rp = db.get(Product, a.reserve_product_id)
                reserve_name = _rp.name if _rp else None
            _exp_cat = ("valid" if a.status == "active"
                        and (a.expires_at is None or _aware(a.expires_at) > _now())
                        else "expired")
            items.append({
                "username": str(a.username), "disabled": a.status != "active",
                "sources": ["user-manager"],
                "shared_users": int(a.concurrent_limit or 1),
                "in_bot": True, "bot_account_id": a.id,
                "owner_user_id": a.user_id, "owner_telegram_id": owner_tg,
                "bot_status": a.status,
                "has_reserve": bool(a.reserve_product_id),
                "reserve_product_name": reserve_name,
                "expiry_category": _exp_cat, "um_states": [], "um_profiles": [],
                "comment": str(getattr(a, "comment", "") or ""),
            })
    items.sort(key=lambda i: str(i["username"]).lower())
    return {"server_id": server_id, "server_name": server_name, "items": items,
            "total": len(items), "errors": [], "live": False}


def list_mikrotik_users_for_admin(server_id: int, live: bool = False) -> dict:
    """فهرست کاربران سرور؛ پیش‌فرض از دیتابیس ربات (نسخه 1.3.179).

    با live=True همان خواندن زنده قبلی انجام می‌شود — فقط وقتی صریحاً لازم
    باشد (دکمه دستی مدیر/بازخوانی فوری): کاربران UM و PPP ادغام، کامنت‌ها
    همگام و کاربران بدون اکانت ربات خودکار ایمپورت می‌شوند (نسخه 1.3.122).
    برمی‌گرداند: {"server_id", "server_name", "items", "total", "errors", "live"}.
    """
    server_id = int(server_id)
    if not live:
        return _list_bot_accounts_for_admin(server_id)
    if hasattr(um, "fetch_existing_users"):
        raw, fetch_errors = um.fetch_existing_users(server_id)
    else:  # سازگاری با Mockهای قدیمی
        raw, fetch_errors = um.import_existing_users(server_id), []
    merged = _merge_mikrotik_users(raw)
    with SessionLocal() as db:
        server = db.get(MikroTikServer, server_id)
        server_name = server.name if server else f"سرور #{server_id}"
        by_name: dict[str, dict] = {}
        by_lower: dict[str, dict] = {}
        for a in db.scalars(select(UserAccount).where(
                UserAccount.server_id == server_id)).all():
            _info = {"account_id": a.id, "user_id": a.user_id,
                     "owner_telegram_id": None,
                     "bot_status": a.status, "bot_expires_at": a.expires_at,
                     "has_reserve": bool(a.reserve_product_id),
                     "reserve_product_name": None,
                     "comment": str(getattr(a, "comment", "") or "")}
            if a.reserve_product_id:
                _rp129 = db.get(Product, a.reserve_product_id)
                _info["reserve_product_name"] = _rp129.name if _rp129 else None
            if a.user_id:
                _owner = db.get(User, a.user_id)
                _info["owner_telegram_id"] = _owner.telegram_id if _owner else None
            by_name[str(a.username)] = _info
            by_lower[str(a.username).lower()] = _info
        # یکی‌شدن کاربران میکروتیک و ربات (نسخه 1.3.122)
        _unmatched122 = [_n for _n in merged
                         if _n not in by_name and _n.lower() not in by_lower]
        if _unmatched122:
            _auto_import_unmatched(db, server_id, merged, _unmatched122,
                                   by_name, by_lower)
        # کامنت میکروتیک در ربات هم ذخیره می‌شود تا در صفحه اکانت دیده شود (نسخه 1.3.151)
        _cmt_updates151 = []
        for _n151, _m151 in merged.items():
            _mtc151 = str(_m151.get("comment") or "")
            _b151 = by_name.get(_n151) or by_lower.get(_n151.lower())
            if _mtc151 and _b151 and _b151.get("comment") != _mtc151:
                _cmt_updates151.append((int(_b151["account_id"]), _mtc151))
        for _aid151, _mtc151 in _cmt_updates151:
            _a151 = db.get(UserAccount, _aid151)
            if _a151:
                _a151.comment = _mtc151
        if _cmt_updates151:
            db.commit()
    items = []
    for name in sorted(merged, key=lambda n: n.lower()):
        m = merged[name]
        _bot = by_name.get(name) or by_lower.get(name.lower())
        # دسته انقضا (نسخه 1.3.114): در ربات از روی اکانت ربات؛ فقط-میکروتیک
        # از روی فعال/غیرفعال بودن روی سرور (تاریخ انقضای جداگانه‌ای در UM خوانده نمی‌شود).
        if _bot:
            _exp_cat = ("valid" if _bot["bot_status"] == "active"
                        and (_bot["bot_expires_at"] is None
                             or _aware(_bot["bot_expires_at"]) > _now())
                        else "expired")
        else:
            _exp_cat = "expired" if m["disabled"] else "valid"
        items.append({
            "username": m["username"], "disabled": m["disabled"],
            "sources": m["sources"], "shared_users": m["shared_users"],
            "in_bot": _bot is not None,
            "bot_account_id": _bot["account_id"] if _bot else None,
            "owner_user_id": _bot["user_id"] if _bot else None,
            "owner_telegram_id": _bot["owner_telegram_id"] if _bot else None,
            "bot_status": _bot["bot_status"] if _bot else None,
            "has_reserve": bool(_bot.get("has_reserve")) if _bot else False,
            "reserve_product_name": _bot.get("reserve_product_name") if _bot else None,
            "expiry_category": _exp_cat,
            "um_states": m["um_states"], "um_profiles": m["um_profiles"],
            "comment": str(m.get("comment") or (_bot.get("comment") if _bot else "") or ""),
        })
    return {"server_id": server_id, "server_name": server_name,
            "items": items, "total": len(items),
            "errors": list(fetch_errors or []), "live": True}


def delete_mikrotik_user_for_admin(server_id: int, username: str,
                                   actor_id: Optional[int] = None) -> dict:
    """حذف کامل کاربر از MikroTik و (اگر بود) از دیتابیس ربات — فقط مدیر اصلی از پنل.

    اول کاربر از روی MikroTik حذف می‌شود (User Manager و PPP Secret هم‌نام)؛ اگر
    سرور خطا بدهد دیتابیس دست‌نخورده می‌ماند. بعد اگر اکانت(هایی) با همان نام روی
    همان سرور در ربات بود، سطرشان با پاک‌کردن ارجاع سفارش‌ها و درخواست‌های تأیید
    هویت حذف می‌شود.
    """
    server_id = int(server_id)
    username = str(username or "").strip()
    if not username:
        raise ValueError("نام کاربری خالی است")
    um.delete_user(server_id, username)
    _acc_ids: list[int] = []
    _owner_ids: list[int] = []
    with SessionLocal() as db:
        rows = db.scalars(select(UserAccount).where(
            UserAccount.server_id == server_id,
            UserAccount.username == username)).all()
        for acc in rows:
            _acc_ids.append(acc.id)
            if acc.user_id:
                _owner_ids.append(acc.user_id)
            db.execute(update(Order).where(Order.account_id == acc.id)
                       .values(account_id=None))
            db.execute(delete(IdentityVerificationRequest)
                       .where(IdentityVerificationRequest.account_id == acc.id))
            db.delete(acc)
        db.add(AuditLog(
            actor_type="admin" if actor_id else "system", actor_id=actor_id,
            action="mikrotik_user_deleted", entity="mikrotik_server",
            entity_id=server_id,
            detail={"username": username, "bot_account_ids": _acc_ids}))
        db.commit()
    return {"username": username, "server_id": server_id,
            "bot_account_ids": _acc_ids, "owner_user_ids": _owner_ids}


def create_account_for_admin(product_id: int, server_id: int,
                             owner_tg_id: Optional[int] = None,
                             actor_id: Optional[int] = None) -> dict:
    """ساخت مستقیم کاربر/اکانت جدید توسط مدیر اصلی (نسخه 1.3.136).

    محصول و سرور را مدیر انتخاب می‌کند؛ نام کاربری و رمز مثل خرید عادی خودکار
    ساخته و روی MikroTik با پروفایل محصول (متصل یا خودکار) ایجاد می‌شود.
    اگر شناسه تلگرام مالک داده شود اکانت به همان کاربر ربات وصل می‌شود؛ وگرنه
    بدون مالک (مثل اکانت ایمپورت‌شده) ساخته می‌شود تا بعداً Claim شود.
    سفارش یا پورسانتی در کار نیست؛ مستقیم _result با رمز یک‌بارمصرف برمی‌گردد.
    """
    with SessionLocal() as db:
        product = db.get(Product, int(product_id))
        if not product or not product.is_active:
            raise ValueError("محصول یافت نشد یا غیرفعال است")
        server = db.get(MikroTikServer, int(server_id))
        if not server or not server.is_active:
            raise ValueError("سرور یافت نشد یا غیرفعال است")
        if product.server_ids and server.id not in product.server_ids:
            raise ValueError("این محصول روی این سرور فعال نیست؛ سرور دیگری انتخاب کنید")
        owner = None
        owner_id = None
        if owner_tg_id:
            owner = db.scalar(select(User).where(
                User.telegram_id == int(owner_tg_id)))
            if not owner:
                raise ValueError("کاربر ربات با این شناسه تلگرام یافت نشد")
            owner_id = owner.id
        username = gen_account_username(db, owner, server.id)
        password = _gen_password()
        bound = _bound_profile(product)
        try:
            if bound:
                bound = _ensure_bound_profile(server.id, product)
                um.create_user(server.id, username, password, bound,
                               _BOT_CREATED_SHARED_USERS)
            else:
                profile = um.ensure_profile_and_limitation(
                    server.id, product.name, product.volume_bytes,
                    f"{product.duration_days}d")
                um.create_user(server.id, username, password, profile,
                               _BOT_CREATED_SHARED_USERS)
        except MikroTikClientError:
            raise
        except Exception as e:  # noqa: BLE001
            raise MikroTikClientError(
                f"ایجاد کاربر روی MikroTik ناموفق بود: {e}") from e
        acc = UserAccount(
            user_id=owner_id, username=username,
            password_encrypted=encrypt(password),
            server_id=server.id, product_id=product.id,
            status="active",
            expires_at=_now() + timedelta(days=int(product.duration_days or 0)),
            volume_limit_bytes=int(product.volume_bytes or 0),
            concurrent_limit=_BOT_CREATED_SHARED_USERS,
        )
        db.add(acc)
        db.flush()
        db.add(AuditLog(
            actor_type="admin", actor_id=actor_id, action="account_created_admin",
            entity="user_account", entity_id=acc.id,
            detail={"username": username, "server_id": server.id,
                    "product": product.name, "owner_tg_id": owner_tg_id,
                    "source": "admin_panel"},
        ))
        db.commit()
        db.refresh(acc)
        _res = _result(acc, server, password)
        _res["product"] = product.name
        _res["owner_telegram_id"] = owner_tg_id
        return _res


def create_ppp_secret_for_admin(server_id: int, name: str, password: str,
                                service: str = "any", profile: str = "default",
                                template_name: Optional[str] = None,
                                actor_id: Optional[int] = None) -> dict:
    """ساخت مستقیم PPP Secret روی MikroTik توسط مدیر اصلی (نسخه 1.3.141).

    اگر template_name داده شود (مثلاً hasan)، سرویس/پروفایل و آدرس‌های سکرت
    قالب از همان سکرت موجود روی سرور کپی می‌شود؛ فقط نام/رمز جدید است.
    رمز «-» یا خالی یعنی رمز = نام کاربری (الگوی hasan/hasan در PPP Secrets).
    برمی‌گرداند: {name, password, service, profile, server_id, server_name, template}
    """
    _name = str(name or "").strip()
    if not _name or any(ch.isspace() for ch in _name):
        raise ValueError("نام کاربری سکرت PPP باید بدون فاصله و غیرخالی باشد")
    _pw = str(password or "").strip()
    if _pw in ("", "-"):
        _pw = _name
    with SessionLocal() as db:
        server = db.get(MikroTikServer, int(server_id))
        if not server or not server.is_active:
            raise ValueError("سرور یافت نشد یا غیرفعال است")
        _sid, _sname = server.id, server.name
    _svc = str(service or "any")
    _prof = str(profile or "default")
    _tpl: dict = {}
    if template_name:
        _tpl = um.get_ppp_secret(_sid, str(template_name)) or {}
        if _tpl:
            _svc = _tpl.get("service") or _svc
            _prof = _tpl.get("profile") or _prof
    try:
        um.create_ppp_secret(
            _sid, _name, _pw, _svc, _prof,
            caller_id=_tpl.get("caller_id", ""),
            local_address=_tpl.get("local_address", ""),
            remote_address=_tpl.get("remote_address", ""),
            comment=_tpl.get("comment", ""),
        )
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"ساخت سکرت PPP ناموفق بود: {e}") from e
    with SessionLocal() as db:
        db.add(AuditLog(
            actor_type="admin", actor_id=actor_id,
            action="ppp_secret_created_admin", entity="ppp_secret",
            entity_id=None,
            detail={"name": _name, "server_id": _sid, "service": _svc,
                    "profile": _prof, "template": template_name},
        ))
        db.commit()
    return {"name": _name, "password": _pw, "service": _svc, "profile": _prof,
            "server_id": _sid, "server_name": _sname, "template": template_name}


def add_extra_account(parent_id: int, user_id: int) -> dict:
    """افزودن اکانت اضافی برای همان محصول (تا سقف allowed_accounts)."""
    with SessionLocal() as db:
        parent = _owned_account(db, parent_id, user_id)
        product = db.get(Product, parent.product_id) if parent.product_id else None
        allowed = product.allowed_accounts if product else 1
        count = db.scalar(select(func.count(UserAccount.id)).where(
            UserAccount.user_id == user_id,
            UserAccount.product_id == parent.product_id,
            UserAccount.is_test.is_(False),
            UserAccount.status != "disabled")) or 0
        if count >= allowed:
            raise ValueError(
                f"سقف تعداد اکانت این بسته {allowed} است و نمی‌توانید اکانت اضافی بسازید")
        server = db.get(MikroTikServer, parent.server_id)
        if not product:
            raise MikroTikClientError("محصول این اکانت یافت نشد")
        username = gen_account_username(db, db.get(User, user_id), server.id)
        password = _gen_password()
        profile = um.ensure_profile_and_limitation(
            server.id, product.name, parent.volume_limit_bytes, _remaining_validity(parent))
        um.create_user(server.id, username, password, profile,
                       _BOT_CREATED_SHARED_USERS)
        acc = UserAccount(
            user_id=user_id, username=username,
            password_encrypted=encrypt(password), server_id=server.id,
            product_id=parent.product_id, status="active",
            expires_at=parent.expires_at,
            volume_limit_bytes=parent.volume_limit_bytes,
            concurrent_limit=_BOT_CREATED_SHARED_USERS,
            seller_id=parent.seller_id, referrer_id=parent.referrer_id,
            order_id=parent.order_id, is_extra=True)
        db.add(acc)
        db.flush()
        db.add(AuditLog(
            actor_type="user", actor_id=user_id, action="account_extra_created",
            entity="user_account", entity_id=acc.id,
            detail={"parent_id": parent_id, "username": username}))
        db.commit()
        db.refresh(acc)
        return _result(acc, server, password)


def delete_extra_account(account_id: int, user_id: int) -> dict:
    """حذف اکانت اضافی از میکروتیک (رکورد در DB برای حسابرسی disabled می‌شود)."""
    with SessionLocal() as db:
        acc = _owned_account(db, account_id, user_id)
        if not acc.is_extra:
            raise ValueError("فقط اکانت اضافی قابل حذف است؛ اکانت اصلی را نمی‌توان حذف کرد")
        um.delete_user(acc.server_id, acc.username)
        acc.status = "disabled"
        db.add(AuditLog(
            actor_type="user", actor_id=user_id, action="account_extra_deleted",
            entity="user_account", entity_id=acc.id,
            detail={"username": acc.username}))
        db.commit()
        return {"account_id": acc.id, "username": acc.username, "status": acc.status}


def transfer_account(account_id: int, new_server_id: int,
                     user_id: Optional[int] = None,
                     actor_id: Optional[int] = None) -> dict:
    """انتقال managed اکانت به سرور دیگر با همان نام کاربری و رمز.

    ابتدا روی سرور مقصد ساخته می‌شود؛ اگر ساخت ناموفق باشد اکانت قبلی دست‌نخورده می‌ماند.
    """
    with SessionLocal() as db:
        acc = _owned_account(db, account_id, user_id)
        old_server_id = acc.server_id
        if int(new_server_id) == old_server_id:
            raise ValueError("اکانت همین حالا روی این سرور است")
        new_server = db.get(MikroTikServer, int(new_server_id))
        if not new_server:
            raise MikroTikClientError("سرور مقصد یافت نشد")
        product = db.get(Product, acc.product_id) if acc.product_id else None
        password = decrypt(acc.password_encrypted) or _gen_password()
        prod_name = product.name if product else "vpn"
        profile = um.ensure_profile_and_limitation(
            new_server.id, prod_name, acc.volume_limit_bytes, _remaining_validity(acc))
        _pure_test = (getattr(acc, "is_test", False)
                      and getattr(acc, "product_id", None) is None)
        _target_shared = _TEST_SHARED_USERS if _pure_test else _BOT_CREATED_SHARED_USERS
        um.create_user(new_server.id, acc.username, password, profile, _target_shared,
                       comment=str(getattr(acc, "comment", "") or ""))
        try:
            um.delete_user(old_server_id, acc.username)
        except MikroTikClientError:
            pass
        acc.server_id = new_server.id
        acc.concurrent_limit = _target_shared
        if not _pure_test:
            acc.is_test = False
        acc.password_encrypted = encrypt(password)
        db.add(AuditLog(
            actor_type="admin" if actor_id else "user", actor_id=actor_id or user_id,
            action="account_transferred", entity="user_account", entity_id=acc.id,
            detail={"username": acc.username, "from_server": old_server_id,
                    "to_server": new_server.id}))
        db.commit()
        db.refresh(acc)
        return _result(acc, new_server, password)


def import_server_users(server_id: int, actor_id: Optional[int] = None) -> dict:
    """وارد کردن کاربران موجود MikroTik به DB به‌صورت بدون مالک (Claim بعدی)."""
    if hasattr(um, "fetch_existing_users"):
        raw, fetch_errors = um.fetch_existing_users(server_id)
    else:  # سازگاری با Mockهای قدیمی
        raw, fetch_errors = um.import_existing_users(server_id), []
    # محدودیت حجم یوزرهای UM از روی پروفایلشان (profile-limitation ← transfer-limit)
    volume_limits: dict[str, int] = {}
    expiries: dict[str, datetime] = {}
    starts: dict[str, datetime] = {}
    if any(isinstance(it, dict) and it.get("source") == "user-manager" for it in raw):
        try:
            volume_limits = um.get_all_volume_limits(server_id) or {}
        except Exception:  # noqa: BLE001 - نشد هم ایمپورت با سقف نامعلوم ادامه یابد
            volume_limits = {}
        try:
            expiries = um.get_all_expiries(server_id) or {}
        except Exception:  # noqa: BLE001 - نشد هم ایمپورت بدون تاریخ انقضا ادامه یابد
            expiries = {}
        try:
            starts = um.get_all_starts(server_id) or {}
        except Exception:  # noqa: BLE001 - نشد هم تاریخ شروع با پیش‌فرض دیتابیس می‌ماند
            starts = {}
    with SessionLocal() as db:
        existing = {u for (u,) in db.execute(
            select(UserAccount.username).where(UserAccount.server_id == server_id)).all()}
        seen: set[str] = set()
        imported = skipped = 0
        for item in raw:
            # librouteros نام‌های کاربری صرفاً عددی را به int تبدیل می‌کند؛ همیشه به str تبدیل کن
            _raw_name = item.get("username")
            name = "" if _raw_name is None else str(_raw_name).strip()
            if not name or name in seen or name in existing:
                skipped += 1
                continue
            seen.add(name)
            try:
                shared = int(item.get("shared_users") or 1)
            except (TypeError, ValueError):
                shared = 1
            _acc_kwargs = dict(
                user_id=None, username=name[:64], password_encrypted="",
                server_id=server_id, product_id=None,
                status="disabled" if item.get("disabled") else "active",
                concurrent_limit=max(1, shared),
                volume_limit_bytes=int(volume_limits.get(name) or 0),
                expires_at=expiries.get(name),
                volume_used_bytes=0, is_extra=False,
                is_imported=True,
                comment=str(item.get("comment") or "")[:1000])
            # شروع سرویس روی MikroTik = end-time پروفایل منهای validity آن (پیش‌فرض ۳۰ روز)؛
            # نه تاریخ ایمپورت در ربات. اگر از سرور نیامد، پیش‌فرض دیتابیس (اکنون) می‌ماند.
            _start = starts.get(name)
            if _start is not None:
                _acc_kwargs["created_at"] = _start
            db.add(UserAccount(**_acc_kwargs))
            imported += 1
        db.add(AuditLog(
            actor_type="admin" if actor_id else "system", actor_id=actor_id,
            action="users_imported", entity="mikrotik_server", entity_id=server_id,
            detail={"imported": imported, "skipped": skipped, "total": len(raw),
                    "errors": fetch_errors}))
        db.commit()
        return {"imported": imported, "skipped": skipped, "total": len(raw),
                "errors": fetch_errors}


def refresh_account_comment(account_id: int) -> dict:
    """همگام‌سازی کامنت یک اکانت با MikroTik (نسخه 1.3.151).

    کامنت MikroTik اولویت دارد و در ربات ذخیره می‌شود؛ اگر MikroTik کامنتی
    نداشت و در ربات کامنت ذخیره‌شده بود، همان روی MikroTik اضافه می‌شود.
    برمی‌گرداند: {"account_id", "comment", "source": mikrotik|bot|unreachable}
    """
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        if not acc:
            raise ValueError("اکانت یافت نشد")
        _sid, _uname = int(acc.server_id), str(acc.username)
        _db_comment = str(getattr(acc, "comment", "") or "")
    try:
        _mt = um.get_user_comment(_sid, _uname)
    except Exception:  # noqa: BLE001 — سرور در دسترس نبود؛ مقدار ربات می‌ماند
        return {"account_id": int(account_id), "comment": _db_comment,
                "source": "bot" if _db_comment else "unreachable"}
    if _mt:
        if _mt != _db_comment:
            with SessionLocal() as db:
                _a = db.get(UserAccount, int(account_id))
                if _a:
                    _a.comment = _mt
                    db.commit()
        return {"account_id": int(account_id), "comment": _mt, "source": "mikrotik"}
    if _db_comment and _mt is not None:
        try:
            um.set_user_comment(_sid, _uname, _db_comment)
        except Exception:  # noqa: BLE001 — در سینک دوره‌ای دوباره تلاش می‌شود
            pass
        return {"account_id": int(account_id), "comment": _db_comment, "source": "bot"}
    return {"account_id": int(account_id), "comment": _db_comment,
            "source": "bot" if _db_comment else "none"}


def set_account_comment_for_admin(account_id: int, comment: str) -> dict:
    """ثبت کامنت مدیر روی اکانت (نسخه 1.3.151؛ دیتابیس‌محور از نسخه 1.3.179).

    کامنت در ربات ذخیره و (اگر متن خالی نباشد) همان لحظه روی MikroTik هم
    نوشته می‌شود؛ خواندن لحظه‌ای کامنت از سرور حذف شده چون کامنت‌ها در سینک
    روزانه ساعت ۲۴ با سرور همگام می‌شوند و نمایش‌ها از دیتابیس‌اند.
    «-» یعنی پاک‌کردن کامنت ربات. برمی‌گرداند: {"comment", "source",
    "pushed", "reachable"}.
    """
    _text = str(comment or "").strip()
    if _text == "-":
        _text = ""
    _text = _text[:1000]
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        if not acc:
            raise ValueError("اکانت یافت نشد")
        _sid, _uname = int(acc.server_id), str(acc.username)
        acc.comment = _text
        db.commit()
    _pushed = False
    _reachable = False
    if _text:
        try:
            _pushed = bool(um.set_user_comment(_sid, _uname, _text))
            _reachable = _pushed
        except Exception:  # noqa: BLE001 — در سینک روزانه دوباره تلاش می‌شود
            _pushed = False
    return {"account_id": int(account_id), "comment": _text, "source": "bot",
            "pushed": _pushed, "reachable": _reachable}


def set_server_user_comment_for_admin(server_id: int, username: str, comment: str) -> dict:
    """ثبت کامنت مستقیم روی کاربر MikroTik از فهرست کاربران (نسخه 1.3.153؛ دیتابیس‌محور از 1.3.179).

    اکانت ربات لازم نیست؛ اگر برای این کاربر اکانت ربات بود، کامنت در ربات هم
    ذخیره می‌شود و در هر حال همان لحظه روی MikroTik نوشته می‌شود (حتی پاک‌کردن
    با «-»). خواندن لحظه‌ای کامنت از سرور حذف شده؛ همگام‌سازی کامنت‌های موجود
    در سینک روزانه ساعت ۲۴ انجام می‌شود.
    برمی‌گرداند: {"server_id", "username", "account_id" (یا None), "comment",
    "source", "pushed", "reachable"}.
    """
    _raw = str(comment or "").strip()
    _clear = _raw == "-"
    _text = "" if _clear else _raw[:1000]
    _sid, _uname = int(server_id), str(username or "").strip()
    _acc_id = None
    with SessionLocal() as db:
        _acc = (db.query(UserAccount)
                .filter(UserAccount.server_id == _sid,
                        func.lower(UserAccount.username) == _uname.lower())
                .order_by(UserAccount.id)
                .first())
        if _acc:
            _acc_id = int(_acc.id)
            _acc.comment = _text
            db.commit()
    _pushed = False
    _reachable = False
    try:
        _pushed = bool(um.set_user_comment(_sid, _uname, _text))
        _reachable = _pushed
    except Exception:  # noqa: BLE001 — در سینک روزانه دوباره تلاش می‌شود
        _pushed = False
    return {"server_id": _sid, "username": _uname, "account_id": _acc_id,
            "comment": _text, "source": "bot", "pushed": _pushed,
            "reachable": _reachable}


def refresh_account_expiry_from_server(account_id: int) -> Optional[datetime]:
    """خواندن تاریخ انقضای اکانت از user-profile روی MikroTik و ذخیره در دیتابیس.

    برای اکانت‌های ایمپورت‌شده قدیمی که expires_at خالی دارند؛ تاریخ میلادی سرور
    به UTC تبدیل و ذخیره می‌شود تا در پنل به شمسی نمایش داده شود. تاریخ شروع هم
    از سرور اصلاح می‌شود (= end-time منهای validity پروفایل، پیش‌فرض ۳۰ روز).
    """
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        if not acc:
            return None
        server = db.get(MikroTikServer, acc.server_id)
        if not server:
            return None
        _exp = um.get_user_expiry(server.id, acc.username)
        if _exp is not None:
            acc.expires_at = _exp
            try:
                _start = um.get_user_start(server.id, acc.username)
            except Exception:  # noqa: BLE001 - شروع نامعلوم؛ انقضای خوانده‌شده ذخیره می‌شود
                _start = None
            if _start is not None:
                acc.created_at = _start
            db.commit()
        return _exp


def generate_claim_code(account_id: int, actor_id: Optional[int] = None) -> str:
    """ساخت کد ثبت مالکیت برای یک اکانت واردشده (کد فقط به مدیر نمایش داده می‌شود)."""
    code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
    with SessionLocal() as db:
        acc = _owned_account(db, account_id)
        acc.claim_code = code
        db.add(AuditLog(
            actor_type="admin" if actor_id else "system", actor_id=actor_id,
            action="account_claim_code_generated", entity="user_account",
            entity_id=acc.id, detail={"username": acc.username}))
        db.commit()
        return code


def claim_account(user_id: int, username: str, code: str,
                  server_id: Optional[int] = None) -> dict:
    """ثبت مالکیت اکانت قدیمی با نام کاربری + کد یک‌بارمصرف مدیر."""
    q = select(UserAccount).where(
        UserAccount.user_id.is_(None),
        UserAccount.username == username.strip(),
        UserAccount.claim_code == code.strip().upper())
    if server_id:
        q = q.where(UserAccount.server_id == int(server_id))
    with SessionLocal() as db:
        acc = db.scalar(q)
        if not acc:
            raise ValueError("نام کاربری یا کد ثبت مالکیت نامعتبر است")
        acc.user_id = user_id
        acc.is_imported = True
        acc.claim_code = None
        db.add(AuditLog(
            actor_type="user", actor_id=user_id, action="account_claimed",
            entity="user_account", entity_id=acc.id,
            detail={"username": acc.username, "server_id": acc.server_id}))
        db.commit()
        return {"account_id": acc.id, "username": acc.username,
                "server_id": acc.server_id}


def claim_unclaimed_account(user_id: int, account_id: int) -> dict:
    """ثبت اکانتی که کاربر با جستجوی نام کاربری پیدا کرده، برای همان کاربر.

    هر اکانتی که از مسیر جستجو ثبت شود (چه ایمپورت‌شده بدون مالک از MikroTik، چه
    اکانت ساخته‌شده قبلی ربات که به حساب تلگرام دیگری بوده) تا انجام ۲ تمدید موفق
    از زمان ثبت، کانفیگ و یوزر/پسورد تحویل نمی‌گیرد و فقط امکان تمدید فعال است؛
    شمارنده تمدید در لحظه ثبت صفر می‌شود.
    """
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        if not acc:
            raise ValueError("این اکانت یافت نشد")
        if acc.user_id == user_id:
            raise ValueError("این اکانت قبلاً به حساب شما ثبت شده است")
        _prev_owner = acc.user_id
        acc.user_id = user_id
        acc.search_claimed = True
        acc.renewals_count = 0
        if _prev_owner is None:
            acc.is_imported = True
        acc.claim_code = None
        db.add(AuditLog(
            actor_type="user", actor_id=user_id, action="account_claimed",
            entity="user_account", entity_id=acc.id,
            detail={"username": acc.username, "server_id": acc.server_id,
                    "via": "search", "previous_user_id": _prev_owner}))
        db.commit()
        return {"account_id": acc.id, "username": acc.username, "server_id": acc.server_id}


def _identity_request_dict(db, req: IdentityVerificationRequest) -> dict:
    acc = db.get(UserAccount, req.account_id)
    owner = db.get(User, req.user_id) if req.user_id else None
    support_tg = None
    if req.requested_to_admin_id:
        _sa = db.get(Admin, req.requested_to_admin_id)
        support_tg = _sa.telegram_id if _sa else None
    return {
        "id": req.id, "account_id": req.account_id,
        "username": acc.username if acc else "",
        "user_id": req.user_id,
        "owner_telegram_id": owner.telegram_id if owner else None,
        "requested_to_admin_id": req.requested_to_admin_id,
        "support_admin_telegram_id": support_tg, "status": req.status,
    }


def create_identity_request(account_id: int, user_id: int) -> tuple[dict, bool]:
    """ثبت درخواست تأیید هویت برای اکانت قفل‌شده؛ (درخواست، تازه‌بودن) برمی‌گرداند."""
    with SessionLocal() as db:
        acc = _owned_account(db, int(account_id), int(user_id))
        locked = ((getattr(acc, "is_imported", False)
                   or getattr(acc, "search_claimed", False))
                  and int(acc.renewals_count or 0) < 2
                  and not getattr(acc, "identity_verified", False))
        if not locked:
            raise ValueError("کانفیگ و رمز این اکانت قفل نیست و نیازی به تأیید هویت ندارد")
        existing = db.scalar(
            select(IdentityVerificationRequest)
            .where(IdentityVerificationRequest.account_id == acc.id,
                   IdentityVerificationRequest.status == "pending")
            .order_by(IdentityVerificationRequest.id.desc()))
        if existing:
            return _identity_request_dict(db, existing), False
        owner = db.get(User, acc.user_id)
        from app.services.admin_service import _resolve_support_admin_id
        support_id = _resolve_support_admin_id(db, owner) if owner else None
        req = IdentityVerificationRequest(
            account_id=acc.id, user_id=acc.user_id,
            requested_to_admin_id=support_id, status="pending")
        db.add(req)
        db.flush()
        db.add(AuditLog(
            actor_type="user", actor_id=user_id,
            action="identity_verification_requested",
            entity="user_account", entity_id=acc.id,
            detail={"request_id": req.id, "requested_to_admin_id": support_id}))
        db.commit()
        db.refresh(req)
        return _identity_request_dict(db, req), True


def get_pending_identity_request(account_id: int) -> Optional[dict]:
    with SessionLocal() as db:
        req = db.scalar(
            select(IdentityVerificationRequest)
            .where(IdentityVerificationRequest.account_id == int(account_id),
                   IdentityVerificationRequest.status == "pending")
            .order_by(IdentityVerificationRequest.id.desc()))
        return _identity_request_dict(db, req) if req else None


def list_pending_identity_requests(limit: int = 50) -> list[dict]:
    with SessionLocal() as db:
        rows = (db.query(IdentityVerificationRequest)
                .filter(IdentityVerificationRequest.status == "pending")
                .order_by(IdentityVerificationRequest.id.desc()).limit(limit).all())
        return [_identity_request_dict(db, r) for r in rows]


def review_identity_request(request_id: int, reviewer_tg: int,
                            approve: bool = True) -> dict:
    """بررسی درخواست تأیید هویت توسط پشتیبان اکانت یا مدیر اصلی.

    با تأیید: قفل کانفیگ/رمز باز می‌شود و اگر رمز ذخیره‌شده نبود (اکانت
    ایمپورت‌شده) رمز تازه روی MikroTik تنظیم و ذخیره می‌گردد تا تحویل داده شود.
    خروجی شامل result آماده تحویل (مثل _result) برای حالت تأیید است.
    """
    reviewer_tg = int(reviewer_tg)
    with SessionLocal() as db:
        req = db.get(IdentityVerificationRequest, int(request_id))
        if not req:
            raise ValueError("درخواست تأیید هویت یافت نشد")
        acc = db.get(UserAccount, req.account_id)
        owner = db.get(User, req.user_id) if req.user_id else None
        if req.status != "pending":
            return {"status": req.status, "already": True,
                    "username": acc.username if acc else "",
                    "user_telegram_id": owner.telegram_id if owner else None,
                    "result": None}
        reviewer_admin = db.scalar(select(Admin).where(
            Admin.telegram_id == reviewer_tg))
        is_super = (reviewer_tg in [int(x) for x in settings.super_admin_ids]
                    or bool(reviewer_admin and reviewer_admin.is_super
                            and reviewer_admin.is_active))
        support_tg = None
        _sup_ids = [req.requested_to_admin_id,
                    owner.support_admin_id if owner else None]
        for _sid in _sup_ids:
            if _sid:
                _sa = db.get(Admin, _sid)
                if _sa:
                    support_tg = _sa.telegram_id
                    break
        if not (is_super or reviewer_tg == support_tg):
            raise PermissionError("شما مجاز به بررسی این درخواست نیستید")
        req.status = "approved" if approve else "rejected"
        req.reviewed_by_tg = reviewer_tg
        req.reviewed_at = _now()
        result = None
        if approve:
            server = db.get(MikroTikServer, acc.server_id)
            password = decrypt(acc.password_encrypted) if acc.password_encrypted else None
            if not password:
                # رمز فعلی اول از خود سرور خوانده می‌شود تا رمز کاربر عوض نشود (نسخه 1.3.127)؛
                # فقط اگر سرور رمز را برنگرداند، مدیر هنگام تأیید هویت رمز تازه ست می‌کند.
                password = _server_password(server.id, acc.username)
            if not password:
                password = _gen_password()
                um.set_user_password(server.id, acc.username, password)
            acc.password_encrypted = encrypt(password)
            acc.identity_verified = True
            result = _result(acc, server, password)
        db.add(AuditLog(
            actor_type="admin",
            actor_id=reviewer_admin.id if reviewer_admin else None,
            action="identity_verification_approved" if approve
            else "identity_verification_rejected",
            entity="user_account", entity_id=acc.id,
            detail={"request_id": req.id, "username": acc.username}))
        db.commit()
        return {"status": req.status, "already": False,
                "username": acc.username,
                "user_telegram_id": owner.telegram_id if owner else None,
                "result": result}


def account_config_result(account_id: int, user_id: int) -> dict:
    """نتیجه کانفیگ اکانت متعلق به کاربر (برای ارسال مجدد فایل .ovpn)."""
    with SessionLocal() as db:
        acc = _owned_account(db, account_id, user_id)
        server = db.get(MikroTikServer, acc.server_id)
        if not acc.password_encrypted:
            raise ValueError(
                "رمز این اکانت در سیستم موجود نیست (اکانت قدیمی واردشده است)؛ "
                "با همان رمز قبلی خود وارد شوید یا از مدیر رمز جدید بخواهید")
        return _result(acc, server, decrypt(acc.password_encrypted))


def admin_account_config_result(account_id: int) -> dict:
    """نتیجه کانفیگ اکانت برای پنل مدیریت (caller باید scope/مجوز مدیر را چک کرده باشد)."""
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        if not acc:
            raise ValueError("اکانت یافت نشد")
        server = db.get(MikroTikServer, acc.server_id)
        if not acc.password_encrypted:
            raise ValueError("رمز این اکانت در سیستم ذخیره نشده است؛ کانفیگ بدون رمز قابل ساخت نیست.")
        try:
            password = decrypt(acc.password_encrypted)
        except Exception:  # noqa: BLE001
            raise ValueError("رمز ذخیره‌شده این اکانت قابل خواندن نیست؛ کانفیگ قابل ساخت نیست.") from None
        return _result(acc, server, password)


def fetch_account_password_for_admin(account_id: int, actor_tg: int) -> dict:
    """خواندن رمز فعلی اکانت از MikroTik و ذخیره رمزنگاری‌شده آن (رمز سرور تغییر نمی‌کند).

    برای اکانت‌های ایمپورت‌شده رمز در سیستم ذخیره نیست؛ رمز فعلی از User Manager
    (و در نبود آن از PPP Secret) خوانده و برای نمایش در پنل مدیریت و ساخت کانفیگ
    ذخیره می‌شود. اگر سرور رمز را برنگرداند، ValueError داده می‌شود و هیچ تغییری
    روی سرور یا دیتابیس انجام نمی‌شود. خروجی: _result آماده تحویل کانفیگ.
    (caller باید مجوز مدیر اصلی و اسکوپ را چک کرده باشد.)
    """
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(account_id))
        if not acc:
            raise ValueError("اکانت یافت نشد")
        server = db.get(MikroTikServer, acc.server_id)
        if not server:
            raise ValueError("سرور اکانت یافت نشد")
        existing = None
        if acc.password_encrypted:
            try:
                existing = decrypt(acc.password_encrypted)
            except Exception:  # noqa: BLE001
                existing = None
        if existing:
            return _result(acc, server, existing)
        password = um.get_user_password(server.id, acc.username)
        if not password:
            raise ValueError("رمز این اکانت از MikroTik خوانده نشد؛ سرور (User Manager/PPP Secret) "
                             "رمز این کاربر را برنمی‌گرداند. رمز سرور تغییر نکرد.")
        acc.password_encrypted = encrypt(password)
        _actor = db.scalar(select(Admin).where(Admin.telegram_id == int(actor_tg)))
        db.add(AuditLog(actor_type="admin", actor_id=_actor.id if _actor else None,
                        action="account_password_fetched_from_server", entity="user_account",
                        entity_id=acc.id, detail={"username": acc.username}))
        db.commit()
        return _result(acc, server, password)
