"""توابع مشترک هندلرهای ربات: کاربر جاری، دسترسی‌ها، حالت تعمیرات، متن‌های پویا، کانفیگ.

این ماژول بین user_handlers و admin_handlers مشترک است تا import چرخه‌ای رخ ندهد.
"""
from __future__ import annotations
import html as _html
import json
import logging
import random
import re
import string
from datetime import datetime, timedelta, timezone
from typing import Optional

try:
    from zoneinfo import ZoneInfo
except Exception:  # noqa: BLE001 - پایتون‌های خیلی قدیمی
    ZoneInfo = None  # type: ignore[assignment]

from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest

from app.config import settings
from app.database import SessionLocal
from app.models import (Admin, BotButton, BotMessage, MikroTikServer, Seller,
                          SystemSetting, TestAccountConfig, User, UserAccount)
from app.bot import i18n as texts
from app.bot.keyboards import dynamic_menu, main_menu, result_nav

DATA_DIR = settings.data_dir

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# کوئری‌های کمکی
# ---------------------------------------------------------------------------
def stmt_user(tg_id: int):
    return select(User).where(User.telegram_id == tg_id)


def stmt_admin(tg_id: int):
    return select(Admin).where(Admin.telegram_id == tg_id,
                               Admin.is_active.is_(True))


def stmt_seller(tg_id: int):
    return select(Seller).where(Seller.telegram_id == tg_id,
                                Seller.status == "active")


def get_or_create_user(update: Update) -> User:
    tg = update.effective_user
    with SessionLocal() as db:
        user = db.scalar(stmt_user(tg.id))
        if not user:
            referrer_id = None
            args = update.message and update.message.text.split()
            if args and len(args) > 1 and args[1].startswith("ref="):
                try:
                    ref_tg = int(args[1][4:])
                    ref = db.scalar(stmt_user(ref_tg))
                    if ref and ref.telegram_id != tg.id:
                        referrer_id = ref.id
                except ValueError:
                    pass
            user = User(
                telegram_id=tg.id, first_name=tg.first_name,
                last_name=tg.last_name, username=tg.username,
                referrer_id=referrer_id,
                referral_prompted=referrer_id is not None)
            db.add(user)
            db.commit()
            db.refresh(user)
        db.expunge(user)
        return user


def user_id_by_tg(tg_id: int) -> Optional[int]:
    with SessionLocal() as db:
        return db.scalar(select(User.id).where(User.telegram_id == tg_id))


def get_admin_row(tg_id: int) -> Optional[Admin]:
    with SessionLocal() as db:
        a = db.scalar(stmt_admin(tg_id))
        if a:
            db.expunge(a)
        return a


def is_admin(tg_id: int) -> bool:
    return get_admin_row(tg_id) is not None


def is_main_admin(tg_id: int) -> bool:
    """مدیر اصلی: در SUPER_ADMIN_IDS یا رکورد Admin فعال با is_super."""
    if tg_id is None:
        return False
    try:
        tg_id = int(tg_id)
    except (TypeError, ValueError):
        return False
    if tg_id in [int(x) for x in (settings.super_admin_ids or [])]:
        return True
    a = get_admin_row(tg_id)
    return bool(a and a.is_super)


def get_seller_row(tg_id: int) -> Optional[Seller]:
    with SessionLocal() as db:
        s = db.scalar(stmt_seller(tg_id))
        if s:
            db.expunge(s)
        return s


def has_perm(tg_id: int, perm: str) -> bool:
    """مدیر اصلی همه دسترسی‌ها را دارد؛ مدیر واسط فقط دسترسی‌های ثبت‌شده‌اش."""
    a = get_admin_row(tg_id)
    if not a:
        return False
    if a.is_super:
        return True
    perms = a.permissions or []
    return "*" in perms or perm in perms


def gen_username() -> str:
    return "vpn" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))


def gen_password() -> str:
    return "".join(random.choices(string.ascii_letters + string.digits, k=16))


# ---------------------------------------------------------------------------
# قالب‌بندی
# ---------------------------------------------------------------------------
def aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# همه تاریخ/ساعت‌های نمایشی ربات به وقت ایران (Asia/Tehran) نشان داده می‌شوند.
# اگر tzdata روی سرور نبود، اختلاف ثابت فعلی ایران (+03:30) استفاده می‌شود.
try:
    _DISPLAY_TZ = ZoneInfo("Asia/Tehran") if ZoneInfo is not None else None
except Exception:  # noqa: BLE001
    _DISPLAY_TZ = None
if _DISPLAY_TZ is None:
    _DISPLAY_TZ = timezone(timedelta(hours=3, minutes=30), name="Asia/Tehran")


def _to_display_dt(dt) -> Optional[datetime]:
    """تبدیل datetime ذخیره‌شده (UTC) به وقت ایران برای نمایش."""
    dt = aware(dt) if dt else None
    return dt.astimezone(_DISPLAY_TZ) if dt else None


# --- تبدیل تاریخ میلادی به هجری شمسی ---
# _NOWRUZ_ORDINALS: شماره روز میلادی (toordinal) فروردینِ یک هر سال شمسی از ۱۳۰۰ تا ۱۵۰۰؛
# خارج از این بازه طول سال با قاعده چرخه ۳۳ساله برآورد می‌شود.
_JALALI_EPOCH_YEAR = 1300
_NOWRUZ_ORDINALS = (
    701345, 701711, 702076, 702441, 702806, 703172, 703537, 703902,
    704267, 704632, 704998, 705363, 705728, 706093, 706459, 706824,
    707189, 707554, 707920, 708285, 708650, 709015, 709381, 709746,
    710111, 710476, 710842, 711207, 711572, 711937, 712303, 712668,
    713033, 713398, 713764, 714129, 714494, 714859, 715225, 715590,
    715955, 716320, 716685, 717051, 717416, 717781, 718146, 718512,
    718877, 719242, 719607, 719973, 720338, 720703, 721068, 721434,
    721799, 722164, 722529, 722895, 723260, 723625, 723990, 724356,
    724721, 725086, 725451, 725817, 726182, 726547, 726912, 727278,
    727643, 728008, 728373, 728738, 729104, 729469, 729834, 730199,
    730565, 730930, 731295, 731660, 732026, 732391, 732756, 733121,
    733487, 733852, 734217, 734582, 734948, 735313, 735678, 736043,
    736409, 736774, 737139, 737504, 737870, 738235, 738600, 738965,
    739331, 739696, 740061, 740426, 740791, 741157, 741522, 741887,
    742252, 742618, 742983, 743348, 743713, 744079, 744444, 744809,
    745174, 745540, 745905, 746270, 746635, 747001, 747366, 747731,
    748096, 748462, 748827, 749192, 749557, 749923, 750288, 750653,
    751018, 751384, 751749, 752114, 752479, 752844, 753210, 753575,
    753940, 754305, 754671, 755036, 755401, 755766, 756132, 756497,
    756862, 757227, 757593, 757958, 758323, 758688, 759054, 759419,
    759784, 760149, 760515, 760880, 761245, 761610, 761976, 762341,
    762706, 763071, 763437, 763802, 764167, 764532, 764897, 765263,
    765628, 765993, 766358, 766724, 767089, 767454, 767819, 768185,
    768550, 768915, 769280, 769646, 770011, 770376, 770741, 771107,
    771472, 771837, 772202, 772568, 772933, 773298, 773663, 774029,
    774394,
)
_JALALI_MONTHS = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
                  "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")


def _jalali_year_len(jy: int) -> int:
    idx = jy - _JALALI_EPOCH_YEAR
    if 0 <= idx < len(_NOWRUZ_ORDINALS) - 1:
        return _NOWRUZ_ORDINALS[idx + 1] - _NOWRUZ_ORDINALS[idx]
    if idx == len(_NOWRUZ_ORDINALS) - 1:
        return 365
    return 366 if (jy % 33) in (1, 5, 9, 13, 17, 22, 26, 30) else 365


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """تبدیل تاریخ میلادی (سال، ماه، روز) به هجری شمسی."""
    ordinal = datetime(gy, gm, gd).toordinal()
    jy = _JALALI_EPOCH_YEAR
    start = _NOWRUZ_ORDINALS[0]
    if ordinal < start:
        while ordinal < start:
            jy -= 1
            start -= _jalali_year_len(jy)
    else:
        while ordinal >= start + _jalali_year_len(jy):
            start += _jalali_year_len(jy)
            jy += 1
    k = ordinal - start
    if k < 186:
        return jy, 1 + k // 31, k % 31 + 1
    k -= 186
    return jy, 7 + k // 30, k % 30 + 1


def jalali_today_text(dt=None) -> str:
    """تاریخ و ساعت امروز به وقت ایران، مثل «4 دی 1405، ساعت 12:00:15 (به وقت ایران)»."""
    local = _to_display_dt(dt) or datetime.now(_DISPLAY_TZ)
    jy, jm, jd = gregorian_to_jalali(local.year, local.month, local.day)
    return (f"{jd} {_JALALI_MONTHS[jm - 1]} {jy}، ساعت "
            f"{local:%H:%M:%S} (به وقت ایران)")


def fmt_dt(dt, date_only: bool = False, with_seconds: bool = True) -> str:
    """قالب‌بندی تاریخ به هجری شمسی و ساعت به وقت ایران، مثل 1405/10/04 12:00:15.

    پیش‌فرض نمایش، تاریخ + ساعت تا ثانیه است؛ با date_only=True فقط تاریخ برمی‌گردد.
    """
    local = _to_display_dt(dt)
    if not local:
        return "—"
    jy, jm, jd = gregorian_to_jalali(local.year, local.month, local.day)
    out = f"{jy:04d}/{jm:02d}/{jd:02d}"
    if not date_only:
        out += local.strftime(" %H:%M")
        if with_seconds:
            out += local.strftime(":%S")
    return out


def toman(n) -> str:
    """نمایش مبلغ داخلی (ریال) به تومان (نسخه 1.3.131)."""
    v = int(n or 0)
    t = v / 10
    return f"{int(t):,} تومان" if t == int(t) else f"{t:,.1f} تومان"


def rial(n) -> str:
    """نام قدیمی تابع نمایش مبلغ؛ از این نسخه مبالغ در ربات به تومان نشان داده می‌شوند."""
    return toman(n)


def fmt_duration_days(days) -> str:
    """برچسب مدت بر حسب روز ذخیره‌شده با قاعدهٔ هر ماه = ۳۰ روز (نسخه 1.3.145).

    ۳۰ روز ← «1 ماه»، ۹۰ روز ← «3 ماه»، ۴۵ روز ← «1 ماه و 15 روز»؛
    مدت‌های زیر یک ماه همان روز می‌مانند.
    """
    try:
        d = int(days or 0)
    except (TypeError, ValueError):
        d = 0
    if d <= 0:
        return "0 روز"
    if d % 30 == 0:
        return f"{d // 30} ماه"
    if d > 30:
        return f"{d // 30} ماه و {d % 30} روز"
    return f"{d} روز"


def fmt_duration_days_e(days) -> str:
    """فرم صفتی مدت (…روزه/…ماهه) برای «ثبت شده (X)»؛ مثل fmt_duration_days."""
    try:
        d = int(days or 0)
    except (TypeError, ValueError):
        d = 0
    if d <= 0:
        return "0 روزه"
    if d % 30 == 0:
        return f"{d // 30} ماهه"
    if d > 30:
        return f"{d // 30} ماه و {d % 30} روزه"
    return f"{d} روزه"


def product_display_name(p) -> str:
    """نام نمایشی محصول: اسم مدت/حجم با فرم ماهانهٔ یکدست، وگرنه اسم ذخیره‌شده."""
    name = str(getattr(p, "name", "") or "")
    try:
        from app.services.admin_service import canonical_product_name
        return canonical_product_name(
            name, getattr(p, "duration_days", None),
            getattr(p, "volume_bytes", None)) or name
    except Exception:  # noqa: BLE001 — نمایش اسم ذخیره‌شده همیشه امن است
        return name


def fmt_bytes(n, zero_label: str = "نامحدود") -> str:
    n = int(n or 0)
    if n == 0:
        return zero_label
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n = n / 1024
    return f"{n:.1f} PB"


STATUS_FA = {
    "active": "فعال", "expired": "منقضی‌شده", "disabled": "غیرفعال",
    "suspended": "تعلیق موقت", "blocked": "مسدود",
    # وضعیت‌های سفارش (برای نمایش فارسی در همه‌جا)
    "pending": "در انتظار پرداخت", "awaiting_receipt": "در انتظار رسید",
    "reviewing": "در حال بررسی", "paid": "پرداخت‌شده",
    "rejected": "ردشده", "canceled": "لغوشده",
}

PAYMENT_METHOD_FA = {
    "wallet": "کیف پول", "card": "کارت‌به‌کارت",
}


def status_fa(s: str) -> str:
    return STATUS_FA.get(s, s or "—")


def method_fa(m: str) -> str:
    return PAYMENT_METHOD_FA.get(m, m or "—")


# ---------------------------------------------------------------------------
# تنظیمات / متن‌های پویا / حالت تعمیرات
# ---------------------------------------------------------------------------
def get_setting_value(key: str, default: str = "") -> str:
    # از کش تنظیمات admin_service (نسخه 1.3.107)
    from app.services.admin_service import get_setting
    v = get_setting(key, None)
    return v if v else default


def get_text(key: str, fallback: str) -> str:
    # از کش متن‌های نمایشی admin_service (نسخه 1.3.107)
    from app.services.admin_service import get_message_text
    v = get_message_text(key)
    return v if v else fallback


def is_maintenance() -> bool:
    return get_setting_value("maintenance_mode", "false") == "true"


def maintenance_text() -> str:
    return get_text(
        "maintenance",
        "🔧 سامانه در حال تعمیرات است و خرید/تمدید موقتاً غیرفعال می‌باشد.\n"
        "لطفاً کمی بعد دوباره تلاش کنید.")


def welcome_text(first_name: Optional[str] = None) -> str:
    t = get_text("welcome", texts.WELCOME)
    if first_name and "{name}" in t:
        t = t.replace("{name}", first_name)
    return t


def help_text() -> str:
    return get_text("help", texts.HELP_TITLE + "\n\n" + texts.HELP_TEXT)


def _remaining_time_label(expires_at) -> str:
    """برچسب مدت باقی‌مانده اکانت: روز (و ساعت)، یا نامحدود/منقضی‌شده."""
    exp = aware(expires_at)
    if not exp:
        return "نامحدود"
    delta = exp - datetime.now(timezone.utc)
    if delta.total_seconds() <= 0:
        return "منقضی شده (0 روز)"
    days = delta.days
    hours = delta.seconds // 3600
    if days > 0:
        return fmt_duration_days(days) + (f" و {hours} ساعت" if hours else "")
    if hours > 0:
        return f"{hours} ساعت"
    return "کمتر از یک ساعت"



def remaining_days(expires_at) -> Optional[int]:
    """تعداد روزهای باقی‌مانده تا انقضا (گردبه‌بالا)؛ None یعنی بدون انقضا (نامحدود)."""
    exp = aware(expires_at)
    if not exp:
        return None
    _secs = (exp - datetime.now(timezone.utc)).total_seconds()
    if _secs <= 0:
        return 0
    _full = int(_secs // 86400)
    return _full + (1 if _secs % 86400 else 0)


def user_accounts_summary(tg_id: int) -> str:
    """خلاصه مصرف اکانت‌های کاربر برای صفحه اول ربات.

    دانلود و آپلود هر اکانت جدا نمایش داده می‌شود و مجموعشان هم دستی جمع زده می‌شود؛
    حجم باقی‌مانده و مدت باقی‌مانده (روز) هر اکانت هم کنارش می‌آید. اکانت‌های
    غیرفعال/حذف‌شده (disabled) نمایش داده نمی‌شوند. اگر کاربر اکانتی نداشته باشد رشته خالی برمی‌گردد.
    """
    with SessionLocal() as db:
        uid = db.scalar(select(User.id).where(User.telegram_id == int(tg_id)))
        if not uid:
            return ""
        accounts = (db.query(UserAccount)
                    .filter(UserAccount.user_id == uid,
                            UserAccount.status != "disabled")
                    .order_by(UserAccount.id).all())
        if not accounts:
            return ""
        shown = accounts[:10]
        hidden = len(accounts) - len(shown)
        blocks = []
        for a in shown:
            dl = int(a.download_used_bytes or 0)
            ul = int(a.upload_used_bytes or 0)
            total = dl + ul  # مجموع دستی دانلود + آپلود
            if total == 0 and int(a.volume_used_bytes or 0):
                # اکانت قدیمی قبل از ذخیره مصرف جدا: مجموع از فیلد کل برداشته می‌شود
                total = int(a.volume_used_bytes or 0)
            limit = int(a.volume_limit_bytes or 0)
            kind = " (تست)" if a.is_test else (" (اضافی)" if a.is_extra else "")
            lines = [
                f"👤 {a.username}{kind} — {status_fa(a.status)}",
                f"⬇️ دانلود: {fmt_bytes(dl, '0 B')}",
                f"⬆️ آپلود: {fmt_bytes(ul, '0 B')}",
                f"📊 مجموع (دانلود+آپلود): {fmt_bytes(total, '0 B')}"
                + (f" از {fmt_bytes(limit)}" if limit else " (حجم نامحدود)"),
            ]
            if limit:
                lines.append(f"📦 حجم باقی‌مانده: {fmt_bytes(max(limit - total, 0), '0 B')}")
            lines.append(f"⏳ مدت باقی‌مانده: {_remaining_time_label(a.expires_at)}")
            blocks.append("\n".join(lines))
        text = "📊 وضعیت مصرف اکانت‌های شما:\n\n" + "\n\n".join(blocks)
        if hidden:
            text += f"\n\n… و {hidden} اکانت دیگر در بخش «👤 اکانت‌های من»"
        return text


def referral_enabled() -> bool:
    return get_setting_value("referral_enabled", "true") != "false"


def card_number_value() -> str:
    return get_setting_value("card_number", settings.card_number) or ""


def resolve_payment_card(tg_id: Optional[int] = None) -> dict:
    """کارت پرداخت قابل نمایش برای کاربر (نسخه 1.3.94).

    اگر پشتیبان فروش کاربر کارت اختصاصی ثبت کرده باشد همان کارت برمی‌گردد؛
    در غیر این صورت کارت سراسری مدیر اصلی (تنظیمات یا .env). بدون tg_id یا
    در صورت خطا، کارت سراسری برگردانده می‌شود (سازگار با رفتار قبلی).
    """
    if tg_id is not None:
        try:
            from app.services import admin_service as _asvc
            uid = user_id_by_tg(tg_id)
            if uid:
                card = _asvc.payment_card_for_user(uid)
                if card and card.get("number"):
                    return card
        except Exception:  # noqa: BLE001 — نمایش کارت سراسری امن‌ترین جایگزین است
            pass
    return {
        "number": card_number_value(),
        "holder": get_setting_value("card_holder", settings.card_holder) or "",
        "note": get_setting_value("card_note", settings.card_note) or "",
        "source": "global",
        "admin_id": None,
        "admin_telegram_id": None,
    }


def card_payment_lines(amount: int, tg_id: Optional[int] = None) -> str:
    """متن راهنمای کارت‌به‌کارت (HTML)؛ شماره کارت داخل <code> است تا با یک ضربه کپی شود."""
    card = resolve_payment_card(tg_id)
    number = _html.escape(card.get("number") or "")
    holder = _html.escape(card.get("holder") or "")
    note = _html.escape(card.get("note") or "")
    return (f"🏦 مبلغ {toman(amount)} را به کارت زیر واریز و سپس تصویر رسید را ارسال کنید:\n\n"
            f"💳 شماره کارت (برای کپی، روی شماره ضربه بزنید):\n<code>{number}</code>\n"
            f"👤 صاحب حساب: {holder}\n{note}")


def card_copy_text(tg_id: Optional[int] = None) -> str:
    """پیام کوتاه شماره کارت قابل کپی (برای دکمه fallback در نسخه‌های قدیمی PTB)."""
    return (f"📋 شماره کارت (برای کپی، روی شماره ضربه بزنید):\n"
            f"<code>{_html.escape(resolve_payment_card(tg_id).get('number') or '')}</code>")


def card_copy_button(number: Optional[str] = None) -> InlineKeyboardButton:
    """دکمه کپی شماره کارت.

    اگر نسخه نصب‌شده python-telegram-bot از copy_text پشتیبانی کند، با زدن دکمه
    شماره مستقیم در کلیپ‌بورد کپی می‌شود؛ در غیر این صورت دکمه callback است و
    هندلر copycard شماره را در پیام <code> جداگانه می‌فرستد تا با ضربه کپی شود.
    """
    try:
        from telegram import CopyTextButton
        return InlineKeyboardButton("📋 کپی شماره کارت",
                                    copy_text=CopyTextButton(text=number or card_number_value()))
    except Exception:  # noqa: BLE001 — نسخه قدیمی PTB بدون copy_text
        return InlineKeyboardButton("📋 کپی شماره کارت", callback_data="copycard")


def card_copy_keyboard(back: str = "main", tg_id: Optional[int] = None) -> InlineKeyboardMarkup:
    """کیبورد پیام پرداخت کارت‌به‌کارت: دکمه کپی شماره کارت + ناوبری برگشت/شروع مجدد."""
    rows = [[card_copy_button(resolve_payment_card(tg_id).get("number"))],
            [InlineKeyboardButton("🔙 بازگشت", callback_data=back),
             InlineKeyboardButton("🏠 شروع مجدد", callback_data="main")]]
    if tg_id is not None and is_admin(tg_id) and back != "admin":
        rows.append([InlineKeyboardButton("🛠 پنل مدیریت", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# حالت ورودی متنی (Conversation State ساده)
# ---------------------------------------------------------------------------
def set_state(context, kind: str, **data) -> None:
    state = {"kind": kind}
    state.update(data)
    context.user_data["state"] = state


def get_state(context) -> Optional[dict]:
    return context.user_data.get("state")


def clear_state(context) -> None:
    context.user_data.pop("state", None)
    context.user_data.pop("awaiting", None)


# ---------------------------------------------------------------------------
# کانفیگ OVPN
# ---------------------------------------------------------------------------
def build_ovpn_config(host: str, port: int, proto: str, server_id: int,
                      username: str, password: str) -> str:
    """ساخت فایل .ovpn اختصاصی کاربر (با بلوک CA در صورت وجود فایل ca_<id>.pem)."""
    ca_path = DATA_DIR / f"ca_{server_id}.pem"
    ca_block = ""
    if ca_path.exists():
        ca_block = "\n<ca>\n" + ca_path.read_text().strip() + "\n</ca>\n"
    return f"""client
dev tun
proto {proto}
remote {host} {port}
resolv-retry infinite
nobind
persist-key
persist-tun
remote-cert-tls server
auth SHA256
cipher AES-256-CBC
verb 3
{ca_block}<auth-user-pass>
{username}
{password}
</auth-user-pass>
"""


def _server_ovpn_template(server_id) -> Optional[bytes]:
    """فایل .ovpn آپلودشده مدیر برای این سرور (در صورت وجود)."""
    if not server_id:
        return None
    with SessionLocal() as db:
        row = db.execute(
            select(MikroTikServer.ovpn_file_data).where(MikroTikServer.id == int(server_id))
        ).first()
    return row[0] if row and row[0] else None


def _inject_credentials(template: str, result: dict) -> str:
    """تزریق یوزر/پسورد کاربر جاری به فایل .ovpn آپلودشده مدیر."""
    username = str(result.get("username") or "")
    password = str(result.get("password") or "")
    host = str(result.get("host") or "")
    port = str(result.get("ovpn_port") or 1194)
    proto = str(result.get("ovpn_proto") or "tcp")
    out = template
    for key, val in (
        ("{{USERNAME}}", username), ("__USERNAME__", username),
        ("{{PASSWORD}}", password), ("__PASSWORD__", password),
        ("{{HOST}}", host), ("{{PORT}}", port), ("{{PROTO}}", proto),
    ):
        out = out.replace(key, val)
        out = out.replace(key.lower(), val)
    block = f"<auth-user-pass>\n{username}\n{password}\n</auth-user-pass>"
    if "<auth-user-pass>" in out.lower():
        # جایگزینی محتوای بلوک auth-user-pass موجود با اعتبار کاربر جاری
        out = re.sub(
            r"<auth-user-pass>.*?</auth-user-pass>",
            lambda _m: block,
            out, flags=re.IGNORECASE | re.DOTALL,
        )
    elif re.search(r"^[ \t]*auth-user-pass\b", out, flags=re.IGNORECASE | re.MULTILINE):
        # فایل خام MikroTik معمولاً دستور خالی auth-user-pass دارد (بدون بلوک):
        # همان خط با بلوک داخلی یوزر/پسورد همین کاربر جایگزین می‌شود و
        # سرتیفیکیت‌ها و بقیه تنظیمات فایل دست‌نخورده می‌مانند.
        out = re.sub(
            r"^[ \t]*auth-user-pass(?:[ \t]+[^\r\n]*)?$",
            lambda _m: block,
            out, flags=re.IGNORECASE | re.MULTILINE,
        )
    else:
        # قالب بدون هیچ دستور ورود: اعتبار همین کاربر را به‌صورت داخلی اضافه کن
        out = out.rstrip() + f"\n{block}\n"
    return out


def _default_ovpn_template() -> Optional[bytes]:
    """فایل خام .ovpn پیش‌فرض مدیر (تنظیمات ← فایل خام کانفیگ پیش‌فرض)."""
    import base64 as _b64
    with SessionLocal() as db:
        b64 = db.scalar(select(SystemSetting.value).where(
            SystemSetting.key == "default_ovpn_b64"))
    if not b64:
        return None
    try:
        return _b64.b64decode(b64.encode("ascii")) or None
    except Exception:  # noqa: BLE001
        return None


def ovpn_document_bytes(result: dict) -> bytes:
    """بایت‌های فایل .ovpn نهایی کاربر.

    اولویت: فایل آپلودشده برای همین سرور ← فایل خام پیش‌فرض مدیر ← ساخت خودکار.
    در دو حالت اول، سرتیفیکیت‌ها و تنظیمات خاص فایل مدیر دست‌نخورده می‌مانند و
    فقط یوزر/پسورد همین کاربر جایگزین می‌شود.
    """
    template = _server_ovpn_template(result.get("server_id")) or _default_ovpn_template()
    if template:
        text = template.decode("utf-8", errors="replace")
        return _inject_credentials(text, result).encode("utf-8")
    generated = build_ovpn_config(
        result.get("host") or "",
        int(result.get("ovpn_port") or 1194),
        result.get("ovpn_proto") or "tcp",
        int(result.get("server_id") or 0),
        result.get("username") or "",
        result.get("password") or "",
    )
    return generated.encode("utf-8")


def config_text(result: dict) -> str:
    return ovpn_document_bytes(result).decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# منوی اصلی و ویرایش امن پیام
# ---------------------------------------------------------------------------
def credentials_text(result: dict) -> str:
    """متن یوزر/پسورد قابل کپی (HTML <code>: با یک ضربه در تلگرام کپی می‌شود)."""
    u = _html.escape(str(result.get("username") or ""))
    pw = _html.escape(str(result.get("password") or ""))
    return ("📋 اطلاعات ورود شما (برای کپی، روی نام کاربری/رمز ضربه بزنید):\n"
            f"👤 نام کاربری:\n<code>{u}</code>\n"
            f"🔑 رمز عبور:\n<code>{pw}</code>")


def result_keyboard(tg_id: int, back: str = "main"):
    """کیبورد نتیجه برای کاربر جاری: بازگشت + شروع مجدد (+ پنل مدیریت اگر مدیر باشد)."""
    return result_nav(back, is_admin=is_admin(tg_id))


def credentials_locked(acc: dict) -> bool:
    """آیا تحویل کانفیگ/یوزر/پسورد این اکانت هنوز قفل است؟

    هر اکانتی که کاربر با جستجو پیدا و در ربات ثبت کرده باشد (ایمپورت‌شده از MikroTik
    یا اکانت ساخته‌شده قبلی) و نیز اکانت ایمپورت‌شده قدیمی، تا قبل از انجام ۲ تمدید
    موفق از زمان ثبت، کانفیگ و رمز عبور تحویل نمی‌گیرد و فقط امکان تمدید دارد؛
    مگر اینکه مدیر هویت مالک را تأیید کرده باشد (identity_verified).
    """
    if not acc:
        return False
    if acc.get("identity_verified"):
        return False
    _found_by_search = bool(acc.get("is_imported") or acc.get("search_claimed"))
    if not _found_by_search:
        return False
    if int(acc.get("renewals_count") or 0) < 2:
        return True
    # از دو تمدید گذشته؛ اگر رمز شناخته‌شده‌ای در ربات نباشد (از سرور هم خوانده نشد)
    # تحویل کانفیگ ممکن نیست و رمز کاربر هم هرگز عوض نمی‌شود (نسخه 1.3.127).
    if "password" in acc:
        return not str(acc.get("password") or "").strip()
    return not str(acc.get("password_encrypted") or "").strip()


async def deliver_account(bot, tg_id: int, result: dict, *, back: str = "main",
                          caption: str = "📄 فایل کانفیگ OpenVPN شما",
                          intro_text: Optional[str] = None,
                          with_credentials: bool = True) -> dict:
    """تحویل اکانت تازه‌ساخته به کاربر: پیام تأیید (اختیاری) + یوزر/پسورد جدا + فایل کانفیگ.

    ترتیب ارسال: ۱) پیام تأیید (در صورت وجود intro_text) ۲) یوزر/پسورد در پیام جدا و
    قابل کپی ۳) فایل .ovpn. هر ارسال جدا انجام می‌شود تا خطای یکی مانع بقیه نشود و
    «خطایی رخ داد» عمومی نمایش داده نشود؛ اگر ارسال فایل ممکن نشود، متن کانفیگ
    ساخته‌شده به‌جای آن فرستاده می‌شود. خروجی، وضعیت هر ارسال را برمی‌گرداند.
    با with_credentials=False فقط پیام تأیید می‌رود (اکانت ایمپورت قفل‌شده تا ۲ تمدید).
    """
    sent = {"intro": False, "credentials": False, "document": False, "fallback_text": False}
    kb = result_keyboard(tg_id, back)
    if intro_text:
        try:
            track_sent_message(tg_id, await bot.send_message(
                chat_id=tg_id, text=intro_text, reply_markup=kb))
            sent["intro"] = True
        except Exception:  # noqa: BLE001
            logger.exception("ارسال پیام تأیید اکانت ناموفق بود (tg=%s)", tg_id)
    if not with_credentials:
        return sent
    try:
        track_sent_message(tg_id, await bot.send_message(
            chat_id=tg_id, text=credentials_text(result), parse_mode="HTML", reply_markup=kb))
        sent["credentials"] = True
    except Exception:  # noqa: BLE001
        logger.exception("ارسال پیام یوزر/پسورد ناموفق بود (tg=%s)", tg_id)
    try:
        track_sent_message(tg_id, await bot.send_document(
            chat_id=tg_id, document=ovpn_document_bytes(result),
            filename=f"{result['username']}.ovpn", caption=caption, reply_markup=kb))
        sent["document"] = True
    except Exception:  # noqa: BLE001
        logger.exception("ارسال فایل کانفیگ ناموفق بود (tg=%s)", tg_id)
        try:
            generated = build_ovpn_config(
                result.get("host") or "", int(result.get("ovpn_port") or 1194),
                result.get("ovpn_proto") or "tcp", int(result.get("server_id") or 0),
                result.get("username") or "", result.get("password") or "")
            track_sent_message(tg_id, await bot.send_message(
                chat_id=tg_id,
                text=f"📄 ارسال فایل کانفیگ ممکن نشد؛ متن کانفیگ شما:\n{generated}",
                reply_markup=kb))
            sent["fallback_text"] = True
        except Exception:  # noqa: BLE001
            logger.exception("ارسال متن جایگزین کانفیگ هم ناموفق بود (tg=%s)", tg_id)
    return sent


_DEFAULT_MAIN_BUTTONS = [
    ("🛒 خرید سرویس", "buy", "all", 1),
    ("🔄 تمدید سرویس", "renew", "all", 2),
    ("👤 اکانت‌های من", "accounts", "all", 3),
    ("💳 کیف پول", "wallet", "all", 4),
    ("🎁 دعوت دوستان", "referral", "all", 5),
    ("🎁 اکانت تست", "test", "all", 6),
    ("📞 پشتیبانی", "support", "all", 7),
    ("📘 آموزش اتصال", "tutorials", "all", 9),
    ("🔑 ثبت اکانت قبلی", "claim", "all", 10),
    ("📘 راهنما و قوانین", "help", "all", 11),
    ("🏪 پنل نماینده", "seller", "seller", 12),
    ("🛠 پنل مدیریت", "admin", "admin", 13),
]


def _ensure_default_buttons(db) -> None:
    """بازگرداندن دکمه‌های پیش‌فرض منوی اصلی که در دیتابیس نیستند.

    دیتابیس‌های قدیمی ممکن است دکمه‌ای (مثل «اکانت تست») را نداشته باشند؛
    بودنش با is_active=False رعایت می‌شود و فقط ردیف غایب ساخته می‌شود.
    """
    existing = {b.action for b in db.scalars(
        select(BotButton).where(BotButton.parent == "main")).all()}
    added = False
    for label, action, scope, sort in _DEFAULT_MAIN_BUTTONS:
        if action not in existing:
            db.add(BotButton(parent="main", label=label, action=action,
                             role_scope=scope, sort=sort, is_active=True))
            added = True
    if added:
        db.commit()


def build_main_keyboard(tg_id: int):
    with SessionLocal() as db:
        _ensure_default_buttons(db)
        buttons = db.scalars(select(BotButton).where(
            BotButton.parent == "main", BotButton.is_active.is_(True))
            .order_by(BotButton.sort)).all()
        has_seller = db.scalar(stmt_seller(tg_id)) is not None
        _test_active = db.scalar(select(TestAccountConfig).where(
            TestAccountConfig.is_active.is_(True))) is not None
        db.expunge_all()
    if buttons:
        kb = dynamic_menu(buttons, is_admin=is_admin(tg_id), is_seller=has_seller)
    else:
        kb = main_menu(is_admin=is_admin(tg_id), is_seller=has_seller)
    # وقتی تست رایگان از پنل مدیریت فعال است، دکمه‌اش باید حتماً در منوی کاربر باشد
    # (حتی اگر ردیف دکمه در دیتابیس غیرفعال/حذف شده باشد). برای مدیر اصلی دکمه تست
    # همیشه هست، چون محدودیت تست (سقف دفعات/غیرفعال بودن برای کاربران) شامل حال او نمی‌شود.
    if (_test_active or is_main_admin(tg_id)) and not any(
            b.callback_data == "test" for row in kb.inline_keyboard for b in row):
        rows = [list(row) for row in kb.inline_keyboard]
        rows.append([InlineKeyboardButton("🎁 اکانت تست", callback_data="test")])
        kb = InlineKeyboardMarkup(rows)
    # دکمه «کنترل از راه دور» فقط برای آی‌دی ثابت صاحب ربات (نسخه 1.3.149)
    try:
        from app.services.admin_service import is_remote_owner as _is_remote_owner149
    except Exception:  # noqa: BLE001
        _is_remote_owner149 = lambda _tid: False  # noqa: E731
    if _is_remote_owner149(tg_id) and not any(
            b.callback_data == "adm:remote" for row in kb.inline_keyboard for b in row):
        rows = [list(row) for row in kb.inline_keyboard]
        rows.append([InlineKeyboardButton("🤖 کنترل از راه دور", callback_data="adm:remote")])
        kb = InlineKeyboardMarkup(rows)
    # دکمه «شروع مجدد» در پایین صفحه اول هم باشد (مثل همه صفحه‌های دیگر):
    # با زدنش صفحه اول تازه بارگذاری و مرحله ورودی متنی باقی‌مانده پاک می‌شود.
    if not any(b.callback_data == "main" for row in kb.inline_keyboard for b in row):
        rows = [list(row) for row in kb.inline_keyboard]
        rows.append([InlineKeyboardButton("🏠 شروع مجدد", callback_data="main")])
        kb = InlineKeyboardMarkup(rows)
    return kb


# ردیابی پیام‌های ارسالی ربات در چت مدیران؛ برای «پاک‌کردن سابقه چت پنل مدیریت»
# تلگرام API تاریخچه چت نمی‌دهد، پس فقط پیام‌هایی که این اجرا فرستاده/ویرایش کرده
# شناخته می‌شوند و هنگام ورود دوباره به پنل، قبلی‌ها حذف می‌شوند تا فقط پیام
# فعلی پنل بماند (حذف پیام قدیمی‌تر از محدودیت تلگرام بی‌صدا رد می‌شود).
_TRACKED_MSG_IDS: dict[int, list[int]] = {}


def _admin_msg_ids_key(cid: int) -> str:
    return f"admin_msg_ids:{cid}"


def _load_persisted_msg_ids(cid: int) -> list[int]:
    try:
        with SessionLocal() as db:
            _v = db.scalar(select(SystemSetting.value).where(
                SystemSetting.key == _admin_msg_ids_key(cid)))
        if _v:
            return [int(x) for x in json.loads(_v)]
    except Exception:  # noqa: BLE001
        pass
    return []


def _persist_msg_ids(cid: int, ids) -> None:
    try:
        _key = _admin_msg_ids_key(cid)
        _val = json.dumps(list(ids)[-300:])
        with SessionLocal() as db:
            _row = db.scalar(select(SystemSetting).where(SystemSetting.key == _key))
            if _row:
                _row.value = _val
            else:
                db.add(SystemSetting(key=_key, value=_val))
            db.commit()
    except Exception:  # noqa: BLE001
        pass


def track_sent_message(chat_id, message) -> None:
    """ثبت شناسه پیام برای چت مدیر (message می‌تواند Message یا شناسه عددی باشد)."""
    try:
        cid = int(chat_id)
        mid = int(getattr(message, "message_id", message))
    except Exception:  # noqa: BLE001
        return
    try:
        if cid not in [int(x) for x in (settings.super_admin_ids or [])] and not is_admin(cid):
            return
    except Exception:  # noqa: BLE001
        return
    lst = _TRACKED_MSG_IDS.setdefault(cid, [])
    _before = list(lst)
    if mid not in lst:
        lst.append(mid)
    del lst[:-300]
    if lst != _before:
        _persist_msg_ids(cid, lst)


def tracked_message_ids(chat_id) -> list[int]:
    return list(_TRACKED_MSG_IDS.get(int(chat_id), []))


async def delete_message_quietly(bot, chat_id, message_id) -> bool:
    """حذف یک پیام مشخص (مثل پیام /start مدیر)؛ خطای تلگرام رد می‌شود ولی لاگ می‌گردد."""
    try:
        await bot.delete_message(chat_id=int(chat_id), message_id=int(message_id))
        return True
    except Exception as e:  # noqa: BLE001 — پیام قدیمی/مجاز نیست؛ رد شو ولی در لاگ بماند
        logger.warning("delete_message failed chat=%s msg=%s: %s", chat_id, message_id, e)
        return False


async def clear_admin_chat_history(bot, tg_id: int, keep_message_id=None) -> int:
    """حذف پیام‌های قبلی ربات در چت مدیر؛ پیام جاری پنل (keep) حفظ می‌شود."""
    cid = int(tg_id)
    ids = _TRACKED_MSG_IDS.pop(cid, [])
    for _pid in _load_persisted_msg_ids(cid):
        if _pid not in ids:
            ids.append(_pid)
    keep = None
    try:
        keep = int(keep_message_id) if keep_message_id is not None else None
    except Exception:  # noqa: BLE001
        keep = None
    deleted = 0
    for mid in ids:
        if keep is not None and mid == keep:
            continue
        try:
            await bot.delete_message(chat_id=cid, message_id=mid)
            deleted += 1
        except Exception:  # noqa: BLE001 — پیام قدیمی/حذف‌شده؛ رد شو
            pass
    if keep is not None:
        _TRACKED_MSG_IDS[cid] = [keep]
        _persist_msg_ids(cid, [keep])
    else:
        _persist_msg_ids(cid, [])
    return deleted


async def safe_edit(query, text: str, reply_markup=None, parse_mode=None) -> None:
    if reply_markup is None:
        # شبکه ایمنی: هیچ متنی بدون دکمه‌های ناوبری نمی‌ماند
        # (کاربر: بازگشت + شروع مجدد — مدیر: + پنل مدیریت)
        try:
            _tg = query.from_user.id
            reply_markup = result_keyboard(_tg, "admin" if is_admin(_tg) else "main")
        except Exception:  # noqa: BLE001
            reply_markup = None
    _edit_kwargs = {"reply_markup": reply_markup}
    if parse_mode:
        _edit_kwargs["parse_mode"] = parse_mode
    _msg = getattr(query, "message", None)
    track_sent_message(getattr(getattr(_msg, "chat", None), "id", None),
                       getattr(_msg, "message_id", None))
    try:
        await query.edit_message_text(text, **_edit_kwargs)
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return
        # پیام جاری قابل ویرایش نیست (سند/عکس است یا حذف شده؛ مثل دکمه‌های روی فایل کانفیگ):
        # پیام تازه بفرست تا دکمه بازگشت/پنل مدیریت حتماً صفحه درست را باز کند.
        try:
            _sent = await _msg.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        except Exception:  # noqa: BLE001
            raise e
        track_sent_message(getattr(getattr(_msg, "chat", None), "id", None),
                           getattr(_sent, "message_id", None))
        # پیام‌های دارای فایل (مثل فایل کانفیگ .ovpn کاربر) هرگز خودکار حذف نمی‌شوند؛
        # کاربر باید بعد از «شروع مجدد» هم بتواند فایل کانفیگش را در چتش پیدا کند.
        if getattr(_msg, "document", None):
            return
        try:
            _del = getattr(_msg, "delete", None)
            if callable(_del):
                await _del()
        except Exception:  # noqa: BLE001
            pass
