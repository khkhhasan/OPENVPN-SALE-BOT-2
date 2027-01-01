"""پنل مدیریت داخل ربات (callbackهای adm: و رسیدها) با کنترل سطح دسترسی مدیران واسط."""
from __future__ import annotations
import asyncio
import html as _html
import os
import re
import sys
from pathlib import Path

from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.config import settings
from app.database import SessionLocal, engine
from app.models import (Admin, BotButton, MikroTikServer, Order, PaymentReceipt,
                        Product, User, UserAccount, WalletTransaction)
from app.version import APP_VERSION
from app.services import admin_service, updater, wallet as wallet_svc
# export (openpyxl) تنبل import می‌شود تا استارت ربات سبک بماند (نسخه 1.3.107)
from app.services.orders import archive_old_orders, mark_paid, refund_wallet_deduction
from app.services.provisioning import (
    admin_account_config_result, delete_account_for_admin,
    delete_mikrotik_user_for_admin, generate_claim_code, import_server_users,
    set_mikrotik_user_disabled_for_admin, renew_mikrotik_user_for_admin,
    list_mikrotik_users_for_admin,
    list_pending_identity_requests, provision_order, refresh_account_expiry_from_server,
    resume_account,
    review_identity_request, set_account_concurrent,
    fetch_account_password_for_admin, suspend_account, attach_reserve_for_admin,
    create_account_for_admin, create_ppp_secret_for_admin,
    refresh_account_comment, set_account_comment_for_admin,
    set_server_user_comment_for_admin,
)
from app.mikrotik import client as mt_client
from app.mikrotik import user_manager as um
from app.mikrotik.client import MikroTikClientError
from app.scheduler.jobs import (apply_restored_backup, backup_job,
                                decrypt_backup_to_staged, schedule_daily_backup,
                                send_backup_to_channel)
from app.bot import common
from app.bot.common import (
    clear_state, method_fa, fmt_bytes, fmt_dt, has_perm, is_admin, rial, toman,
    safe_edit, set_state, status_fa,
)
from app.bot.i18n import HELP_TEXT, HELP_TITLE, NOT_AUTHORIZED, PAYMENT_APPROVED, WELCOME
from app.bot.keyboards import back_only as _kb_back_only, list_keyboard, menu, result_nav, two_col


def back_only(back: str):
    """کیبورد صفحات مدیریت: بازگشت + شروع مجدد + پنل مدیریت (بیننده مدیر است)."""
    return result_nav(back, is_admin=True)


def _cur_line(label: str, value, mask: bool = False, limit: int = 400) -> str:
    """خط «مقدار فعلی» برای پیام‌های ویرایش (نسخه 1.3.125).

    تا مدیر قبل از تغییر، مقدار ثبت‌شده فعلی را ببیند و اگر نادرست بود اصلاحش کند.
    برای رمز/توکن به‌جای مقدار، ماسک نشان داده می‌شود.
    """
    if mask:
        return f"{label} فعلی: {'••• (ثبت شده است)' if value else 'ثبت نشده است'}\n"
    _v = "" if value is None else str(value)
    if not _v:
        return f"{label} فعلی: ثبت نشده است\n"
    if len(_v) > limit:
        _v = _v[:limit] + "…"
    return f"{label} فعلی: {_v}\n"


def _button_values(bid: int):
    with SessionLocal() as db:
        b = db.get(BotButton, int(bid))
        return (b.label, b.sort) if b else (None, None)

SECTIONS = [
    ("📦 محصولات", "adm:products", "products"),
    ("🖥 سرورها", "adm:servers", "servers"),
    ("👥 کاربران", "adm:userssplit", "users"),
    ("📋 همه کاربران یکجا", "adm:allusers", "users"),
    ("🧾 سفارش‌ها", "adm:orders", "orders"),
    ("🏪 نمایندگان", "adm:sellers", "sellers"),
    ("🎟 کدهای تخفیف", "adm:coupons", "coupons"),
    ("🎫 تیکت‌ها", "adm:tickets", "tickets"),
    ("📘 آموزش‌ها", "adm:tutorials", "tutorials"),
    ("🔘 دکمه‌های منو", "adm:buttons", "buttons"),
    ("📝 متن‌های ربات", "adm:texts", "texts"),
    ("📣 پیام همگانی", "adm:broadcast", "broadcast"),
    ("📊 گزارش‌ها", "adm:reports", "reports"),
    ("🖥 مانیتورینگ", "adm:monitor", "monitoring"),
    ("⚙️ تنظیمات", "adm:settings", "settings"),
    ("🧪 اکانت تست رایگان", "adm:testcfg", "settings"),
    ("🔄 آپدیت ربات", "adm:update", "settings"),
    ("💾 بکاپ", "adm:backup", "backup"),
    ("📤 خروجی Excel", "adm:exports", "reports"),
]

# فهرست قابل جستجوی دکمه «🔍 جستجوی تنظیمات» پنل اصلی:
# (عنوان دکمه نتیجه، کلیدواژه‌های جستجو، callback، مجوز لازم برای دیدن نتیجه)
_SETTINGS_SEARCH_INDEX = [
    ("📦 محصولات", "محصول فروش قیمت حجم مدت", "adm:products", "products"),
    ("🛰 همگام‌سازی پروفایل‌های MikroTik", "همگام‌سازی پروفایل میکروتیک محصول خودکار پروفایل یوزرمنیجر", "adm:prodsync", "products"),
    ("💰 قیمت هر گیگ (فرمول پروفایل)", "قیمت هر گیگ فرمول پروفایل تومان", "adm:syncrategb", "products"),
    ("🗓 هزینه ماهانه سرور (فرمول پروفایل)", "هزینه ماهانه سرور فرمول قیمت پروفایل", "adm:syncratemonth", "products"),
    ("🖥 سرورها و پورت‌های API", "سرور میکروتیک mikrotik پورت api api-ssl ssl گواهی certificate هاست ip دامنه",
     "adm:servers", "servers"),
    ("👥 کاربران", "کاربر مشتری جستجوی کاربر کیف پول", "adm:userssplit", "users"),
    ("➕ ساخت کاربر جدید", "کاربر جدید ساخت کاربر انتخاب محصول اکانت جدید ایجاد کاربر", "adm:newuser", "users"),
    ("🔐 افزودن سکرت PPP", "سکرت پی پی پی ppp secret ساخت سکرت hasan", "adm:pppsecret", "users"),
    ("📋 همه کاربران یکجا", "همه کاربران یکجا وضعیت فعال مسدود اکانت فعال فهرست کاربران",
     "adm:allusers", "users"),
    ("🧾 سفارش‌ها", "سفارش خرید پرداخت", "adm:orders", "orders"),
    ("🏪 نمایندگان", "نماینده فروشنده پورسانت", "adm:sellers", "sellers"),
    ("🎟 کدهای تخفیف", "تخفیف کد coupon", "adm:coupons", "coupons"),
    ("🎫 تیکت‌ها", "تیکت پشتیبانی پیام کاربر", "adm:tickets", "tickets"),
    ("📘 آموزش‌ها", "آموزش ویدیو tutorial", "adm:tutorials", "tutorials"),
    ("🔘 دکمه‌های منو", "دکمه منوی اصلی buttons", "adm:buttons", "buttons"),
    ("📝 متن‌های ربات", "متن پیام خوشامد راهنما texts", "adm:texts", "texts"),
    ("📣 پیام همگانی", "پیام همگانی اطلاع رسانی broadcast", "adm:broadcast", "broadcast"),
    ("📊 گزارش‌ها", "گزارش فروش سود reports", "adm:reports", "reports"),
    ("🖥 مانیتورینگ سرورها", "مانیتورینگ وضعیت آنلاین سرور monitoring", "adm:monitor", "monitoring"),
    ("⚙️ تنظیمات سیستم", "تنظیمات سیستم settings", "adm:settings", "settings"),
    ("🧪 اکانت تست رایگان", "تست رایگان اکانت تست", "adm:testcfg", "settings"),
    ("🔄 آپدیت ربات", "آپدیت بروزرسانی نسخه github", "adm:update", "settings"),
    ("🧭 انتخاب نسخه خاص ربات", "نسخه خاص برگرد نسخه قبلی بازگشت دانگرید rollback انتخاب نسخه", "adm:versions", "settings"),
    ("💾 بکاپ", "بکاپ پشتیبان ساعت بکاپ کانال بکاپ ارسال خودکار backup", "adm:backup", "backup"),
    ("📤 خروجی Excel", "اکسل excel خروجی دانلود", "adm:exports", "reports"),
    ("🔧 حالت تعمیرات", "تعمیرات maintenance_mode خاموش روشن", "adm:settoggle:maintenance_mode", "settings"),
    ("🔄 تمدید خودکار سراسری", "تمدید خودکار auto_renew", "adm:settoggle:auto_renew", "settings"),
    ("🎁 سیستم معرفی دوستان", "معرفی referral زیرمجموعه", "adm:settoggle:referral_enabled", "settings"),
    ("💰 پاداش معرف (٪)", "پاداش معرف معرفی درصد کمیسیون referral_reward_percent",
     "adm:setcard:referral_reward_percent", "settings"),
    ("🏷 بازگشت کیف پول خریدار با معرف (٪)", "بازگشت خریدار با معرف معرفی کیف پول بعد از خرید درصد referral_discount_percent",
     "adm:setcard:referral_discount_percent", "settings"),
    ("🎁 بازگشت تمدید بدون معرف (٪)", "بازگشت کیف پول کش بک تمدید بدون معرف درصد renewal_cashback_percent",
     "adm:setcard:renewal_cashback_percent", "settings"),
    ("🎁 هدیه تمدید دعوت (عدد)", "هدیه دعوت جایزه رایگان رزرو مجموع تمدید referral_renewal_gift_every",
     "adm:setcard:referral_renewal_gift_every", "settings"),
    ("💳 شماره کارت", "شماره کارت کارت به کارت card_number", "adm:setcard:card_number", "settings"),
    ("👤 صاحب حساب", "صاحب حساب کارت card_holder", "adm:setcard:card_holder", "settings"),
    ("💳 کارت پرداخت من", "کارت من کارت پرداخت اختصاصی مدیر میانی شماره کارت من واریز احراز mycard",
     "adm:mycard", None),
    ("📝 یادداشت پرداخت", "یادداشت رسید پرداخت card_note", "adm:setcard:card_note", "settings"),
    ("📎 فایل خام کانفیگ پیش‌فرض", "آپلود کانفیگ ovpn پیشفرض فایل خام", "adm:setovpn", "settings"),
    ("🗑 حذف فایل خام پیش‌فرض", "حذف کانفیگ ovpn پاک کردن", "adm:setovpndel", "settings"),
    ("📣 لینک کانال اطلاع‌رسانی", "کانال اطلاع رسانی لینک کانال channel_url", "adm:setcard:channel_url", "settings"),
    ("⏱ مدت اکانت تست (ساعت)", "مدت ساعت تست", "adm:testcfg_hours", "settings"),
    ("📶 حجم اکانت تست (مگابایت)", "حجم تست مگابایت", "adm:testcfg_volume", "settings"),
    ("🔢 سقف استفاده هر کاربر از تست", "سقف دفعات تعداد تست", "adm:testcfg_max", "settings"),
    ("🖥 سرور تست", "سرور اکانت تست", "adm:testcfgsrvpick", "settings"),
    ("📋 پروفایل تست از سرور", "پروفایل um تست انتخاب", "adm:testcfgprofiles", "settings"),
    ("✍️ نام پروفایل تست (دستی)", "پروفایل دستی um تست", "adm:testcfgprofmanual", "settings"),
    ("⏯ فعال/غیرفعال کردن تست رایگان", "روشن خاموش فعال تست", "adm:testcfgtoggle", "settings"),
    ("⚡ بکاپ سریع و ارسال به کانال", "بکاپ سریع ارسال کانال", "adm:backupnow", "backup"),
    ("🔁 ارسال خودکار روزانه بکاپ", "ارسال خودکار روزانه بکاپ", "adm:backupauto", "backup"),
    ("🕒 ساعت بکاپ روزانه", "ساعت زمان بکاپ روزانه", "adm:backuptime", "backup"),
    ("🔗 تغییر کانال مقصد بکاپ", "کانال مقصد بکاپ تغییر لینک", "adm:backupchannel", "backup"),
]


def _norm_search_text(s) -> str:
    s = str(s or "").lower()
    s = (s.replace("ي", "ی").replace("ك", "ک").replace("أ", "ا")
         .replace("إ", "ا").replace("ة", "ه").replace("\u200c", " "))
    return " ".join(s.split())


def _search_settings(tg_id: int, query: str) -> list:
    """جستجو در فهرست تنظیمات/بخش‌های پنل؛ فقط نتیجه‌های مجاز برای مدیر برمی‌گردد."""
    q = _norm_search_text(query)
    if not q:
        return []
    toks = q.split()
    hits = []
    _is_adm = is_admin(tg_id)
    for idx, (label, kw, cb, perm) in enumerate(_SETTINGS_SEARCH_INDEX):
        if perm is None:
            if not _is_adm:  # نتیجه‌های بدون مجوز ثابت (مثل «کارت پرداخت من») فقط برای مدیران
                continue
        elif not has_perm(tg_id, perm):
            continue
        hay = _norm_search_text(f"{label} {kw}")
        if all(t in hay for t in toks):
            rank = 0 if q in _norm_search_text(label) else 1
            hits.append((rank, idx, label, cb))
    hits.sort()
    return [(label, cb) for _r, _i, label, cb in hits[:10]]


async def _deny(update: Update, tg_id: int, perm: str | None = None) -> bool:
    """True یعنی دسترسی رد شد و پیام خطا نمایش داده شده است."""
    if not is_admin(tg_id):
        await safe_edit(update.callback_query, NOT_AUTHORIZED,
                        reply_markup=back_only("main"))
        return True
    if perm and not has_perm(tg_id, perm):
        await safe_edit(update.callback_query,
                        f"⛔ دسترسی لازم دریافت نشد (perm: {perm})",
                        reply_markup=back_only("admin"))
        return True
    return False


def _support_scope_id(tg_id: int):
    """محدوده مشاهده مدیر: مدیر اصلی None (همه)، مدیر عادی شناسه داخلی خودش.

    هر مدیر عادی فقط کاربرانی را می‌بیند که فروششان را خودش نهایی کرده است.
    """
    if _is_super_admin(tg_id):
        return None
    a = common.get_admin_row(tg_id)
    return a.id if a else -1


def _pv_tg(context, tg_id: int) -> int:
    """هویت مؤثر در «نمای مدیر میانی» (نسخه 1.3.166): اگر مدیر اصلی در حالت
    نما باشد شناسه مدیر میانیِ تحت نما برمی‌گردد؛ وگرنه همان tg_id واقعی.
    فقط برای kind=mid اعمال می‌شود تا فلوهای ورود به نما (جستجوی کاربر و…)
    با هویت واقعی مدیر اصلی کار کنند."""
    try:
        _pv = ((context.user_data or {}).get("pv") or {}) if context is not None else {}
    except Exception:  # noqa: BLE001
        _pv = {}
    if _pv.get("kind") == "mid" and _pv.get("tg"):
        return int(_pv["tg"])
    return tg_id


def _can_manage_user(tg_id: int, user_id: int) -> bool:
    return admin_service.can_admin_see_user(user_id, _support_scope_id(tg_id))


def _can_manage_account(tg_id: int, acc_id: int) -> bool:
    c = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
    return c is not None


# ---------------------------------------------------------------------------
# صفحه اصلی پنل و رسیدها
# ---------------------------------------------------------------------------
def _admin_home_content(tg_id: int):
    c = admin_service.dashboard_counts(_support_scope_id(tg_id))
    text = ("🛠 پنل مدیریت\n\n"
            f"👥 کاربران: {c['users']}\n✅ اکانت فعال: {c['active_accounts']}\n"
            f"🧾 سفارش امروز: {c['orders_today']}\n"
            f"⏳ رسیدهای در انتظار: {c['pending_receipts']}\n"
            f"🎫 تیکت‌های باز: {c['open_tickets']}\n"
            f"🤖 نسخه ربات: {APP_VERSION}")
    items = [("🔍 جستجوی تنظیمات", "adm:setsearch")]
    items += [(label, cb) for label, cb, perm in SECTIONS if has_perm(tg_id, perm)]
    items.append(("🧾 رسیدهای در انتظار بررسی", "adm_receipts"))
    if has_perm(tg_id, "users"):
        items.append(("📦 بسته‌های رزرو", "adm_reserves"))
    items.append(("💳 کارت پرداخت من", "adm:mycard"))
    # «نمای دمو» (نسخه 1.3.166؛ یکجا از 1.3.167): فقط مدیر اصلی می‌بیند و وارد
    # می‌شود؛ هر چهار نما داخل همین یک صفحه‌اند تا پنل اصلی شلوغ نشود.
    if _is_super_admin(tg_id):
        items.append(("👁 نمای دمو", "adm:pvdemo"))
    if has_perm(tg_id, "users"):
        try:
            _scope_home = _support_scope_id(tg_id)
            _pending_idv = [r for r in list_pending_identity_requests()
                            if _scope_home is None
                            or r.get("requested_to_admin_id") == _scope_home]
        except Exception:  # noqa: BLE001 — شمارنده اختیاری نباید باز شدن پنل را خراب کند
            _pending_idv = []
        if _pending_idv:
            items.append((f"🪪 تأیید هویت‌های در انتظار ({len(_pending_idv)})",
                          "adm:idvs"))
    if has_perm(tg_id, "settings"):
        _chan_home = admin_service.get_setting("channel_url", "") or "—"
        items.append((f"📣 لینک کانال ({_chan_home[:28]})", "adm:setcard:channel_url"))
    return text, list_keyboard(items, "usermain", cols=2)


async def _show_admin_home(update: Update, tg_id: int, context=None):
    if await _deny(update, tg_id):
        return
    text, kb = _admin_home_content(tg_id)
    _pv = ((context.user_data or {}).get("pv") or {}) if context is not None else {}
    if _pv.get("kind") == "mid":
        # «نمای مدیر میانی» (نسخه 1.3.166): بنر حالت نما + دکمه خروج روی خانه پنل
        text = (_pv.get("banner") or "👁 حالت نما فعال است.") + "\n\n" + text
        _rows = [list(r) for r in kb.inline_keyboard]
        _rows.append([InlineKeyboardButton(
            "⏹ خروج از حالت نما و بازگشت به پنل مدیریت", callback_data="pv:exit")])
        kb = InlineKeyboardMarkup(_rows)
    await safe_edit(update.callback_query, text, reply_markup=kb)


async def show_admin_home_message(bot, tg_id: int):
    """ارسال صفحه اصلی پنل به‌صورت پیام تازه (برای /start مدیر بعد از پاک‌سازی سابقه)."""
    if not is_admin(tg_id):
        return None
    text, kb = _admin_home_content(tg_id)
    msg = await bot.send_message(chat_id=tg_id, text=text, reply_markup=kb)
    common.track_sent_message(tg_id, msg)
    return msg


# ---------------------------------------------------------------------------
# حالت نما / Preview (نسخه 1.3.166): مدیر اصلی به‌جای کاربر یا مدیر میانی
# وارد محیط واقعی او می‌شود (تعاملی؛ اقدامات واقعی‌اند). ورود/خروج فقط برای
# مدیر اصلی (Super Admin) است و در روتر main.py با هویت مؤثر اجرا می‌گردد.
# ---------------------------------------------------------------------------
def _pv_enter(context, kind: str, target_tg: int, label: str,
              generic: bool = False, real_tg=None) -> None:
    context.user_data["pv"] = {
        "kind": kind, "tg": int(target_tg), "label": label,
        "generic": bool(generic),
        "real_tg": int(real_tg) if real_tg else None,
        "banner": (f"👁 حالت نما فعال است: {label}\n"
                   "همه اقدامات در این نما واقعی‌اند؛ برای بازگشت به پنل مدیریت "
                   "«⏹ خروج از حالت نما» را بزنید."),
    }
    clear_state(context)
    for _k in ("buy_pid", "buy_sid", "mode", "renew_acc_id", "reserve_acc_id",
               "coupon_code", "use_wallet_balance"):
        context.user_data.pop(_k, None)


async def _show_pv_demo_menu(update: Update, tg_id: int):
    """صفحه «نمای دمو» (نسخه 1.3.167): هر چهار نما داخل یک صفحه، تا خانه پنل
    مدیریت شلوغ نشود. ورود به هر نما فقط برای مدیر اصلی است."""
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ حالت نما فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only("admin"))
        return
    _rows = [
        [("👤 نمای کاربر (خودم)", "adm:pvselfuser")],
        [("👤 نمای یک کاربر مشخص…", "adm:pvusers")],
        [("🧑‍💼 نمای مدیر میانی (خودکار)", "adm:pvmidauto")],
        [("🎛 نمای یک مدیر میانی مشخص…", "adm:pvmids")],
    ]
    await safe_edit(update.callback_query,
                    "👁 نمای دمو\n\n"
                    "همان چیزی را می‌بینید که کاربر یا مدیر میانی می‌بیند؛ "
                    "اقدامات در این نماها واقعی‌اند و با «⏹ خروج از حالت نما» "
                    "به پنل مدیریت برمی‌گردید.",
                    reply_markup=menu(_rows, "admin"))


def _pv_user_record_by_id(user_id):
    """(شناسه تلگرام، نام نمایشی) کاربر با شناسه داخلی برای ورود به نمای کاربر مشخص.

    کاربران placeholder میکروتیک (telegram_id منفی) هم برگردانده می‌شوند تا
    نمایشان از همین انتخاب‌گر باز شود (نسخه 1.3.172).
    """
    try:
        _uid = int(user_id)
    except (TypeError, ValueError):
        return None
    with SessionLocal() as db:
        u = db.get(User, _uid)
        if not u:
            return None
        _nm = (u.first_name or u.username or "کاربر")
        return int(u.telegram_id), _nm


def _pv_support_admin_rows():
    """مدیران میانی فعال (غیر Super) برای انتخاب در نما."""
    with SessionLocal() as db:
        rows = db.query(Admin).filter(Admin.is_active.is_(True)).order_by(Admin.id).all()
        return [(a.id, a.telegram_id, a.full_name or "") for a in rows
                if not _is_super_admin(int(a.telegram_id))]


async def _pv_enter_user(update: Update, context, tg_id: int,
                         target_tg: int, generic: bool):
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ حالت نما فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only("admin"))
        return
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.telegram_id == int(target_tg)))
        if not u or int(u.telegram_id) <= 0:
            await safe_edit(update.callback_query,
                            "⚠️ کاربر واقعی با این شناسه یافت نشد "
                            "(کاربران ایمپورت‌شده میکروتیک تلگرام ندارند و قابل نما نیستند).",
                            reply_markup=back_only("admin"))
            return
        _nm = u.first_name or u.username or "کاربر"
        _un = f" (@{u.username})" if u.username else ""
        _label = ("نمای کاربر (با حساب خودتان)" if generic
                  else f"نمای کاربر: {_nm}{_un} [{u.telegram_id}]")
    _pv_enter(context, "user", int(target_tg), _label, generic=generic, real_tg=tg_id)
    from app.bot import user_handlers as _uh_pv166
    await _uh_pv166._show_pv_user_home(update, context, int(target_tg))


async def _pv_enter_mid(update: Update, context, tg_id: int, admin_id: int,
                        auto: bool = False):
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ حالت نما فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only("admin"))
        return
    with SessionLocal() as db:
        a = db.get(Admin, int(admin_id))
        if (not a or not a.is_active or _is_super_admin(int(a.telegram_id))):
            await safe_edit(update.callback_query,
                            "⚠️ مدیر میانی فعالی با این شناسه یافت نشد.",
                            reply_markup=back_only("admin"))
            return
        _prefix = "نمای خودکار مدیر میانی" if auto else "نمای مدیر میانی"
        _label = f"{_prefix}: {a.full_name or a.telegram_id} [{a.telegram_id}]"
        _target_tg = int(a.telegram_id)
    _pv_enter(context, "mid", _target_tg, _label, real_tg=tg_id)
    await _show_admin_home(update, _target_tg, context)


async def _pv_enter_resolved(update: Update, context, tg_id: int,
                             target_tg: int, label: str):
    """ورود به نمای کاربر با رکورد ربات مشخص (تلگرامی یا placeholder میکروتیک)."""
    if int(target_tg) > 0:
        await _pv_enter_user(update, context, tg_id, int(target_tg), generic=False)
        return
    _pv_enter(context, "user", int(target_tg), label, generic=False, real_tg=tg_id)
    from app.bot import user_handlers as _uh_pv170
    await _uh_pv170._show_pv_user_home(update, context, int(target_tg))


async def _pv_enter_account(update: Update, context, tg_id: int, account_id: int):
    """نمای اکانت ایمپورت‌شده بدون مالک (نسخه 1.3.170): رکورد placeholder ربات
    برای کاربر میکروتیک ساخته/یافت و اکانت به آن وصل می‌شود تا نما باز شود."""
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ حالت نما فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only("admin"))
        return
    with SessionLocal() as db:
        _acc = db.get(UserAccount, int(account_id))
        if not _acc:
            await safe_edit(update.callback_query, "⚠️ اکانت یافت نشد.",
                            reply_markup=back_only("adm:pvusers"))
            return
        _acc_uname, _acc_srv, _acc_owner = _acc.username, _acc.server_id, _acc.user_id
    if _acc_owner:
        with SessionLocal() as db:
            _own = db.get(User, _acc_owner)
            _own_tg = int(_own.telegram_id) if _own else 0
        if _own_tg > 0:
            await _pv_enter_user(update, context, tg_id, _own_tg, generic=False)
            return
    from app.services import referral as _ref_pv170
    _ph_id = _ref_pv170.resolve_mikrotik_referrer_user(_acc_srv, _acc_uname)
    if _ph_id is None:
        await safe_edit(update.callback_query, "⚠️ کاربر میکروتیک یافت نشد.",
                        reply_markup=back_only("adm:pvusers"))
        return
    with SessionLocal() as db:
        _ph = db.get(User, _ph_id)
        _ph_tg = int(_ph.telegram_id) if _ph else 0
    await _pv_enter_resolved(
        update, context, tg_id, _ph_tg,
        f"نمای کاربر میکروتیک: {_acc_uname} (بدون تلگرام)")


async def _pv_enter_mikrotik(update: Update, context, tg_id: int,
                             server_id: int, username: str):
    """نمای کاربر فقط-میکروتیک (نسخه 1.3.170): ساخت/یافتن رکورد ربات او و ورود به نما."""
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ حالت نما فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only("admin"))
        return
    from app.services import referral as _ref_pv170
    _ph_id = _ref_pv170.resolve_mikrotik_referrer_user(server_id, username)
    if _ph_id is None:
        await safe_edit(update.callback_query, "⚠️ کاربر میکروتیک یافت نشد.",
                        reply_markup=back_only("adm:pvusers"))
        return
    with SessionLocal() as db:
        _ph = db.get(User, _ph_id)
        _ph_tg = int(_ph.telegram_id) if _ph else 0
    await _pv_enter_resolved(
        update, context, tg_id, _ph_tg,
        f"نمای کاربر میکروتیک: {username} (بدون تلگرام)")


async def _show_pv_user_picker(update: Update, tg_id: int):
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ حالت نما فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only("admin"))
        return
    with SessionLocal() as db:
        recent = (db.query(User).filter(User.telegram_id > 0)
                  .order_by(User.id.desc()).limit(12).all())
        items = [(f"👤 {(u.first_name or u.username or 'کاربر')} "
                  f"(@{u.username} | {u.telegram_id})" if u.username
                  else f"👤 {(u.first_name or 'کاربر')} ({u.telegram_id})",
                  f"adm:pvu:{u.id}") for u in recent]
    rows = [[("🔍 جستجوی کاربر", "adm:pvusersearch")]]
    rows += [[(lbl, cb)] for lbl, cb in items]
    await safe_edit(update.callback_query,
                    "👁 نمای یک کاربر مشخص\n\n"
                    "کاربر را از فهرست زیر انتخاب کنید یا با «🔍 جستجوی کاربر» "
                    "بر اساس نام، نام کاربری، آیدی یا شماره موبایل پیدا کنید.\n"
                    "در این نما اقدامات واقعی‌اند؛ با «⏹ خروج از حالت نما» برمی‌گردید.",
                    reply_markup=menu(rows, "admin"))


async def _show_pv_mid_picker(update: Update, tg_id: int):
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ حالت نما فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only("admin"))
        return
    _mids = _pv_support_admin_rows()
    if not _mids:
        await safe_edit(update.callback_query,
                        "⚠️ مدیر میانی فعالی ثبت نشده است.",
                        reply_markup=back_only("admin"))
        return
    items = [(f"🧑‍💼 {nm or tgid} ({tgid})", f"adm:pvm:{aid}")
             for aid, tgid, nm in _mids]
    await safe_edit(update.callback_query,
                    "🧑‍💼 نمای یک مدیر میانی مشخص\n\n"
                    "پنل مدیریتِ محدودشده همان مدیر (فقط کاربران و رسیدهای خودش) "
                    "را می‌بینید و اقدامات واقعی‌اند؛ با «⏹ خروج از حالت نما» برمی‌گردید.",
                    reply_markup=list_keyboard(items, "admin"))


async def _clear_admin_chat(update: Update, context: ContextTypes.DEFAULT_TYPE, tg_id: int):
    """پاک‌کردن پیام‌های قبلی ربات در چت مدیر؛ پیام جاری پنل حفظ می‌شود."""
    if not is_admin(tg_id):
        return
    q = update.callback_query
    keep = getattr(getattr(q, "message", None), "message_id", None) if q else None
    await common.clear_admin_chat_history(context.bot, tg_id, keep_message_id=keep)


async def _show_pending_receipts(update: Update, tg_id: int, notice: str | None = None):
    if await _deny(update, tg_id, "receipts"):
        return
    admin_service.backfill_support_admins()
    _scope = _support_scope_id(tg_id)
    with SessionLocal() as db:
        receipts = db.query(PaymentReceipt).filter(
            PaymentReceipt.status == "pending").order_by(
            PaymentReceipt.id.desc()).limit(50).all()
        rows, lines = [], []
        for r in receipts:
            o = db.get(Order, r.order_id)
            u = db.get(User, r.user_id)
            # مدیر عادی: رسیدِ واریز به کارت خودش (کاربرانش با کارت اختصاصی او)
            # + کاربران بدون پشتیبان (فروش جدیدی که با تأییدش مال او می‌شود).
            # اگر پشتیبان کاربر کارت اختصاصی ندارد، واریز به کارت مدیر اصلی است
            # و فقط مدیر اصلی آن را بررسی می‌کند (نسخه 1.3.94).
            if _scope is not None and u:
                _sa2 = db.get(Admin, u.support_admin_id) if u.support_admin_id else None
                _owner = _sa2.id if (_sa2 and _sa2.is_active
                                     and (_sa2.card_number or "").strip()) else None
                if _owner is not None:
                    if _owner != _scope:
                        continue
                elif u.support_admin_id:
                    continue
            _sup = ""
            if u and u.support_admin_id:
                _sa = db.get(Admin, u.support_admin_id)
                if _sa:
                    _sup = f" — پشتیبان: {_sa.full_name or _sa.telegram_id}"
            _prod_name = "شارژ کیف پول"
            _amt = int(o.amount or 0) if o else 0
            _wu = int((o.commission_snapshot or {}).get("wallet_used_amount") or 0) if o else 0
            if o and o.product_id:
                _pr = db.get(Product, o.product_id)
                _prod_name = _pr.name if _pr else "محصول"
            # جزئیات مالی همیشه کنار رسید در فهرست مدیر هست (نسخه 1.3.165):
            # کسر از کیف پول یا عدم استفاده از آن + مبلغ کارت + مانده کیف پول.
            if _wu:
                _wbal156 = wallet_svc.get_balance(r.user_id) if r.user_id else 0
                _card_part = (f" — 💳 کسر از کیف پول: {rial(_wu)}"
                              f" — قابل پرداخت با کارت: {rial(_amt - _wu)}"
                              f" — مانده کیف پول: {rial(_wbal156)}")
            else:
                _card_part = (f" — 💳 از کیف پول استفاده نشده"
                              f" — قابل پرداخت با کارت: {rial(_amt)}")
            # کامنت اکانت تمدیدی کنار رسید نشان داده می‌شود (نسخه 1.3.152)
            _cmt_part152 = ""
            if o and o.account_id:
                _racc152 = db.get(UserAccount, o.account_id)
                _rcmt152 = str(getattr(_racc152, "comment", "") or "").strip() if _racc152 else ""
                if _rcmt152:
                    _cmt_part152 = f"\n   💬 کامنت: {_rcmt152}"
            lines.append(f"رسید #{r.id} — سفارش #{r.order_id} — 📦 {_prod_name} — "
                         f"💰 {rial(_amt)}{_card_part} — "
                         f"{(u.username if u else '') or (u.first_name if u else '') or ''}{_sup}{_cmt_part152}")
            rows.append([(f"✅ تأیید #{r.id}", f"receipt:{r.id}:a"),
                         (f"❌ رد #{r.id}", f"receipt:{r.id}:r")])
            if len(rows) >= 20:
                break
    _prefix = f"{notice}\n\n" if notice else ""
    if not rows:
        await safe_edit(update.callback_query,
                        _prefix + "✅ رسید در انتظار بررسی وجود ندارد.",
                        reply_markup=back_only("admin"))
        return
    await safe_edit(update.callback_query,
                    _prefix + "🧾 رسیدهای در انتظار:\n\n" + "\n".join(lines),
                    reply_markup=menu(rows, "admin"))


async def _show_reserve_accounts_admin(update: Update, tg_id: int):
    """فهرست اکانت‌های دارای «بسته رزرو» (نسخه 1.3.129)؛ مدیر میانی فقط مال کاربران خودش."""
    if await _deny(update, tg_id, "users"):
        return
    _scope = _support_scope_id(tg_id)
    with SessionLocal() as db:
        _servers129 = {s.id: s.name for s in db.query(MikroTikServer).all()}
        _q129 = (db.query(UserAccount, User, Product)
                 .outerjoin(User, User.id == UserAccount.user_id)
                 .outerjoin(Product, Product.id == UserAccount.reserve_product_id)
                 .filter(UserAccount.reserve_product_id.isnot(None)))
        if _scope is not None:
            _q129 = _q129.filter(User.support_admin_id == _scope)
        _q129 = _q129.order_by(UserAccount.expires_at.asc(), UserAccount.id.desc()).limit(100)
        _rows129 = _q129.all()
        _lines129, _btns129 = [], []
        for _a129, _u129, _rp129 in _rows129:
            _owner129 = (f"@{_u129.username}" if _u129 and _u129.username
                         else ((_u129.first_name or "") if _u129 else "بدون مالک"))
            _lines129.append(
                f"• {_a129.username} — {status_fa(_a129.status)} — مالک: {_owner129} — "
                f"🖥 {_servers129.get(_a129.server_id, '—')} — "
                f"📦 رزرو: {(_rp129.name if _rp129 else 'ثبت شده')} "
                f"({common.fmt_duration_days_e(_a129.reserve_duration_days or 0)}) — انقضا: {fmt_dt(_a129.expires_at)}")
            _btns129.append([(f"👤 {_a129.username} 📦", f"adm:acc:{_a129.id}")])
            if len(_btns129) >= 20:
                break
    if not _btns129:
        await safe_edit(update.callback_query,
                        "✅ اکانتی با «بسته رزرو» ثبت نشده است.",
                        reply_markup=back_only("admin"))
        return
    await safe_edit(update.callback_query,
                    f"📦 اکانت‌های دارای بسته رزرو ({len(_btns129)}):\n\n" + "\n".join(_lines129),
                    reply_markup=menu(_btns129, "admin"))


async def _show_my_card(update: Update, tg_id: int, notice: str | None = None):
    """صفحه «کارت پرداخت من» (نسخه 1.3.94): هر مدیر کارت اختصاصی خودش را ثبت می‌کند.

    کاربرانِ پشتیبانی‌شده توسط این مدیر، کارت او را می‌بینند و رسیدشان را خودش
    بررسی می‌کند؛ اگر کارتی ثبت نشده باشد کارت مدیر اصلی نمایش داده می‌شود.
    """
    if await _deny(update, tg_id):
        return
    card = admin_service.get_own_card(tg_id) or {}
    lines = ["💳 کارت پرداخت اختصاصی من\n"]
    if card.get("number"):
        lines.append(
            f"💳 شماره کارت: <code>{card['number']}</code>\n"
            f"👤 صاحب حساب: {card.get('holder') or '—'}\n"
            f"📝 یادداشت: {card.get('note') or '—'}\n\n"
            "کاربرانی که پشتیبان فروششان شما هستید، مبلغ را به این کارت واریز "
            "می‌کنند و رسیدشان توسط شما بررسی می‌شود.")
        rows = [
            [("✏️ تغییر شماره کارت", "adm:mycardnum")],
            [("✏️ تغییر صاحب حساب", "adm:mycardholder")],
            [("✏️ تغییر یادداشت پرداخت", "adm:mycardnote")],
            [("🗑 حذف کارت من", "adm:mycarddel")],
        ]
    else:
        lines.append(
            "کارت اختصاصی شما هنوز ثبت نشده است.\n\n"
            "کاربرانی که پشتیبان فروششان شما هستید، فعلاً کارت مدیر اصلی را "
            "می‌بینند و تأیید واریزشان با مدیر اصلی است. برای اینکه واریزها به "
            "کارت شما انجام شود و خودتان رسیدها را تأیید کنید، شماره کارتتان را ثبت کنید.")
        rows = [[("➕ ثبت شماره کارت من", "adm:mycardnum")]]
    text = ((notice + "\n\n") if notice else "") + "\n".join(lines)
    await safe_edit(update.callback_query, text, reply_markup=menu(rows, "admin"),
                    parse_mode="HTML")


async def _show_identity_requests(update: Update, tg_id: int):
    if await _deny(update, tg_id, "users"):
        return
    _scope = _support_scope_id(tg_id)
    try:
        _pending = [r for r in list_pending_identity_requests()
                    if _scope is None or r.get("requested_to_admin_id") == _scope]
    except Exception:  # noqa: BLE001
        await safe_edit(update.callback_query,
                        "⚠️ جدول درخواست‌های تأیید هویت در دیتابیس موجود نیست؛ "
                        "ربات را یک‌بار ری‌استارت کنید تا ساخته شود.",
                        reply_markup=back_only("admin"))
        return
    if not _pending:
        await safe_edit(update.callback_query,
                        "✅ درخواست تأیید هویت در انتظاری وجود ندارد.",
                        reply_markup=back_only("admin"))
        return
    _lines, _rows = [], []
    for _r in _pending:
        _lines.append(f"🪪 اکانت {_r['username']} — درخواست #{_r['id']}")
        _rows.append([(f"✅ تأیید {_r['username']}", f"adm:idvok:{_r['id']}"),
                      (f"❌ رد {_r['username']}", f"adm:idvno:{_r['id']}")])
    await safe_edit(update.callback_query,
                    "🪪 درخواست‌های تأیید هویت در انتظار:\n\n" + "\n".join(_lines),
                    reply_markup=menu(_rows, "admin"))


async def _review_identity(update: Update, context: ContextTypes.DEFAULT_TYPE,
                           request_id: int, approve: bool, tg_id: int):
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    try:
        r = await asyncio.to_thread(review_identity_request, request_id, tg_id, approve)
    except PermissionError as e:
        await safe_edit(q, f"⛔ {e}", reply_markup=back_only("admin"))
        return
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خطا در تنظیم رمز روی MikroTik: {e}",
                        reply_markup=back_only("admin"))
        return
    except ValueError as e:
        await safe_edit(q, f"⚠️ {e}", reply_markup=back_only("admin"))
        return
    if r.get("already"):
        await safe_edit(q, "این درخواست قبلاً بررسی شده است.",
                        reply_markup=back_only("admin"))
        return
    if approve and r.get("result") and r.get("user_telegram_id"):
        await common.deliver_account(
            context.bot, r["user_telegram_id"], r["result"], back="accounts",
            caption="✅ هویت شما تأیید شد — کانفیگ اکانت شما",
            intro_text=("✅ هویت شما توسط مدیر تأیید شد و قفل کانفیگ/یوزر/پسورد باز گردید:\n"
                        f"👤 {r['username']}"))
        await safe_edit(
            q, f"✅ هویت مالک اکانت {r['username']} تأیید شد و کانفیگ/یوزر/پسورد برای کاربر ارسال گردید.",
            reply_markup=back_only("admin"))
        return
    if r.get("user_telegram_id"):
        try:
            await context.bot.send_message(
                chat_id=r["user_telegram_id"],
                text=("❌ درخواست تأیید هویت شما توسط مدیر رد شد.\n"
                      "کانفیگ و رمز پس از انجام ۲ تمدید تحویل داده می‌شود؛ فعلاً فقط امکان تمدید فعال است."),
                reply_markup=common.result_keyboard(r["user_telegram_id"], "accounts"))
        except Exception:  # noqa: BLE001
            pass
    await safe_edit(q, f"❌ درخواست تأیید هویت اکانت {r.get('username')} رد شد.",
                    reply_markup=back_only("admin"))


_RECEIPT_PROVISION_TIMEOUT_SEC = 120


async def _review_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE,
                          receipt_id: int, act: str, tg_id: int):
    q = update.callback_query
    if await _deny(update, tg_id, "receipts"):
        return
    # بازخورد فوری روی همان پیام تا کلیک تأیید «هیچ‌کاری‌نکردن» به نظر نرسد؛
    # فعال‌سازی MikroTik برای خرید جدید چند ثانیه تا چند ده ثانیه طول می‌کشد (نسخه 1.3.174)
    try:
        await safe_edit(q, f"⏳ در حال بررسی رسید #{receipt_id} و فعال‌سازی سرویس روی MikroTik؛ لطفاً صبر کنید...",
                        reply_markup=back_only("admin"))
    except Exception:  # noqa: BLE001 — پیام پیشرفت نباید بررسی رسید را متوقف کند
        pass
    try:
        admin_service.backfill_support_admins()
    except Exception:  # noqa: BLE001 — به‌روزرسانی پشتیبان نباید تأیید رسید را متوقف کند
        pass
    with SessionLocal() as db:
        pr = db.get(PaymentReceipt, receipt_id)
        if not pr or pr.status != "pending":
            await _show_pending_receipts(update, tg_id, notice="این رسید قبلاً بررسی شده است.")
            return
        order = db.get(Order, pr.order_id)
        user = db.get(User, pr.user_id)
        if not order or not user:
            await _show_pending_receipts(
                update, tg_id,
                notice="⛔ سفارش یا کاربر این رسید در دیتابیس یافت نشد.")
            return
        admin_row = db.scalar(common.stmt_admin(tg_id))
        reviewer_id = admin_row.id if admin_row else None
        # مدیر عادی فقط رسیدِ واریز به کارت خودش (پشتیبان فروش کاربر با کارت
        # اختصاصی ثبت‌شده) یا رسید کاربر بدون پشتیبان را بررسی می‌کند؛ اگر
        # پشتیبان کارت اختصاصی نداشته باشد واریز به کارت مدیر اصلی است و
        # فقط مدیر اصلی تأیید می‌کند (نسخه 1.3.94).
        _scope = _support_scope_id(tg_id)
        if _scope is not None:
            _sa2 = db.get(Admin, user.support_admin_id) if user.support_admin_id else None
            _owner = _sa2.id if (_sa2 and _sa2.is_active
                                 and (_sa2.card_number or "").strip()) else None
            if _owner is not None and _owner != _scope:
                await _show_pending_receipts(
                    update, tg_id, notice="⛔ این واریز به کارت مدیر دیگری انجام شده است.")
                return
            if _owner is None and user.support_admin_id:
                await _show_pending_receipts(
                    update, tg_id,
                    notice="⛔ این واریز به کارت مدیر اصلی انجام شده است؛ فقط مدیر اصلی می‌تواند آن را تأیید کند.")
                return
        user_tg, user_id, order_id, amount = (
            user.telegram_id, user.id, order.id, order.amount)
        is_charge = order.product_id is None
        already_credited = db.scalar(select(WalletTransaction.id).where(
            WalletTransaction.ref_type == "receipt",
            WalletTransaction.ref_id == receipt_id,
            WalletTransaction.user_id == user_id)) is not None

        if act == "r":
            pr.status, pr.reviewed_by = "rejected", reviewer_id
            pr.note = "رسید نامعتبر تشخیص داده شد."
            order.status = "rejected"
            db.commit()
            # بازگشت کسر اختیاری از کیف پول خریدار (اگر در پرداخت کارت‌به‌کارت ثبت شده باشد)
            try:
                refund_wallet_deduction(order_id)
            except Exception:  # noqa: BLE001 — رد رسید نباید به‌خاطر بازگشت کیف پول متوقف شود
                pass
            try:
                await context.bot.send_message(
                    chat_id=user_tg,
                    text="❌ رسید شما تأیید نشد. در صورت واریز، با پشتیبانی در تماس باشید.",
                    reply_markup=common.result_keyboard(user_tg, "main"))
            except Exception:  # noqa: BLE001 — اطلاع کاربر نباید مدیر را از لیست رسیدها بیرون کند
                pass
            await _show_pending_receipts(
                update, tg_id, notice=f"❌ رسید #{receipt_id} رد شد.")
            return

    if is_charge:
        try:
            if not already_credited:
                wallet_svc.credit(user_id, amount, "receipt", receipt_id)
            mark_paid(order_id, paid_by=tg_id)
            with SessionLocal() as db:
                pr = db.get(PaymentReceipt, receipt_id)
                if pr:
                    pr.status = "approved"
                    pr.reviewed_by = reviewer_id
                    db.commit()
        except Exception as e:  # noqa: BLE001 — علت دقیق خطا به مدیر نمایش داده شود (نسخه 1.3.173)
            await _show_pending_receipts(
                update, tg_id,
                notice=f"⚠️ ثبت نهایی رسید #{receipt_id} خطا داد؛ رسید همچنان در انتظار است و می‌توانید دوباره تأیید کنید:\n{e}")
            return
        try:
            await context.bot.send_message(
                chat_id=user_tg, text=f"✅ کیف پول شما به مبلغ {rial(amount)} شارژ شد.",
                reply_markup=common.result_keyboard(user_tg, "wallet"))
        except Exception:  # noqa: BLE001
            pass
        _ok_notice173 = f"✅ رسید #{receipt_id} تأیید شد و کیف پول شارژ شد."
        try:
            await _show_pending_receipts(update, tg_id, notice=_ok_notice173)
        except Exception:  # noqa: BLE001 — خطای نمایش فهرست نباید تأیید انجام‌شده را خطادار نشان دهد
            await safe_edit(q, _ok_notice173, reply_markup=back_only("admin"))
        return

    # سفارش محصول: ابتدا پروویژنینگ (بدون پرداخت پورسانت/شارژ در صورت خطای سرور)
    result = None
    for _prov_attempt176 in range(2):
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(provision_order, order_id),
                timeout=_RECEIPT_PROVISION_TIMEOUT_SEC)
            break
        except TimeoutError:
            await _show_pending_receipts(
                update, tg_id,
                notice=f"⏳ فعال‌سازی رسید #{receipt_id} روی MikroTik طول کشید و کامل نشد؛ رسید همچنان در انتظار است. اتصال سرور را بررسی کنید و دوباره تأیید بزنید.")
            return
        except Exception as e:  # noqa: BLE001 — MikroTikClientError و هر خطای دیگر پروویژنینگ (نسخه 1.3.173)
            # تایم‌اوت اتصال روی لینک پرتردد گذرا است؛ کل پروویژنینگ یک بار دیگر تلاش شود (نسخه 1.3.176)
            _is_timeout176 = ("timed out" in str(e).lower() or "timeout" in str(e).lower())
            if _prov_attempt176 == 0 and _is_timeout176:
                await asyncio.sleep(5)
                continue
            await _show_pending_receipts(
                update, tg_id,
                notice=f"⚠️ فعال‌سازی سرویس ناموفق بود، رسید همچنان در انتظار است:\n{e}")
            return
    try:
        if not already_credited:
            wallet_svc.credit(user_id, amount, "receipt", receipt_id)
        mark_paid(order_id, paid_by=tg_id)
        with SessionLocal() as db:
            pr = db.get(PaymentReceipt, receipt_id)
            if pr:
                pr.status = "approved"
                pr.reviewed_by = reviewer_id
                db.commit()
    except Exception as e:  # noqa: BLE001 — سرویس فعال شده؛ ثبت نهایی با تأیید دوباره کامل می‌شود
        await _show_pending_receipts(
            update, tg_id,
            notice=f"⚠️ سرویس فعال شد ولی ثبت نهایی رسید #{receipt_id} خطا داد؛ رسید در انتظار ماند و با تأیید دوباره کامل می‌شود:\n{e}")
        return
    expiry = fmt_dt(result.get("expires_at"))
    _uname173 = str(result.get("username") or "")
    _pass173 = str(result.get("password") or "")
    # به‌محض تأیید مدیر: پیام «پرداخت تأیید شد» + یوزر/پسورد جدا (قابل کپی) + فایل کانفیگ
    # برای کاربر فرستاده می‌شود؛ خطای ارسال هرکدام مانع بقیه نمی‌شود.
    try:
        await common.deliver_account(
            context.bot, user_tg, result,
            intro_text=PAYMENT_APPROVED.format(username=_uname173, expiry=expiry),
            with_credentials=not common.credentials_locked(result))
    except Exception:  # noqa: BLE001 — تحویل کاربر نباید تأیید ثبت‌شده را خراب کند
        pass
    # مدیر در همان صفحه رسیدها می‌ماند تا رسیدهای بعدی را پشت سر هم بررسی کند؛
    # نتیجه این رسید بالای لیست به‌روز شده نمایش داده می‌شود.
    _ok_notice173 = (f"✅ رسید #{receipt_id} تأیید و سرویس فعال شد.\n"
                     f"نام کاربری: {_uname173}\n🔑 رمز عبور: {_pass173}\nانقضا: {expiry}")
    try:
        await _show_pending_receipts(update, tg_id, notice=_ok_notice173)
    except Exception:  # noqa: BLE001 — خطای نمایش فهرست نباید تأیید انجام‌شده را خطادار نشان دهد
        await safe_edit(q, _ok_notice173, reply_markup=back_only("admin"))


# ---------------------------------------------------------------------------
# محصولات
# ---------------------------------------------------------------------------
PROD_FIELD_FA = {
    "name": "نام محصول", "price": "قیمت (تومان)", "duration_days": "مدت (ماه)",
    "volume_gb": "حجم (گیگابایت)",
    "um_profile_name": "پروفایل MikroTik (نام دقیق در UM)",
    "description": "توضیحات", "sort": "ترتیب نمایش",
}
PROD_NEW_STEPS = [
    ("duration_months",
     "⏱ تعداد ماه اعتبار را ارسال کنید (هر ماه = ۳۰ روز؛ فقط عدد صحیح مثبت، "
     "مثلاً 4 یعنی 120 روز):\n\n"
     "نام و قیمت محصول خودکار از روی مدت/حجم و فرمول قیمت (هر گیگ + هزینه "
     "ماهانه سرور) ساخته می‌شود و از شما پرسیده نمی‌شود."),
    ("volume_gb",
     "📶 حجم را به گیگابایت ارسال کنید (فقط عدد صحیح مثبت):\n"
     "پروفایل MikroTik مناسبِ همین مدت و حجم هم خودکار پیدا یا ساخته می‌شود؛ "
     "از شما پرسیده نمی‌شود."),
]


def _prod_new_profile_server_keyboard():
    """کیبورد انتخاب سرور برای خواندن پروفایل‌های UM در مرحله ساخت محصول."""
    rows = [[(f"🖥 {sv.name} ({sv.host})", f"adm:prodnewsrv:{sv.id}")]
            for sv in admin_service.list_servers() if sv.is_active]
    rows.append([("✍️ ورود دستی نام پروفایل", "adm:prodnewprofmanual")])
    rows.append([("🧹 ساخت خودکار ربات (بدون پروفایل اختصاصی)", "adm:prodnewprofauto")])
    return menu(rows, "adm:products")


async def _prod_new_initial_profile_markup():
    """لیست مستقیم پروفایل‌های اولین سرور فعال (مثل پیكر پروفایل اکانت تست)."""
    _foot = [[("✍️ ورود دستی نام پروفایل", "adm:prodnewprofmanual")],
             [("🧹 ساخت خودکار ربات (بدون پروفایل اختصاصی)", "adm:prodnewprofauto")],
             [("🖥 انتخاب سرور دیگر", "adm:prodnewprofback")]]
    _servers = [sv for sv in admin_service.list_servers() if sv.is_active]
    if not _servers:
        return menu(_foot, "adm:products"), None
    try:
        _names = await asyncio.to_thread(um.list_um_profiles, _servers[0].id)
    except Exception:  # noqa: BLE001 — در خطا انتخاب سرور/ورود دستی نشان داده می‌شود
        return _prod_new_profile_server_keyboard(), None
    _rows = [[(f"🔗 {_n[:45]}", f"adm:prodnewprof:{_n}")]
             for _n in _names
             if len(_n.encode("utf-8")) + len("adm:prodnewprof:") <= 64]
    return menu(_rows + _foot, "adm:products"), _servers[0].name


def _create_product_from_new_buf(buf: dict, profile_name):
    """ساخت محصول از بافر مراحل ساخت؛ نام و قیمت خودکار (نسخه 1.3.142).

    نام از مدت/حجم («4 ماه - 30 گیگ») و قیمت از فرمول پنل مدیریت
    (هر گیگ + هزینه ماهانه سرور) ساخته می‌شود؛ از مدیر پرسیده نمی‌شود.
    مدت ورودی به ماه است و روز ذخیره می‌شود (هر ماه = ۳۰ روز؛ نسخه 1.3.145).
    """
    _prof = (profile_name or "").strip()
    _duration = admin_service.duration_months_to_days(
        buf.get("duration_months", buf.get("duration_days")), "مدت (ماه)")
    # ماه و حجم فقط عدد صحیح مثبت‌اند (نسخه 1.3.148)
    _vol_bytes = admin_service.parse_positive_int(buf["volume_gb"], "حجم (گیگابایت)") * 1024**3
    if _prof in ("-", ""):
        # ساخت خودکار ربات: نام توکنی از روی مدت/حجم (مثل 120d-30g)؛ پروفایل و
        # لیمیتیشنش بعد از ساخت محصول روی سرور ساخته می‌شوند (نسخه 1.3.143).
        _prof = admin_service.um_profile_token_name(_duration, _vol_bytes)
    data = {
        "name": admin_service.um_profile_display_name(_duration, _vol_bytes),
        "price": admin_service.um_profile_price_toman(_duration, _vol_bytes) * 10,
        "duration_days": _duration,
        "volume_bytes": _vol_bytes,
        "um_profile_name": _prof,
    }
    return admin_service.create_product(data)


async def _ensure_created_product_profile(p, buf: dict) -> bool:
    """ساخت خودکار پروفایل/لیمیتیشن محصول تازه‌ساخته روی MikroTik (نسخه 1.3.143).

    اگر پروفایل روی سرور هدف (سرور انتخاب‌شده در فلو یا اولین سرور فعال)
    نبود، با حجم/مدت محصول ساخته می‌شود؛ اگر بود، سرعت لیمیتیشنش هم
    استاندارد محصول (7M/7M) می‌شود (نسخه 1.3.146). بهترین تلاش: خطای اتصال
    ساخت محصول را خراب نمی‌کند (موقع اولین فروش هم خودکار ساخته می‌شود).
    True یعنی پروفایل روی سرور هست/ساخته شد.
    """
    _prof = (getattr(p, "um_profile_name", None) or "").strip()
    if not _prof:
        return True
    _sid = int((buf or {}).get("_profile_server_id") or 0)
    if not _sid:
        _act = [sv for sv in admin_service.list_servers() if sv.is_active]
        if not _act:
            return False
        _sid = int(_act[0].id)
    try:
        _names = await asyncio.to_thread(um.list_um_profiles, _sid)
        if _prof in _names:
            try:
                # پروفایل موجود: هم سرعت 7M/7M و هم حجم دقیق محصول روی لیمیتیشنش
                # اصلاح می‌شود تا transfer-limit میکروتیک با محصول یکی باشد (1.3.147)
                await asyncio.to_thread(
                    um.ensure_profile_rates, _sid, _prof,
                    volume_bytes=int(p.volume_bytes or 0))
            except Exception:  # noqa: BLE001 — اصلاح سرعت/حجم در فروش/سینک بعدی هم انجام می‌شود
                pass
            return True
        await asyncio.to_thread(
            um.ensure_profile_exact, _sid, _prof,
            int(p.volume_bytes or 0), f"{int(p.duration_days or 30)}d")
        return True
    except Exception:  # noqa: BLE001 — ساخت محصول نباید به‌خاطر سرور خراب شود
        return False


async def _resolve_product_profile_for_new(buf: dict) -> str:
    """پیدا/ساخت خودکار پروفایل UM محصول جدید از روی مدت+حجم (نسخه 1.3.144).

    در لیست پروفایل‌های سرور (Validity + Transfer Limit لیمیتیشن لینک‌شده، با
    پارس اسم به‌عنوان جایگزین) دنبال پروفایل هم‌مدت/هم‌حجم می‌گردد؛ اگر بود
    همان انتخاب می‌شود و اگر نبود پروفایل توکنی (مثل 120d-30g) با لیمیتیشن و
    لینکش همان لحظه روی سرور ساخته می‌شود. از مدیر هیچ سؤالی پرسیده نمی‌شود.
    در خطای خواندن سرور، نام توکنی برمی‌گردد و موقع اولین فروش ساخته می‌شود.
    """
    try:
        _duration = admin_service.duration_months_to_days(
            buf.get("duration_months", buf.get("duration_days")), "مدت (ماه)")
        _vol = admin_service.parse_positive_int(buf.get("volume_gb"), "حجم (گیگابایت)") * 1024**3
    except Exception:  # noqa: BLE001 — اعتبارسنجی عددی در ساخت محصول انجام می‌شود
        return ""
    _token = admin_service.um_profile_token_name(_duration, _vol)
    _sid = int((buf or {}).get("_profile_server_id") or 0)
    if not _sid:
        _act = [sv for sv in admin_service.list_servers() if sv.is_active]
        if not _act:
            return _token
        _sid = int(_act[0].id)
    try:
        _rows = await asyncio.to_thread(um.list_um_profiles_detailed, _sid)
    except Exception:  # noqa: BLE001 — موقع فروش ساخته می‌شود
        return _token

    def _gbkey(v) -> int:
        _v = int(v or 0)
        return int(_v / 1024**3 + 0.5) if _v else 0

    _match = None
    for _r in _rows or []:
        _parsed = admin_service.parse_um_profile_name(_r.get("name") or "")
        if _r.get("validity_seconds"):
            _days = max(1, -(-int(_r["validity_seconds"]) // 86400))
        elif _parsed.get("days"):
            _d = float(_parsed["days"])
            _days = max(1, int(_d) if _d == int(_d) else int(_d) + 1)
        else:
            continue
        _rvol = int(_r.get("transfer_limit") or 0)
        if not _rvol and _parsed.get("gb"):
            _rvol = int(float(_parsed["gb"]) * 1024**3)
        if _days == int(_duration) and _gbkey(_rvol) == _gbkey(_vol):
            if str(_r.get("name") or "") == _token:
                _match = _token
                break
            if _match is None:
                _match = str(_r.get("name") or "")
    if _match:
        return _match
    try:
        await asyncio.to_thread(
            um.ensure_profile_exact, _sid, _token, _vol,
            f"{max(1, int(_duration))}d")
    except Exception:  # noqa: BLE001 — موقع اولین فروش ساخته می‌شود
        pass
    return _token


def _product_new_success_text(p) -> str:
    return (f"✅ محصول «{p.name}» ساخته شد (شناسه {p.id}).\n"
            f"💰 قیمت (فرمول خودکار): {rial(p.price)}"
            + (f"\n🔗 پروفایل MikroTik: {p.um_profile_name}" if p.um_profile_name else ""))


def _prod_new_buf(context):
    st = common.get_state(context)
    if not st or st.get("kind") not in ("adm_prod_new", "adm_prod_new_profile"):
        return None
    return dict(st.get("buf") or {})


async def _finish_product_new_callback(q, context, buf: dict, profile_name):
    clear_state(context)
    try:
        p = _create_product_from_new_buf(buf, profile_name)
    except ValueError as e:
        await safe_edit(q, f"⚠️ {e}", reply_markup=back_only("adm:products"))
        return
    _built143 = await _ensure_created_product_profile(p, buf)
    _txt143 = _product_new_success_text(p)
    if p.um_profile_name and not _built143:
        _txt143 += "\n⚠️ ساخت پروفایل روی MikroTik انجام نشد؛ هنگام اولین فروش خودکار ساخته می‌شود."
    await safe_edit(q, _txt143, reply_markup=back_only(f"adm:prod:{p.id}"))


async def _confirm_delete_order(update: Update, tg_id: int, oid: int,
                              ok_data: str, back_data: str) -> bool:
    """صفحه تأیید حذف سفارش (فقط مدیر اصلی)؛ حذف واقعی در مسیر تأیید انجام می‌شود."""
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query, "⛔ حذف سفارش فقط برای مدیر اصلی است.",
                        reply_markup=back_only(back_data))
        return True
    if await _deny(update, tg_id, "orders"):
        return True
    o = admin_service.get_order_summary(oid)
    if not o:
        await safe_edit(update.callback_query, "⚠️ سفارش یافت نشد.",
                        reply_markup=back_only(back_data))
        return True
    _txt = (f"🧾 سفارش #{o['id']}\n📦 محصول: {o['product']}\n💰 مبلغ: {rial(o['amount'])}\n"
            f"وضعیت: {status_fa(o['status'])} — کاربر #{o['user_tg'] or '—'}\n\n"
            "⚠️ <b>حذف سفارش</b>: رکورد سفارش و پرداخت/رسید/پورسانت وابسته‌اش حذف می‌شود "
            "و قابل برگشت نیست؛ موجودی کیف پول و اکانت ساخته‌شده با این سفارش حذف نمی‌شوند.")
    await safe_edit(update.callback_query, _txt,
                    reply_markup=menu([[("✅ بله، حذف شود", ok_data)]], back_data),
                    parse_mode="HTML")
    return True


async def _show_product_orders_admin(update: Update, tg_id: int, pid: int, page: int = 1):
    """فهرست سفارش‌های یک محصول؛ حذف هر سفارش فقط برای مدیر اصلی (با ماندن در فهرست)."""
    if await _deny(update, tg_id, "products"):
        return
    data = admin_service.list_product_orders(pid, page, 10)
    if not data:
        await safe_edit(update.callback_query, "⚠️ محصول یافت نشد.",
                        reply_markup=back_only("adm:products"))
        return
    lines = [f"📦 {data['product']}",
             f"🧾 سفارش‌های این محصول: {data['total']} — صفحه {data['page']} از {data['pages']}", ""]
    if not data["items"]:
        lines.append("• سفارشی برای این محصول ثبت نشده است.")
    rows = []
    for o in data["items"]:
        lines.append(f"#{o['id']} — @{o['user_tg'] or '—'} — {rial(o['amount'])} — "
                     f"{method_fa(o['method'])} — {status_fa(o['status'])} — {fmt_dt(o['created_at'])}")
        if _is_super_admin(tg_id):
            rows.append([(f"🗑 حذف سفارش #{o['id']}",
                          f"adm:prodorddel:{o['id']}:{data['product_id']}:{data['page']}")])
    if data["pages"] > 1:
        _nav = []
        if data["page"] > 1:
            _nav.append(("⏮ صفحه قبل",
                         f"adm:prodords:{data['product_id']}:{data['page'] - 1}"))
        if data["page"] < data["pages"]:
            _nav.append(("⏭ صفحه بعد",
                         f"adm:prodords:{data['product_id']}:{data['page'] + 1}"))
        if _nav:
            rows.append(_nav)
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=menu(rows, f"adm:prod:{data['product_id']}"))


async def _sync_rate_prompt_admin(update: Update, context, tg_id: int, kind: str):
    """پرسیدن یکی از نرخ‌های فرمول قیمت پروفایل UM (نسخه 1.3.137؛ فقط مدیر اصلی)."""
    q = update.callback_query
    if await _deny(update, tg_id, "products"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ تغییر نرخ‌های فرمول قیمت فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:prodsync"))
        return
    _is_gb = (kind == "gb")
    set_state(context, "adm_sync_rate_gb" if _is_gb else "adm_sync_rate_month")
    _per_gb, _monthly = admin_service.um_profile_rates()
    _cur = _per_gb if _is_gb else _monthly
    _label = "قیمت هر گیگ (تومان)" if _is_gb else "هزینه ماهانه سرور (تومان)"
    _hint = ("مبلغ جدید هر گیگ به تومان را ارسال کنید (مثلاً 5000):" if _is_gb
             else "مبلغ جدید هزینه ماهانه سرور به تومان را ارسال کنید (مثلاً 30000):")
    await safe_edit(q, _cur_line(_label, f"{int(_cur):,} تومان") + f"💰 {_hint}",
                    reply_markup=back_only("adm:prodsync"))


async def _prodsync_server_picker_admin(update: Update, tg_id: int):
    """انتخاب سرور برای همگام‌سازی پروفایل‌های UM به محصول (نسخه 1.3.137)."""
    q = update.callback_query
    if await _deny(update, tg_id, "products"):
        return
    _servers = [sv for sv in admin_service.list_servers() if sv.is_active]
    if not _servers:
        await safe_edit(q, "⚠️ سرور فعالی وجود ندارد؛ اول از بخش سرورها اضافه کنید.",
                        reply_markup=back_only("adm:products"))
        return
    _items = [(f"🛰 {sv.name} ({sv.host})", f"adm:prodsyncsrv:{sv.id}") for sv in _servers]
    _per_gb, _monthly = admin_service.um_profile_rates()
    _rows = [[_it] for _it in _items]
    _rows.append([(f"💰 قیمت هر گیگ: {int(_per_gb):,} تومان", "adm:syncrategb")])
    _rows.append([(f"🗓 هزینه ماهانه سرور: {int(_monthly):,} تومان", "adm:syncratemonth")])
    await safe_edit(
        q,
        "🛰 همگام‌سازی خودکار محصولات از پروفایل‌های MikroTik\n\n"
        "سرور را انتخاب کنید؛ پروفایل‌های User Manager خوانده می‌شوند، برای هر پروفایلی "
        "که هنوز در ربات نیست محصول ساخته می‌شود و قیمت محصولات موجودِ اشتباه اصلاح می‌شود.\n"
        f"فرمول قیمت فعلی: هر گیگ {int(_per_gb):,} تومان + هر ماه {int(_monthly):,} تومان.",
        reply_markup=menu(_rows, "adm:products"))


async def _prodsync_preview_admin(update: Update, tg_id: int, sid: int):
    """پیش‌نمایش پروفایل‌های UM سرور و قیمت محاسبه‌شده هرکدام (نسخه 1.3.137)."""
    q = update.callback_query
    if await _deny(update, tg_id, "products"):
        return
    try:
        _items = await asyncio.to_thread(admin_service.preview_um_profiles, sid)
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خواندن پروفایل‌ها از MikroTik ناموفق بود:\n{e}",
                        reply_markup=back_only("adm:prodsync"))
        return
    _srv = admin_service.get_server(sid)
    _srv_name = _srv.name if _srv else f"#{sid}"
    if not _items:
        await safe_edit(q, f"⚠️ روی سرور «{_html.escape(str(_srv_name))}» پروفایل User Manager پیدا نشد.",
                        reply_markup=back_only("adm:prodsync"))
        return
    _lines = [f"🛰 پروفایل‌های سرور «{_html.escape(str(_srv_name))}» ({len(_items)} مورد یکتا):\n"]
    _new_count = 0
    _fix_count = 0
    _dup_count = 0
    _rename_count = 0
    _rate_fix_count = 0
    _vol_fix_count147 = 0
    for _it in _items:
        _st = "✅ موجود" if _it["exists"] else "🆕 جدید"
        if not _it["exists"]:
            _new_count += 1
        _disp = _it.get("display_name") or _it["name"]
        _prof = f" (پروفایل MikroTik: {_it['name']})" if _it["name"] != _disp else ""
        _rate = f" — سرعت {_it['rate']}" if _it.get("rate") else ""
        if _it.get("rate_fix_needed"):
            _rate_fix_count += 1
            _rate = f" — ⚠️ سرعت فعلی {_it.get('rate') or '—'} ← صحیح: 7M/7M"
        _vol_note147 = ""
        if _it.get("volume_fix_needed"):
            _vol_fix_count147 += 1
            _vol_note147 = (f" — ⚠️ حجم لیمیتیشن ← صحیح: "
                            f"{fmt_bytes(int(_it.get('volume_target_bytes') or 0))}")
        _fix = ""
        if _it.get("fix_needed"):
            _fix_count += 1
            _fix = (f" — ⚠️ قیمت فعلی: {toman(_it.get('current_price_rial') or 0)}"
                    f" ← صحیح: {int(_it['price_toman']):,} تومان")
        if _it.get("rename_needed"):
            _rename_count += 1
            _fix += " — ✏️ نام فارسی می‌شود"
        _merged = ""
        if _it.get("duplicate_profiles"):
            _merged = (" — 🔁 پروفایل تکراری ادغام می‌شود: "
                       + "، ".join(_it["duplicate_profiles"]))
        _dupprod = ""
        if _it.get("duplicate_products"):
            _dup_count += len(_it["duplicate_products"])
            _dupprod = (" — 🗑 محصول تکراری حذف می‌شود: "
                        + "، ".join(str(_d.get("name") or "") for _d in _it["duplicate_products"]))
        _hidden_note = ""
        if not _it.get("user_visible", True):
            _hidden_note = " — 👁‍🗨 به کاربر نمایش داده نمی‌شود (زیر ۱ ماه یا نامحدود)"
        _lines.append(f"{_st} {_disp}{_prof} — {int(_it['price_toman']):,} تومان{_rate}{_vol_note147}{_fix}{_merged}{_dupprod}{_hidden_note}")
    _txt = "\n".join(_lines)
    if len(_txt) > 3400:
        _txt = _txt[:3400] + "\n… (ادامه در دکمه‌های زیر نیست؛ همه موارد در ایجاد لحاظ می‌شوند)"
    _rows = []
    if _new_count or _fix_count or _dup_count or _rename_count or _rate_fix_count or _vol_fix_count147:
        _parts = []
        if _new_count:
            _parts.append("ساخت جدیدها")
        if _fix_count:
            _parts.append("اصلاح قیمت‌ها")
        if _rate_fix_count:
            _parts.append("اصلاح سرعت‌ها")
        if _vol_fix_count147:
            _parts.append("اصلاح حجم‌ها")
        if _rename_count:
            _parts.append("تبدیل نام‌ها")
        if _dup_count:
            _parts.append("حذف تکراری‌ها")
        _lbl = "✅ " + " + ".join(_parts)
        _rows = [[(_lbl, f"adm:prodsyncall:{sid}")]]
    await safe_edit(q, _txt, reply_markup=menu(_rows, "adm:products"))


async def _prodsync_all_admin(update: Update, tg_id: int, sid: int):
    """ایجاد محصولات ربات از پروفایل‌های جدید UM سرور (نسخه 1.3.137)."""
    q = update.callback_query
    if await _deny(update, tg_id, "products"):
        return
    await safe_edit(q, "🔄 در حال خواندن پروفایل‌ها و ساخت محصولات روی سرور… لطفاً صبر کنید.",
                    reply_markup=back_only("adm:products"))
    try:
        _res = await asyncio.to_thread(admin_service.import_um_profiles, sid)
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ همگام‌سازی ناموفق بود:\n{e}",
                        reply_markup=back_only("adm:products"))
        return
    _lines = [f"✅ همگام‌سازی انجام شد — سرور #{sid}"]
    if _res["created"]:
        _lines.append(f"\n🆕 محصولات ساخته‌شده ({len(_res['created'])}):")
        for _c in _res["created"]:
            _prof_c = (f" (پروفایل: {_c.get('profile')})"
                       if _c.get("profile") and _c.get("profile") != _c["name"] else "")
            _lines.append(f"• {_c['name']} — {int(_c['price_toman']):,} تومان{_prof_c}")
    else:
        _lines.append("\nمحصول جدیدی ساخته نشد؛ همه پروفایل‌ها از قبل در ربات بودند.")
    if _res.get("fixed"):
        _lines.append(f"\n🔧 قیمت‌های اصلاح‌شده ({len(_res['fixed'])}):")
        for _f in _res["fixed"]:
            _lines.append(f"• {_f['name']}: {toman(_f.get('from_rial') or 0)}"
                          f" ← {int(_f['to_toman']):,} تومان")
    if _res.get("rate_fixed"):
        _lines.append(f"\n🚦 سرعت‌های اصلاح‌شده روی MikroTik ({len(_res['rate_fixed'])}):")
        for _rf in _res["rate_fixed"]:
            _lines.append(f"• {_rf['name']} — پروفایل {_rf.get('profile')} — لیمیت {_rf.get('limitation')} ← 7M/7M")
    if _res.get("rate_errors"):
        _lines.append(f"\n⚠️ اصلاح سرعت ناموفق بود ({len(_res['rate_errors'])}):")
        for _re146 in _res["rate_errors"]:
            _lines.append(f"• {_re146.get('name')} ({_re146.get('profile')}): {_re146.get('error')}")
    if _res.get("volume_fixed"):
        _lines.append(f"\n📦 حجم‌های اصلاح‌شده روی MikroTik ({len(_res['volume_fixed'])}):")
        for _vf147 in _res["volume_fixed"]:
            _lines.append(f"• {_vf147['name']} — پروفایل {_vf147.get('profile')} — لیمیت {_vf147.get('limitation')} ← {fmt_bytes(int(_vf147.get('volume_bytes') or 0))}")
    if _res.get("volume_errors"):
        _lines.append(f"\n⚠️ اصلاح حجم ناموفق بود ({len(_res['volume_errors'])}):")
        for _ve147 in _res["volume_errors"]:
            _lines.append(f"• {_ve147.get('name')} ({_ve147.get('profile')}): {_ve147.get('error')}")
    if _res.get("renamed"):
        _lines.append(f"\n✏️ نام‌های تبدیل‌شده به فارسی ({len(_res['renamed'])}):")
        for _r in _res["renamed"]:
            _lines.append(f"• {_r.get('from')} ← {_r.get('to')}")
    if _res.get("removed_duplicates"):
        _lines.append(f"\n🗑 تکراری‌های حذف‌شده ({len(_res['removed_duplicates'])}):")
        for _d in _res["removed_duplicates"]:
            _how = "حذف شد" if _d.get("mode") == "deleted" else "غیرفعال شد (سابقه دارد)"
            _lines.append(f"• {_d.get('name')} — {_how}")
    if _res.get("merged"):
        _lines.append(f"\n🔁 پروفایل‌های تکراری ادغام‌شده ({len(_res['merged'])}):")
        for _m in _res["merged"]:
            _lines.append(f"• {_m.get('name')}: {'، '.join(_m.get('profiles') or [])}")
    if _res["skipped"]:
        _lines.append(f"\n✅ از قبل موجود ({len(_res['skipped'])}): " + "، ".join(_res["skipped"][:12]))
    await safe_edit(q, "\n".join(_lines), reply_markup=back_only("adm:products"))


async def _show_products_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "products"):
        return
    products = admin_service.admin_visible_products(admin_service.list_products())
    items = []
    for p in products:
        _lname = (admin_service.canonical_product_name(
            p.name, p.duration_days, p.volume_bytes) or p.name)
        items.append((f"{'✅' if p.is_active else '⏸'} {_lname} — {rial(p.price)}",
                      f"adm:prod:{p.id}"))
    items.append(("➕ محصول جدید", "adm:prodnew"))
    items.append(("🛰 همگام‌سازی از پروفایل‌های MikroTik", "adm:prodsync"))
    items.append(("✏️ یکدست‌سازی نام همه محصولات", "adm:prodnamesnorm"))
    items.append(("💰 تغییر دسته‌جمعی قیمت همه محصولات", "adm:prodpricebulk"))
    await safe_edit(update.callback_query, "📦 مدیریت محصولات:",
                    reply_markup=list_keyboard(items, "admin", cols=1))


async def _prod_names_norm_admin(update: Update, tg_id: int):
    """یکدست‌سازی نام همه محصولات به فرم «1 ماه - 20 گیگ» (نسخه 1.3.139)."""
    q = update.callback_query
    if await _deny(update, tg_id, "products"):
        return
    _res = await asyncio.to_thread(admin_service.normalize_product_names)
    if _res["renamed"]:
        _lines = [f"✏️ نام محصولات یکدست شد ({_res['total']} محصول):"]
        for _r in _res["renamed"]:
            _lines.append(f"• {_r['from']} ← {_r['to']}")
        _txt = "\n".join(_lines)
        if len(_txt) > 3400:
            _txt = _txt[:3400] + "\n…"
    else:
        _txt = "✅ همه نام محصولات از قبل یکدست‌اند («1 ماه - 20 گیگ»)."
    await safe_edit(q, _txt, reply_markup=back_only("adm:products"))


async def _show_product_detail(update: Update, tg_id: int, pid: int):
    if await _deny(update, tg_id, "products"):
        return
    p = admin_service.get_product(pid)
    if not p:
        await safe_edit(update.callback_query, "⚠️ محصول یافت نشد.",
                        reply_markup=back_only("adm:products"))
        return
    text = (f"📦 {common.product_display_name(p)}\n\n💰 قیمت: {rial(p.price)}\n⏱ مدت: {common.fmt_duration_days(p.duration_days)}\n"
            f"📶 حجم: {fmt_bytes(p.volume_bytes)}\n"
            f"🔗 پروفایل MikroTik: {p.um_profile_name or '— (ساخت خودکار توسط ربات)'}\n"
            f"وضعیت: {'فعال' if p.is_active else 'غیرفعال'}\n📝 {p.description or '—'}")
    rows = [[(f"✏️ {PROD_FIELD_FA[f]}", f"adm:prodedit:{p.id}:{f}")]
            for f in PROD_FIELD_FA]
    rows.append([("📋 انتخاب پروفایل از سرور", f"adm:prodprofiles:{p.id}")])
    rows.append([("⏯ فعال/غیرفعال", f"adm:prodtoggle:{p.id}")])
    rows.append([("👥 اکانت‌های این محصول", f"adm:prodaccs:{p.id}:1")])
    rows.append([("🧾 سفارش‌های این محصول", f"adm:prodords:{p.id}:1")])
    rows.append([("🗑 حذف محصول", f"adm:proddel:{p.id}")])
    await safe_edit(update.callback_query, text, reply_markup=menu(rows, "adm:products"))


async def _show_product_accounts_admin(update: Update, tg_id: int, pid: int, page: int = 1):
    """فهرست همه اکانت‌های یک محصول؛ حذف هر اکانت فقط برای مدیر اصلی (با ماندن در فهرست)."""
    if await _deny(update, tg_id, "products"):
        return
    data = admin_service.list_product_accounts(pid, page, 10)
    if not data:
        await safe_edit(update.callback_query, "⚠️ محصول یافت نشد.",
                        reply_markup=back_only("adm:products"))
        return
    lines = [f"📦 {data['product']}",
             f"👥 اکانت‌های این محصول: {data['total']} — صفحه {data['page']} از {data['pages']}", ""]
    if not data["items"]:
        lines.append("• اکانتی برای این محصول ثبت نشده است.")
    rows = []
    for a in data["items"]:
        _own = f"@{a['owner_telegram_id']}" if a.get("owner_telegram_id") else "بدون مالک"
        lines.append(f"• {a['username']} — {status_fa(a['status'])} — {_own} "
                     f"— انقضا: {fmt_dt(a['expires_at'])}")
        _row = [(f"👤 {a['username']}", f"adm:acc:{a['id']}")]
        if _is_super_admin(tg_id):
            # کنار هر اکانت دکمه غیرفعال‌سازی/فعال‌سازی/تمدید هم باشد (نسخه 1.3.122)
            if str(a.get("status") or "") == "active":
                _row.append(("⏸ غیرفعال‌سازی",
                             f"adm:accdis:{a['id']}:p{data['product_id']}:{data['page']}"))
            else:
                _row.append(("▶️ فعال‌سازی/تمدید",
                             f"adm:accen:{a['id']}:p{data['product_id']}:{data['page']}"))
            _row.append((("📦 رزرو دارد" if a.get("reserve_product_id") else "📦 ایجاد رزرو"),
                         f"adm:accnewreserve:{a['id']}"))
            _row.append(("🗑 حذف",
                         f"adm:prodaccdel:{a['id']}:{data['product_id']}:{data['page']}"))
        rows.append(_row)
    if data["pages"] > 1:
        _nav = []
        if data["page"] > 1:
            _nav.append(("⏮ صفحه قبل",
                         f"adm:prodaccs:{data['product_id']}:{data['page'] - 1}"))
        if data["page"] < data["pages"]:
            _nav.append(("⏭ صفحه بعد",
                         f"adm:prodaccs:{data['product_id']}:{data['page'] + 1}"))
        if _nav:
            rows.append(_nav)
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=menu(rows, f"adm:prod:{data['product_id']}"))


# ---------------------------------------------------------------------------
# سرورها
# ---------------------------------------------------------------------------
SRV_FIELD_FA = {
    "name": "نام سرور", "host": "IP/هاست میکروتیک", "api_port": "پورت API معمولی",
    "api_ssl_port": "پورت API-SSL", "use_ssl": "اتصال امن SSL",
    "username": "نام کاربری API", "password": "رمز عبور API",
    "location_id": "شماره لوکیشن", "notes": "یادداشت",
}
SRV_NEW_STEPS = [
    ("name", "🖥 نام سرور را ارسال کنید (مثلاً DE-1):"),
    ("host", "🌐 IP یا هاست MikroTik را ارسال کنید:"),
    ("api_port", "🔌 پورت API معمولی روی میکروتیک را ارسال کنید (پیش‌فرض 8728):"),
    ("api_ssl_port", "🔒 پورت API-SSL روی میکروتیک را ارسال کنید (پیش‌فرض 8729):\n"
                     "این دو پورت را هر وقت خواستید از همین پنل قابل تغییر است."),
    ("use_ssl", "🛡 اتصال امن باشد؟ با دکمه‌های زیر انتخاب کنید:"),
    ("username", "👤 نام کاربری اتصال API را ارسال کنید:"),
    ("password", "🔑 رمز عبور اتصال API را ارسال کنید (رمزنگاری‌شده ذخیره می‌شود):"),
    ("location_id", "📍 شماره لوکیشن را ارسال کنید (1=آلمان، 2=هلند؛ برای بدون لوکیشن «-»):"),
]


def _srv_detail_text(s) -> str:
    ssl_fa = "فعال (API-SSL)" if s.use_ssl else "غیرفعال (API معمولی)"
    ovpn_data = getattr(s, "ovpn_file_data", None)
    if ovpn_data:
        ovpn_line = f"📎 فایل .ovpn: {s.ovpn_file_name or 'config.ovpn'} ({fmt_bytes(len(ovpn_data))})"
    else:
        ovpn_line = "📎 فایل .ovpn: ثبت نشده (ساخت خودکار توسط ربات)"
    return (f"🖥 {s.name}\n\n🌐 هاست: {s.host}\n🔌 پورت API: {s.api_port}\n"
            f"🔒 پورت API-SSL: {s.api_ssl_port}\n🛡 SSL: {ssl_fa}\n"
            f"👤 کاربر API: {s.username}\n{ovpn_line}\n"
            f"📍 لوکیشن: {s.location_id or '—'}\n"
            f"وضعیت: {'فعال' if s.is_active else 'غیرفعال'}\n"
            f"آخرین مشاهده: {fmt_dt(s.last_seen, False)}")


async def _show_servers_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "servers"):
        return
    servers = admin_service.list_servers()
    items = [(f"{'✅' if s.is_active else '⏸'} {s.name} — {s.host}:{s.effective_port}",
              f"adm:srv:{s.id}") for s in servers]
    items.append(("➕ سرور جدید", "adm:srvnew"))
    await safe_edit(update.callback_query, "🖥 مدیریت سرورها:",
                    reply_markup=list_keyboard(items, "admin", cols=1))


async def _show_server_detail(update: Update, tg_id: int, sid: int):
    if await _deny(update, tg_id, "servers"):
        return
    s = admin_service.get_server(sid)
    if not s:
        await safe_edit(update.callback_query, "⚠️ سرور یافت نشد.",
                        reply_markup=back_only("adm:servers"))
        return
    # چیدمان دو ستونه با توجه به طول متن دکمه‌ها: دکمه‌های بلند (گواهی/بازکردن پورت/آپلود)
    # تمام‌عرض می‌مانند و بقیه جفت‌جفت کنار هم می‌آیند.
    rows = [
        [("🧪 تست اتصال", f"adm:srvtest:{s.id}"), ("📥 Import کاربران", f"adm:srvimport:{s.id}")],
        [("🔐 ساخت خودکار گواهی SSL", f"adm:srvcert:{s.id}")],
        [("🔓 بازکردن API معمولی", f"adm:srvopenplain:{s.id}"),
         ("🔓 بازکردن API-SSL", f"adm:srvopenssl:{s.id}")],
        [("🔒 بستن API معمولی", f"adm:srvcloseplain:{s.id}"),
         ("🔒 بستن API-SSL", f"adm:srvclosessl:{s.id}")],
        [("📎 آپلود/جایگزینی فایل .ovpn", f"adm:srvovpn:{s.id}")],
    ]
    if getattr(s, "ovpn_file_data", None):
        rows.append([("🗑 حذف فایل .ovpn", f"adm:srvovpndel:{s.id}")])
    _field_btns = [(f"✏️ {SRV_FIELD_FA[f]}", f"adm:srvedit:{s.id}:{f}") for f in SRV_FIELD_FA]
    _field_btns.append(("⏯ فعال/غیرفعال", f"adm:srvtoggle:{s.id}"))
    for _i in range(0, len(_field_btns), 2):
        rows.append(_field_btns[_i:_i + 2])
    rows.append([("🗑 حذف سرور", f"adm:srvdel:{s.id}")])
    await safe_edit(update.callback_query, _srv_detail_text(s),
                    reply_markup=menu(rows, "adm:servers"))


# ---------------------------------------------------------------------------
# کاربران و اکانت‌ها
# ---------------------------------------------------------------------------
def _acc_admin_text(c: dict) -> str:
    """متن صفحه اکانت در پنل مدیریت (HTML)؛ یوزر/پسورد داخل <code> تا با یک ضربه کپی شوند."""
    owner = _html.escape(str(c.get("owner_telegram_id") or "بدون مالک (Claim نشده)"))
    _sup = c.get("support_admin") or {}
    _sup_line = (f"🛟 پشتیبان فروش مالک: {_html.escape(str(_sup.get('display_name') or '—'))}\n"
                 if _sup else "")
    _pw = c.get("password") or ""
    if _pw:
        _pw_line = f"<code>{_html.escape(str(_pw))}</code>"
    elif c.get("has_password"):
        _pw_line = "قابل خواندن نیست"
    else:
        _pw_line = "در سیستم ذخیره نشده است (با دکمه زیر رمز فعلی از سرور خوانده می‌شود)"
    _status_icon = {"active": "🟢", "expired": "⏰", "disabled": "🔴",
                    "suspended": "🟡", "blocked": "⛔"}.get(str(c.get("status") or ""), "⚙️")
    _cmt_line = (f"💬 کامنت: {_html.escape(str(c.get('comment') or ''))}\n"
                 if str(c.get("comment") or "").strip() else "")
    return (f"👤 اکانت OpenVPN:\n<code>{_html.escape(str(c['username']))}</code>\n"
            f"🔑 رمز عبور (برای کپی روی آن ضربه بزنید):\n{_pw_line}\n"
            f"👤 مالک تلگرام: {owner}\n{_sup_line}"
            f"{_status_icon} وضعیت: {_html.escape(status_fa(c['status']))}\n🖥️ سرور: {_html.escape(str(c['server_name']))}\n"
            f"📅 شروع: {fmt_dt(c.get('created_at'))}\n"
            f"📅 انقضا: {fmt_dt(c['expires_at'])}\n"
            f"📊 مصرف: {fmt_bytes(c['volume_used_bytes'], '0 B')} از {fmt_bytes(c['volume_limit_bytes'])}\n"
            f"⬇️ دانلود: {fmt_bytes(c.get('download_used_bytes', 0), '0 B')} — "
            f"⬆️ آپلود: {fmt_bytes(c.get('upload_used_bytes', 0), '0 B')}\n"
            f"📦 حجم باقی‌مانده: {fmt_bytes(max(int(c['volume_limit_bytes'] or 0) - int(c['volume_used_bytes'] or 0), 0), '0 B') if c['volume_limit_bytes'] else 'نامحدود'}\n"
            f"🔗 اتصال همزمان مجاز: {c['concurrent_limit']}\n{_cmt_line}"
            f"🏷️ نوع: {'اضافی' if c['is_extra'] else ('تست' if c['is_test'] else 'اصلی')}\n"
            f"⏳ مدت باقی‌مانده: {common._remaining_time_label(c['expires_at'])}"
            + (f"\n📦 بسته رزرو: {_html.escape(str(c.get('reserve_product_name') or 'ثبت شده'))} "
               f"({common.fmt_duration_days_e(c.get('reserve_duration_days') or 0)}"
               + (f"، حجم {fmt_bytes(c.get('reserve_volume_bytes') or 0)}" if c.get("reserve_volume_bytes") else "")
               + ") — با تمام‌شدن بسته فعلی خودکار فعال می‌شود"
               if c.get("reserve_product_id") else ""))


def _ref_pick_rows164(uid: int, res: dict) -> list:
    """ردیف‌های دکمه انتخاب معرف: کاربران ربات + کاربران میکروتیک (نسخه 1.3.164)."""
    _rows = []
    for c in (res or {}).get("bot_users") or []:
        _rows.append([(f"👤 {c['first_name']} {c['last_name']} "
                       f"(@{c['username'] or '—'} — #{c['telegram_id']})",
                       f"adm:refpick:{uid}:{c['id']}")])
    for m in (res or {}).get("mikrotik_users") or []:
        _rows.append([(f"🛰 {m['username']} — {m['server_name']}",
                       f"adm:refpickmt:{uid}:{m['server_id']}:{m['username']}")])
    return _rows


async def _show_user_card(update: Update, tg_id: int, user_id: int, notice: str = ""):
    if await _deny(update, tg_id, "users"):
        return
    card = admin_service.get_user_card(user_id, _support_scope_id(tg_id))
    if not card:
        await safe_edit(update.callback_query,
                        "⚠️ کاربر یافت نشد یا متعلق به شما نیست.",
                        reply_markup=back_only("admin"))
        return
    _sup = card.get("support_admin") or {}
    _sup_text = (_sup.get("display_name") or "—") if _sup else "ثبت نشده"
    _refc159 = card.get("referrer") or {}
    _ref_text159 = (f"{_refc159.get('first_name') or ''} "
                    f"(@{_refc159.get('username') or '—'} — #{_refc159.get('telegram_id')})"
                    if _refc159 else "ثبت نشده")
    lines = [f"👤 کاربر: {card['first_name'] or ''} {card['last_name'] or ''}",
             f"تلگرام: @{card['username'] or '—'} (#{card['telegram_id']})",
             f"پشتیبان فروش: {_sup_text}",
             f"🎁 معرف: {_ref_text159}",
             f"وضعیت: {status_fa(card['status'])}",
             f"💰 موجودی: {rial(card['balance'])}",
             f"📈 مجموع خرید: {rial(card['total_purchases'])}",
             f"🔄 تمدید خودکار: {'روشن' if card['auto_renew'] else 'خاموش'}", "",
             "👤 اکانت‌ها:"]
    for a in card["accounts"]:
        lines.append(f"• {a['username']}" + (" 📦رزرو" if a.get("reserve_product_id") else "")
                     + f" — {status_fa(a['status'])} — "
                     f"اتصال همزمان: {a['concurrent_limit']} — انقضا: {fmt_dt(a['expires_at'])}")
        _dl = int(a.get("download_used_bytes") or 0)
        _ul = int(a.get("upload_used_bytes") or 0)
        _tot = _dl + _ul or int(a.get("volume_used_bytes") or 0)
        _lim = int(a.get("volume_limit_bytes") or 0)
        lines.append(
            f"   ⬇️ دانلود: {fmt_bytes(_dl, '0 B')} | ⬆️ آپلود: {fmt_bytes(_ul, '0 B')} | "
            f"📊 مجموع: {fmt_bytes(_tot, '0 B')}" + (f" از {fmt_bytes(_lim)}" if _lim else " (نامحدود)") +
            f" | 📦 باقی‌مانده حجم: {fmt_bytes(max(_lim - _tot, 0), '0 B') if _lim else 'نامحدود'}"
            f" | ⏳ مدت باقی‌مانده: {common._remaining_time_label(a['expires_at'])}")
    _acc_rows = []
    for a in card["accounts"]:
        _row = [(f"👤 اکانت {a['username']}" + (" 📦" if a.get("reserve_product_id") else ""),
                 f"adm:acc:{a['id']}")]
        if _is_super_admin(tg_id):
            # هرجا اکانت نشان داده می‌شود دکمه غیرفعال‌سازی/فعال‌سازی/تمدید هم باشد (نسخه 1.3.122)
            if str(a.get("status") or "") == "active":
                _row.append(("⏸ غیرفعال‌سازی", f"adm:accdis:{a['id']}:u{user_id}"))
            else:
                _row.append(("▶️ فعال‌سازی/تمدید", f"adm:accen:{a['id']}:u{user_id}"))
            _row.append((("📦 رزرو دارد" if a.get("reserve_product_id") else "📦 ایجاد رزرو"),
                         f"adm:accnewreserve:{a['id']}"))
            # حذف اکانت کاربر از همین‌جا هم در دسترس مدیر اصلی است (با صفحه تأیید)
            _row.append(("🗑 حذف", f"adm:accdel:{a['id']}"))
        _acc_rows.append(_row)
    rows = [
        [("⛔ مسدود/رفع مسدود", f"adm:userblock:{user_id}")],
        [("💰 اصلاح موجودی کیف پول", f"adm:userwallet:{user_id}")],
        [("🎁 تعیین معرف", f"adm:userref:{user_id}")],
        [("✉️ ارسال پیام اختصاصی", f"adm:usersend:{user_id}")],
    ] + _acc_rows
    await safe_edit(update.callback_query, "\n".join(lines) + notice,
                    reply_markup=menu(rows, "adm:users"))


async def _show_account_admin(update: Update, tg_id: int, acc_id: int, notice: str = ""):
    if await _deny(update, tg_id, "users"):
        return
    c = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
    if not c:
        await safe_edit(update.callback_query,
                        "⚠️ اکانت یافت نشد یا متعلق به شما نیست.",
                        reply_markup=back_only("admin"))
        return
    if not c.get("expires_at") or c.get("is_imported"):
        # انقضا و شروع اکانت‌های ایمپورت‌شده از user-profile روی MikroTik خوانده می‌شود:
        # انقضا همان end-time و شروع = end-time منهای validity پروفایل (پیش‌فرض ۳۰ روز)
        # است، نه تاریخ ایمپورت در ربات (تاریخ میلادی سرور UTC ذخیره و به شمسی نشان داده می‌شود).
        try:
            await asyncio.to_thread(refresh_account_expiry_from_server, acc_id)
            _c2 = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
            if _c2:
                c = _c2
        except Exception:  # noqa: BLE001 — نشد؛ صفحه بدون تاریخ انقضا نشان داده می‌شود
            pass
    if not c.get("password") and _is_super_admin(tg_id):
        # از همان اول: رمز فعلی اگر در سیستم نیست از سرور خوانده و ذخیره می‌شود
        # تا یوزر/پسورد و دکمه کانفیگ بدون کلیک اضافه در همین پیام باشند.
        try:
            await asyncio.to_thread(fetch_account_password_for_admin, acc_id, tg_id)
            _c2 = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
            if _c2:
                c = _c2
        except Exception:  # noqa: BLE001 — نشد؛ دکمه خواندن دستی زیر پیام می‌ماند
            pass
    # کامنت همیشه اول از MikroTik خوانده می‌شود تا تازه‌ترین مقدار سرور نمایش داده شود (نسخه 1.3.154)
    try:
        await asyncio.to_thread(refresh_account_comment, acc_id)
        _c2 = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
        if _c2:
            c = _c2
    except Exception:  # noqa: BLE001 — نشد؛ مقدار ذخیره‌شده ربات نشان داده می‌شود
        pass
    back = f"adm:user:{c['user_id']}" if c.get("user_id") else "adm:users"
    rows = []
    if c.get("password"):
        rows.append([("📄 دریافت کانفیگ", f"adm:accfg:{acc_id}")])
    else:
        rows.append([("🔑 خواندن رمز از سرور و نمایش پسورد", f"adm:accpwset:{acc_id}")])
    rows += [
        [("🔗 تعداد اتصال همزمان", f"adm:accconc:{acc_id}")],
        [("💬 کامنت", f"adm:acccomment:{acc_id}")],
        [("⏸ تعلیق", f"adm:accsusp:{acc_id}"), ("▶️ فعال‌سازی", f"adm:accres:{acc_id}")],
    ]
    if _is_super_admin(tg_id):
        if c.get("reserve_product_id"):
            rows.append([("📦 بسته رزرو: " + str(c.get("reserve_product_name") or "ثبت شده"),
                          f"adm:accnewreserve:{acc_id}")])
        else:
            rows.append([("📦 ایجاد بسته رزرو", f"adm:accnewreserve:{acc_id}")])
    if _is_super_admin(tg_id) and str(c.get("status") or "") != "active":
        # فعال‌سازی ساده اکانت منقضی رد می‌شود؛ تمدید با انتخاب پروفایل از همین‌جا (نسخه 1.3.122)
        rows.append([("▶️ فعال‌سازی/تمدید با انتخاب پروفایل", f"adm:accen:{acc_id}:d")])
    if c.get("user_id") is None:
        rows.append([("🔑 ساخت کد ثبت مالکیت (Claim)", f"adm:accclaim:{acc_id}")])
    if _is_super_admin(tg_id):
        rows.append([("🗑 حذف اکانت", f"adm:accdel:{acc_id}")])
    await safe_edit(update.callback_query, _acc_admin_text(c) + notice,
                    reply_markup=menu(rows, back), parse_mode="HTML")


async def _send_account_config_to_admin(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                        acc_id: int, tg_id: int):
    """ارسال فایل .ovpn اکانت به چت مدیر از صفحه اکانت پنل مدیریت.

    فقط مدیر اصلی یا پشتیبان فروش مالک اکانت؛ اکانت بدون مالک (ایمپورت‌شده) فقط
    برای مدیر اصلی. صفحه اکانت در پیام فعلی می‌ماند و فایل به‌صورت پیام جدید می‌رود.
    """
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    c = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
    if not c:
        await safe_edit(q, "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                        reply_markup=back_only("adm:users"))
        return
    if c.get("user_id") is None and not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ کانفیگ اکانت بدون مالک فقط برای مدیر اصلی قابل دریافت است.",
                        reply_markup=back_only("admin"))
        return
    try:
        result = await asyncio.to_thread(admin_account_config_result, acc_id)
    except ValueError as e:
        await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"adm:acc:{acc_id}"))
        return
    try:
        await q.answer("📄 کانفیگ ارسال شد")
    except Exception:  # noqa: BLE001 — روتر اصلی قبلاً پاسخ داده است
        pass
    try:
        common.track_sent_message(tg_id, await context.bot.send_document(
            chat_id=tg_id, document=common.ovpn_document_bytes(result),
            filename=f"{result['username']}.ovpn",
            caption=f"📄 کانفیگ اکانت {result['username']}",
            reply_markup=back_only(f"adm:acc:{acc_id}")))
    except Exception:  # noqa: BLE001 — ارسال فایل نشد؛ متن کانفیگ جایگزین می‌شود
        await context.bot.send_message(
            chat_id=tg_id,
            text=f"📄 ارسال فایل ممکن نشد؛ متن کانفیگ اکانت {result['username']}:\n"
                 f"{common.config_text(result)}",
            reply_markup=back_only(f"adm:acc:{acc_id}"))


async def _fetch_account_password_admin(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                    tg_id: int, acc_id: int):
    """خواندن رمز فعلی اکانت از MikroTik برای اکانت بدون رمز ذخیره‌شده (رمز سرور تغییر نمی‌کند)؛
    بعدش پسورد نشان داده می‌شود و دکمه دریافت کانفیگ فعال می‌شود. فقط مدیر اصلی مجاز است."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    c = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
    if not c:
        await safe_edit(q, "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                        reply_markup=back_only("adm:users"))
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ خواندن رمز از سرور فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only(f"adm:acc:{acc_id}"))
        return
    if c.get("password"):
        await _show_account_admin(update, tg_id, acc_id)
        return
    try:
        await asyncio.to_thread(fetch_account_password_for_admin, acc_id, tg_id)
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خواندن رمز از سرور ناموفق بود:\n{e}",
                        reply_markup=back_only(f"adm:acc:{acc_id}"))
        return
    except ValueError as e:
        await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"adm:acc:{acc_id}"))
        return
    await _show_account_admin(
        update, tg_id, acc_id,
        notice="\n\n✅ رمز فعلی اکانت از سرور خوانده و در سیستم ذخیره شد؛ پسورد بالا قابل کپی است و از دکمه «📄 دریافت کانفیگ» می‌توانید کانفیگ را بگیرید. (رمز سرور تغییر نکرده است)")


# ---------------------------------------------------------------------------
# کاربران (لیست قابل انتخاب + صفحه‌بندی + جستجو)
# ---------------------------------------------------------------------------
async def _show_users_admin(update: Update, tg_id: int, page: int = 1):
    if await _deny(update, tg_id, "users"):
        return
    _scope = _support_scope_id(tg_id)
    data = admin_service.list_users(page, 10, _scope)
    rows = []
    for u in data["items"]:
        name = ((u["first_name"] or "") + (f" {u['last_name']}" if u["last_name"] else "")).strip() or "—"
        uname = f"@{u['username']}" if u["username"] else "بدون آیدی"
        mark = "⛔ " if u["status"] == "blocked" else "👤 "
        rows.append([(f"{mark}{name} ({uname}) — #{u['telegram_id']}", f"adm:user:{u['id']}")])
    rows.append([("🔍 جستجوی کاربر", "adm:usersearch")])
    nav = []
    if data["page"] > 1:
        nav.append(("⏮ صفحه قبل", f"adm:userspage:{data['page'] - 1}"))
    if data["page"] < data["pages"]:
        nav.append(("⏭ صفحه بعد", f"adm:userspage:{data['page'] + 1}"))
    if nav:
        rows.append(nav)
    extra = ""
    unclaimed = admin_service.list_unclaimed(10)
    if unclaimed:
        extra = "\n\n🔑 اکانت‌های بدون مالک اخیر:\n" + "\n".join(
            f"• {a['username']} ({a['server_name']})" for a in unclaimed)
    _title = "👥 کاربران من" if _scope is not None else "👥 کاربران"
    text = (f"{_title} ({data['total']} کاربر — صفحه {data['page']} از {data['pages']}):\n"
            "روی هر کاربر بزنید تا پنل او باز شود و هر کاری لازم بود انجام دهید." + extra)
    await safe_edit(update.callback_query, text, reply_markup=menu(rows, "admin"))


async def _show_all_users_admin(update: Update, tg_id: int, page: int = 1,
                                flt: str = "all"):
    """بخش «همه کاربران یکجا» (نسخه 1.3.112): همه کاربران در یک صفحه با خلاصه
    وضعیت‌ها؛ جلوی نام هر کاربر وضعیتش در ربات (فعال/مسدود) و انقضای اکانت
    VPN او (غیرمنقضی/منقضی/بدون اکانت) نوشته شده و با دسته‌بندی انقضای
    نسخه 1.3.114 می‌توان هر دسته را جدا دید. روی هر کاربر = پنل او."""
    if await _deny(update, tg_id, "users"):
        return
    _scope = _support_scope_id(tg_id)
    _flt = str(flt or "all")
    if _flt not in ("all", "active", "blocked", "has_active", "no_active",
                  "cat_active", "cat_inactive", "cat_blocked",
                  "exp_valid", "exp_expired", "exp_noaccount"):
        _flt = "all"
    data = admin_service.list_users(page, 50, _scope, _flt)
    _sm = data.get("summary") or {}
    _flt_fa = {"all": "همه کاربران", "active": "🟢 فعال در ربات",
               "blocked": "⛔ مسدود در ربات", "has_active": "✅ دارای اکانت فعال",
               "no_active": "⏰ بدون اکانت فعال",
               "cat_active": "🟢 کاربران فعال",
               "cat_inactive": "🔴 کاربران غیرفعال",
               "cat_blocked": "⛔ کاربران مسدود",
               "exp_valid": "🟢 غیرمنقضی", "exp_expired": "⏰ منقضی",
               "exp_noaccount": "📭 بدون اکانت"}[_flt]
    _title = ("📋 کاربران من — همه یکجا" if _scope is not None
              else "📋 همه کاربران یکجا")
    lines = [
        f"{_title} ({_sm.get('total', data['total'])} کاربر)",
        f"🟢 فعال در ربات: {_sm.get('bot_active', 0)} | ⛔ مسدود در ربات: {_sm.get('bot_blocked', 0)}",
        f"✅ دارای اکانت فعال: {_sm.get('with_active_account', 0)} | ⏰ بدون اکانت فعال: {_sm.get('without_active_account', 0)}",
        f"🟢 غیرمنقضی: {_sm.get('exp_valid', 0)} | ⏰ منقضی: {_sm.get('exp_expired', 0)} | 📭 بدون اکانت: {_sm.get('exp_noaccount', 0)}",
    ]
    if _sm.get("unclaimed_accounts"):
        lines.append(f"🔑 اکانت بدون مالک (Claim نشده): {_sm['unclaimed_accounts']}")
    lines += [
        "",
        f"نمایش: {_flt_fa} — {data['total']} کاربر"
        + (f" — صفحه {data['page']} از {data['pages']}" if data["pages"] > 1
           else " — همه در همین صفحه"),
        "دسته‌بندی: 🟢 غیرمنقضی = دست‌کم یک اکانت فعالِ منقضی‌نشده دارد | ⏰ منقضی = اکانت دارد ولی هیچ اکانت فعالِ منقضی‌نشده‌ای ندارد | 📭 بدون اکانت = هنوز اکانتی ندارد",
        "وضعیت هر کاربر جلوی نامش نوشته شده است؛ روی نامش بزنید تا پنل او باز شود:",
        "",
    ]
    rows = []
    _text_len = sum(len(_x) + 1 for _x in lines)
    _shown_in_text = 0
    for u in data["items"]:
        _name = (((u["first_name"] or "")
                  + (f" {u['last_name']}" if u["last_name"] else "")).strip()
                 or "—")[:36]
        _uname = f"@{str(u['username'])[:24]}" if u["username"] else "بدون آیدی"
        _blocked = u["status"] == "blocked"
        _bot_icon = "⛔" if _blocked else "🟢"
        _bot_word = "مسدود در ربات" if _blocked else "فعال در ربات"
        _n_active = int(u.get("accounts_active") or 0)
        _n_expired = int(u.get("accounts_expired") or 0)
        if int(u.get("accounts_valid") or 0) or str(u.get("expiry_category") or "") == "valid":
            _acc_word = f"🟢 غیرمنقضی (✅ {_n_active} اکانت فعال)"
            if _n_expired:
                _acc_word += f" + {_n_expired} منقضی"
        elif int(u.get("accounts_total") or 0):
            _acc_word = "⏰ منقضی (اکانت فعال ندارد)"
        else:
            _acc_word = "📭 بدون اکانت"
        _line = (f"{_bot_icon} {_name} ({_uname} #{u['telegram_id']})"
                 f" — {_bot_word} | {_acc_word}")
        if _text_len + len(_line) + 1 <= 3600:
            lines.append(_line)
            _text_len += len(_line) + 1
            _shown_in_text += 1
        rows.append([(f"{_bot_icon} {_name} ({_uname})"
                      f" — {_bot_word.split()[0]} | {_acc_word}",
                      f"adm:user:{u['id']}")])
    if not data["items"]:
        lines.append("• کاربری برای نمایش نیست.")
    elif _shown_in_text < len(data["items"]):
        lines.append(f"… و {len(data['items']) - _shown_in_text} کاربر دیگر هم در دکمه‌های زیر هست.")

    def _flt_label(label: str, key: str) -> str:
        return f"✅ {label}" if _flt == key else label

    rows.append([
        (_flt_label(f"👥 همه ({_sm.get('total', 0)})", "all"), "adm:allusersflt:all"),
        (_flt_label(f"🟢 غیرمنقضی ({_sm.get('exp_valid', 0)})", "exp_valid"),
         "adm:allusersflt:exp_valid"),
        (_flt_label(f"⏰ منقضی ({_sm.get('exp_expired', 0)})", "exp_expired"),
         "adm:allusersflt:exp_expired"),
        (_flt_label(f"📭 بدون اکانت ({_sm.get('exp_noaccount', 0)})", "exp_noaccount"),
         "adm:allusersflt:exp_noaccount"),
    ])
    rows.append([("🔍 جستجوی کاربر", "adm:usersearch")])
    if _is_super_admin(tg_id):
        rows.append([("🛰 کاربران میکروتیک (زنده، همه سرورها)", "adm:allusersmkt")])
    nav = []
    if data["page"] > 1:
        nav.append(("⏮ صفحه قبل", f"adm:alluserspage:{data['page'] - 1}:{_flt}"))
    if data["page"] < data["pages"]:
        nav.append(("⏭ صفحه بعد", f"adm:alluserspage:{data['page'] + 1}:{_flt}"))
    if nav:
        rows.append(nav)
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=menu(rows, "adm:userssplit"))


async def _fetch_all_mkt_items():
    """خواندن کاربران زنده همه سرورها برای نمای یکجا (نسخه 1.3.116).

    بهینه‌سازی 1.3.119: سرورها موازی خوانده می‌شوند (هر سرور در ترد خودش) تا
    نمای «همه سرورها» معطل جمع زمان همه سرورها نماند؛ ترتیب خروجی همان ترتیب سرورهاست.
    """
    servers = admin_service.list_servers()

    async def _one(_srv):
        try:
            _data = await asyncio.to_thread(list_mikrotik_users_for_admin, _srv.id)
        except Exception as e:  # noqa: BLE001 — خطای یک سرور کل نما را نمی‌خواباند
            return _srv, None, [f"{_srv.name}: {e}"]
        return _srv, _data, [f"{_srv.name}: {_e}" for _e in (_data.get("errors") or [])]

    items = []
    errors = []
    for _srv, _data, _errs in await asyncio.gather(*[_one(_s) for _s in servers]):
        errors.extend(_errs)
        if _data:
            for _it in _data.get("items") or []:
                items.append({**_it, "server_id": _srv.id,
                              "server_name": _data.get("server_name") or _srv.name})
    return servers, items, errors


def _allmkt_filtered(items: list, flt: str) -> list:
    """فیلتر نمای همه سرورها: all | exp_valid | exp_expired | disabled | q_<بخشی از یوزر/کامنت>."""
    if flt.startswith("q_"):
        _sq = flt[2:].lower()
        return ([i for i in items
                 if _sq in str(i.get("username") or "").lower()
                 or _sq in str(i.get("comment") or "").lower().replace(" ", "")]
                if _sq else list(items))
    if flt == "exp_valid":
        return [i for i in items if i.get("expiry_category") == "valid"]
    if flt == "exp_expired":
        return [i for i in items if i.get("expiry_category") != "valid"]
    if flt == "onlymk":
        return [i for i in items if not i.get("in_bot")]
    if flt == "disabled":
        return [i for i in items if i.get("disabled")]
    return list(items)


async def _show_all_mikrotik_users_admin(update: Update, tg_id: int,
                                       flt: str = "all", page: int = 1,
                                       preloaded=None):
    """نمای «کاربران میکروتیک (زنده، همه سرورها)» در بخش همه کاربران یکجا
    (نسخه 1.3.115، فقط مدیر اصلی): کاربران زنده User Manager/PPP همه سرورها
    یکجا با دسته انقضا — برای کاربر در ربات از روی اکانت ربات، برای
    فقط-میکروتیک از روی فعال/غیرفعال بودن روی سرور."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ لیست کاربران میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:allusers"))
        return
    _flt = str(flt or "all")
    if _flt not in ("all", "exp_valid", "exp_expired", "disabled") \
            and not _flt.startswith("q_"):
        _flt = "all"
    if preloaded is not None:
        # بعد از تاگل: داده تازه‌خوانده‌شده با تغییر محلی همان آیتم (بهینه‌سازی 1.3.119)
        servers, all_items, _errors = preloaded
    else:
        servers = admin_service.list_servers()
        if not servers:
            await safe_edit(q, "⚠️ سروری ثبت نشده است.",
                            reply_markup=back_only("adm:allusers"))
            return
        await safe_edit(q, "🛰 در حال خواندن کاربران همه سرورها از MikroTik… لطفاً صبر کنید.",
                        reply_markup=back_only("adm:allusers"))
        _servers2, all_items, _errors = await _fetch_all_mkt_items()
    _valid_mk = [i for i in all_items if i.get("expiry_category") == "valid"]
    _expired_mk = [i for i in all_items if i.get("expiry_category") != "valid"]
    _disabled_mk = [i for i in all_items if i.get("disabled")]
    items = _allmkt_filtered(all_items, _flt)
    _flt_fa = (f"🔍 جستجو: «{_flt[2:]}»" if _flt.startswith("q_") else
               {"all": "همه کاربران روی سرورها", "exp_valid": "🟢 غیرمنقضی",
                "exp_expired": "⏰ منقضی",
                "disabled": "⛔ غیرفعال‌های روی سرور"}[_flt])
    # اصلاح 1.3.120: تلگرام حداکثر ۱۰۰ دکمه در هر پیام را قبول دارد؛ با ۵۰ کاربر در صفحه
    # (هرکدام تا ۲ دکمه) + فیلترها و ناوبری، مجموع از ۱۰۰ رد می‌شد و ردیف‌های پایانی
    # (بازگشت/شروع مجدد/پنل مدیریت) در کلاینت بریده و ناپدید می‌شدند. پس مرزبندی صفحه‌ها
    # با بودجه دکمه کاربران (هر کاربر ۱ یا ۲ دکمه) انجام می‌شود تا مجموع همیشه زیر ۱۰۰ بماند.
    _BTN_BUDGET = 75
    _bounds = []
    _bi = 0
    while _bi < len(items):
        _bb = 0
        _bj = _bi
        while _bj < len(items):
            _nb = 3 if items[_bj].get("bot_account_id") else 2  # تاگل + 💬 کامنت (+ 👤 اکانت)
            if _bb + _nb > _BTN_BUDGET and _bj > _bi:
                break
            _bb += _nb
            _bj += 1
        _bounds.append((_bi, _bj))
        _bi = _bj
    if not _bounds:
        _bounds = [(0, 0)]
    _pages = len(_bounds)
    page = min(max(1, int(page or 1)), _pages)
    _start, _end = _bounds[page - 1]
    _page_items = items[_start:_end]
    lines = [
        f"🛰 کاربران میکروتیک — همه سرورها (زنده، {len(servers)} سرور)",
        f"روی سرورها: {len(all_items)} کاربر | ⛔ غیرفعال روی سرور: {len(_disabled_mk)}",
        f"🟢 غیرمنقضی: {len(_valid_mk)} | ⏰ منقضی: {len(_expired_mk)}",
        "",
        f"نمایش: {_flt_fa} — {len(items)} کاربر"
        + (f" — صفحه {page} از {_pages}" if _pages > 1 else " — همه در همین صفحه"),
        "همه کاربران سرورها خودکار اکانت ربات هم هستند؛ «منقضی» یعنی اکانت رباتش تاریخ‌گذشته یا روی سرور غیرفعال است.",
        "",
    ]
    rows = []
    _text_len = sum(len(_x) + 1 for _x in lines)
    _shown = 0
    for _pos, it in enumerate(_page_items):
        _valid = it.get("expiry_category") == "valid"
        if _valid:
            _cat_word = "🟢 غیرمنقضی"
        elif it.get("in_bot"):
            _cat_word = "⏰ منقضی"
        else:
            _cat_word = "⏰ منقضی/غیرفعال روی سرور"
        _badge = (f"👤 مالک تلگرام: {it['owner_telegram_id']}"
                  if it.get("owner_telegram_id") else "")
        _sh = (f" | 🔗 اتصال همزمان: {it['shared_users']}"
               if it.get("shared_users") else "")
        _umst_vals = [str(x) for x in (it.get("um_states") or []) if str(x).strip()]
        _umst = f" | state: {','.join(_umst_vals)}" if _umst_vals else ""
        _line = (f"{'🟢' if _valid else '⏰'} {it['username']} — {it['server_name']}"
                 f" — {_cat_word}{_sh}{_umst}" + (" | 📦رزرو" if it.get("has_reserve") else "")
                 + (f" | {_badge}" if _badge else "")
                 + (f"\n   💬 {it['comment']}" if str(it.get("comment") or "").strip() else ""))
        if _text_len + len(_line) + 1 <= 3600:
            lines.append(_line)
            _text_len += len(_line) + 1
            _shown += 1
        if it.get("disabled"):
            _tg_label = "▶️ فعال‌سازی/تمدید"
            _tg_cb = f"adm:allmktact:{_flt}:{page}:{_start + _pos}"
        else:
            _tg_label = "⏸ غیرفعال‌سازی"
            _tg_cb = f"adm:allmktset:{_flt}:{page}:1:{_start + _pos}"
        _row = [(_tg_label, _tg_cb),
                ("💬 کامنت", f"adm:allmktcmt:{_flt}:{page}:{_start + _pos}")]
        if it.get("bot_account_id"):
            _row.append((f"👤 {it['username']}" + (" 📦" if it.get("has_reserve") else ""),
                         f"adm:acc:{it['bot_account_id']}"))
        rows.append(_row)
    if not _page_items:
        lines.append("• کاربری برای نمایش نیست.")
    elif _shown < len(_page_items):
        lines.append(f"… و {len(_page_items) - _shown} کاربر دیگر هم در دکمه‌های زیر هست.")
    if _errors:
        lines.append("\n⚠️ خطا در خواندن بعضی سرورها/منابع: " + " | ".join(str(e) for e in _errors[:3]))

    def _mk_label(label: str, key: str) -> str:
        return f"✅ {label}" if _flt == key else label

    rows.append([
        (_mk_label(f"👥 همه ({len(all_items)})", "all"), "adm:allmktflt:all"),
        (_mk_label(f"🟢 غیرمنقضی ({len(_valid_mk)})", "exp_valid"),
         "adm:allmktflt:exp_valid"),
        (_mk_label(f"⏰ منقضی ({len(_expired_mk)})", "exp_expired"),
         "adm:allmktflt:exp_expired"),
    ])
    rows.append([(_mk_label(f"⛔ غیرفعال‌های روی سرور ({len(_disabled_mk)})", "disabled"),
                  "adm:allmktflt:disabled"),
                 ((f"✅ 🔍 «{_flt[2:]}»" if _flt.startswith("q_") else "🔍 جستجو"),
                  "adm:allmktsearch")])
    rows.append([("📋 فهرست کاربران ربات", "adm:allusers"),
                 ("🛰 لیست تفصیلی هر سرور", "adm:mktusers")])
    if _pages > 1:
        _nav = []
        if page > 1:
            _nav.append(("⏮ صفحه قبل", f"adm:allmktpage:{page - 1}:{_flt}"))
        if page < _pages:
            _nav.append(("⏭ صفحه بعد", f"adm:allmktpage:{page + 1}:{_flt}"))
        if _nav:
            rows.append(_nav)
    # قانون همیشگی ربات: زیر هر گزارش/صفحه، دکمه‌های بازگشت + شروع مجدد + پنل مدیریت
    rows.append([("🔙 بازگشت", "adm:userssplit"),
                 ("🏠 شروع مجدد", "main"),
                 ("🛠 پنل مدیریت", "admin")])
    await safe_edit(q, "\n".join(lines), reply_markup=menu(rows))


# ---------------------------------------------------------------------------
# کاربران به تفکیک میکروتیک و ربات (لیست زنده میکروتیک + حذف کامل)
# ---------------------------------------------------------------------------
async def _newuser_product_picker_admin(update: Update, tg_id: int):
    """شروع ساخت کاربر جدید توسط مدیر اصلی: انتخاب محصول (نسخه 1.3.136)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت کاربر جدید فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _products = admin_service.admin_visible_products(
        admin_service.list_products(include_inactive=False))
    if not _products:
        await safe_edit(q, "⚠️ محصول فعالی برای انتخاب وجود ندارد؛ اول از بخش محصولات بسازید.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _items = [(f"📦 {common.product_display_name(p)} — {rial(p.price)}"
               + ("" if any(_w in str(p.name) for _w in ("روز", "ماه", "ساعت")) else f" — {common.fmt_duration_days(p.duration_days)}")
               + (f" — {fmt_bytes(p.volume_bytes)}"
                  if p.volume_bytes and "گیگ" not in str(p.name) else ""),
               f"adm:newuserprod:{p.id}") for p in _products]
    await safe_edit(
        q,
        "➕ ساخت کاربر جدید روی MikroTik\n\n"
        "محصول را انتخاب کنید؛ کاربر با نام کاربری و رمز خودکار روی سرور ساخته می‌شود "
        "و هزینه‌ای از کسی کم نمی‌شود:",
        reply_markup=list_keyboard(_items, "adm:userssplit"))


async def _newuser_server_picker_admin(update: Update, context, tg_id: int, pid: int):
    """انتخاب سرور ساخت کاربر جدید (نسخه 1.3.136)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت کاربر جدید فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _prod = next((p for p in admin_service.list_products(include_inactive=False)
                  if p.id == int(pid)), None)
    if not _prod:
        await safe_edit(q, "⚠️ محصول یافت نشد یا غیرفعال است.",
                        reply_markup=back_only("adm:newuser"))
        return
    _servers = [sv for sv in admin_service.list_servers()
                if sv.is_active and (not _prod.server_ids or sv.id in _prod.server_ids)]
    if not _servers:
        await safe_edit(q, "⚠️ سرور فعالی برای این محصول وجود ندارد.",
                        reply_markup=back_only("adm:newuser"))
        return
    set_state(context, "adm_new_user", buf={"product_id": int(pid)})
    _items = [(f"🖥 {sv.name} ({sv.host})", f"adm:newusersrv:{sv.id}") for sv in _servers]
    await safe_edit(
        q,
        f"➕ ساخت کاربر جدید — محصول: «{_html.escape(str(_prod.name))}»\n\n"
        "سرور را انتخاب کنید:",
        reply_markup=list_keyboard(_items, "adm:newuser"))


async def _newuser_owner_prompt_admin(update: Update, context, tg_id: int, sid: int):
    """پرسیدن مالک کاربر جدید: شناسه تلگرام کاربر ربات یا «-» برای بدون مالک (نسخه 1.3.136)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت کاربر جدید فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _st = context.user_data.get("state") or {}
    _buf = dict(_st.get("buf") or {})
    _buf["server_id"] = int(sid)
    set_state(context, "adm_new_user", buf=_buf)
    await safe_edit(
        q,
        "➕ ساخت کاربر جدید\n\n"
        "شناسه عددی تلگرام مالک کاربر ربات را ارسال کنید تا اکانت به او وصل شود؛ "
        "برای ساخت بدون مالک (بعداً قابل Claim) فقط «-» بفرستید:",
        reply_markup=back_only("adm:userssplit"))


async def _pppsecret_start_admin(update: Update, tg_id: int):
    """شروع ساخت PPP Secret توسط مدیر اصلی: انتخاب سرور (نسخه 1.3.141)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت سکرت PPP فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _servers = [sv for sv in admin_service.list_servers() if sv.is_active]
    if not _servers:
        await safe_edit(q, "⚠️ سرور فعالی وجود ندارد؛ اول از بخش سرورها اضافه کنید.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _items = [(f"🖥 {sv.name} ({sv.host})", f"adm:pppsecsrv:{sv.id}") for sv in _servers]
    await safe_edit(
        q,
        "🔐 افزودن سکرت PPP روی MikroTik (مثل WinBox ▸ PPP ▸ Secrets)\n\n"
        "سرور را انتخاب کنید؛ می‌توانید یک سکرت موجود (مثل hasan) را قالب بگیرید "
        "تا سرویس/پروفایلش کپی شود، یا دستی کامل بسازید:",
        reply_markup=list_keyboard(_items, "adm:userssplit"))


async def _pppsecret_server_admin(update: Update, context, tg_id: int, sid: int):
    """انتخاب قالب سکرت PPP (سکرت موجود سرور یا ساخت دستی؛ نسخه 1.3.141)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت سکرت PPP فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    try:
        _secrets = await asyncio.to_thread(um.list_ppp_secrets, int(sid))
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خواندن سکرت‌های PPP از سرور ناموفق بود:\n{e}",
                        reply_markup=back_only("adm:pppsecret"))
        return
    _srv = admin_service.get_server(int(sid))
    _srv_name = _srv.name if _srv else f"#{sid}"
    set_state(context, "adm_ppp_secret",
              buf={"server_id": int(sid),
                   "templates": [s["name"] for s in _secrets]})
    _items = [("✍️ بدون قالب — ساخت دستی کامل", f"adm:pppmanual:{int(sid)}")]
    for _i, _s in enumerate(_secrets):
        _items.append((f"📋 {_s['name']} — سرویس {_s['service']} — پروفایل {_s['profile']}",
                       f"adm:pppstpl:{_i}"))
    await safe_edit(
        q,
        f"🔐 سکرت PPP — سرور «{_html.escape(str(_srv_name))}»\n\n"
        "قالب را انتخاب کنید؛ تنظیمات سکرت انتخاب‌شده (سرویس/پروفایل) برای سکرت "
        "جدید کپی می‌شود. یا «بدون قالب» را بزنید و همه‌چیز را دستی وارد کنید:",
        reply_markup=list_keyboard(_items, "adm:pppsecret"))


async def _pppsecret_template_admin(update: Update, context, tg_id: int, idx: int):
    """انتخاب سکرت قالب PPP و پرسیدن نام کاربری سکرت جدید (نسخه 1.3.141)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت سکرت PPP فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _buf = dict((context.user_data.get("state") or {}).get("buf") or {})
    _templates = list(_buf.get("templates") or [])
    if not (0 <= int(idx) < len(_templates)):
        await safe_edit(q, "⚠️ قالب انتخاب‌شده یافت نشد؛ از اول شروع کنید.",
                        reply_markup=back_only("adm:pppsecret"))
        return
    _buf["template_name"] = _templates[int(idx)]
    set_state(context, "adm_ppp_secret", buf=_buf)
    await safe_edit(
        q,
        f"📋 قالب انتخاب‌شده: «{_html.escape(str(_buf['template_name']))}»\n\n"
        "نام کاربری سکرت جدید را ارسال کنید:",
        reply_markup=back_only("adm:userssplit"))


async def _pppsecret_manual_admin(update: Update, context, tg_id: int, sid: int):
    """ساخت دستی کامل سکرت PPP: پرسیدن نام کاربری (نسخه 1.3.141)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت سکرت PPP فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _buf = dict((context.user_data.get("state") or {}).get("buf") or {})
    _buf["server_id"] = int(sid)
    _buf["template_name"] = None
    set_state(context, "adm_ppp_secret", buf=_buf)
    await safe_edit(q, "✍️ ساخت دستی سکرت PPP\n\nنام کاربری سکرت را ارسال کنید:",
                    reply_markup=back_only("adm:userssplit"))


async def _pppsecret_service_admin(update: Update, context, tg_id: int, service: str):
    """انتخاب پروفایل PPP پس از انتخاب سرویس (نسخه 1.3.141)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت سکرت PPP فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _buf = dict((context.user_data.get("state") or {}).get("buf") or {})
    _buf["service"] = str(service or "any")
    try:
        _profiles = await asyncio.to_thread(
            um.list_ppp_profiles, int(_buf.get("server_id") or 0))
    except MikroTikClientError:
        _profiles = []
    if "default" not in _profiles:
        _profiles.append("default")
    _buf["profiles"] = list(_profiles)
    set_state(context, "adm_ppp_secret", buf=_buf)
    _items = [(f"📋 {_p}", f"adm:pppprof:{_i}") for _i, _p in enumerate(_profiles)]
    await safe_edit(
        q,
        f"🔐 سکرت «{_html.escape(str(_buf.get('name') or ''))}» — سرویس {_html.escape(_buf['service'])}\n\n"
        "پروفایل PPP را انتخاب کنید:",
        reply_markup=list_keyboard(_items, "adm:userssplit"))


async def _pppsecret_profile_admin(update: Update, context, tg_id: int, idx: int):
    """ساخت نهایی سکرت PPP دستی و نمایش مشخصات (نسخه 1.3.141)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت سکرت PPP فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    _buf = dict((context.user_data.get("state") or {}).get("buf") or {})
    _profiles = list(_buf.get("profiles") or [])
    if not (0 <= int(idx) < len(_profiles)) or not _buf.get("name"):
        clear_state(context)
        await safe_edit(q, "⚠️ اطلاعات ساخت سکرت کامل نیست؛ از «افزودن سکرت PPP» دوباره شروع کنید.",
                        reply_markup=back_only("adm:userssplit"))
        return
    clear_state(context)
    await safe_edit(q, "🔄 در حال ساخت سکرت PPP روی MikroTik… لطفاً صبر کنید.",
                    reply_markup=back_only("adm:userssplit"))
    try:
        _res = await asyncio.to_thread(
            create_ppp_secret_for_admin, int(_buf.get("server_id") or 0),
            str(_buf["name"]), str(_buf.get("password") or ""),
            str(_buf.get("service") or "any"), str(_profiles[int(idx)]),
            None, tg_id)
    except (ValueError, MikroTikClientError) as e:
        await safe_edit(q, f"⚠️ ساخت سکرت PPP انجام نشد: {e}",
                        reply_markup=back_only("adm:userssplit"))
        return
    _txt = ("✅ سکرت PPP ساخته شد!\n\n"
            f"👤 نام: <code>{_html.escape(str(_res['name']))}</code>\n"
            f"🔑 رمز: <code>{_html.escape(str(_res['password']))}</code>\n"
            f"🔐 سرویس: {_html.escape(str(_res['service']))}\n"
            f"📋 پروفایل: {_html.escape(str(_res['profile']))}\n"
            f"🖥 سرور: {_html.escape(str(_res['server_name']))}")
    await safe_edit(q, _txt, reply_markup=back_only("adm:userssplit"),
                    parse_mode="HTML")


async def _show_users_split_admin(update: Update, tg_id: int):
    """صفحه انتخاب منبع کاربران: ربات (دیتابیس) یا میکروتیک (زنده از سرور)."""
    if await _deny(update, tg_id, "users"):
        return
    rows = [[("🤖 کاربران ربات", "adm:users")]]
    if _is_super_admin(tg_id):
        rows.append([("🛰 کاربران میکروتیک (زنده از سرور)", "adm:mktusers")])
        rows.append([("➕ ساخت کاربر جدید", "adm:newuser")])
        rows.append([("🔐 افزودن سکرت PPP", "adm:pppsecret")])
    await safe_edit(update.callback_query,
                    "👥 کاربران — به تفکیک منبع:\n\n"
                    "🤖 کاربران ربات: کاربران تلگرامی ثبت‌شده در ربات و اکانت‌هایشان؛ "
                    "حذف هر اکانت از همان‌جا از میکروتیک و ربات انجام می‌شود.\n\n"
                    "🛰 کاربران میکروتیک: فهرست زنده کاربران روی سرور (User Manager)؛ "
                    "مشخص است هر کاربر در ربات هم هست یا فقط روی میکروتیک است و "
                    "حذفش به‌صورت کامل از هر دو جا انجام می‌شود (فقط مدیر اصلی).\n\n"
                    "🔍 جستجو در هر فهرست سر جای خودش است: جستجوی کاربران ربات داخل "
                    "فهرست کاربران ربات و جستجوی میکروتیک داخل فهرست همان سرور.",
                    reply_markup=menu(rows, "admin"))


def _sanitize_search_q(text: str) -> str:
    """پاک‌سازی عبارت جستجو برای قرارگرفتن در callback (نسخه 1.3.124).

    دونقطه و فاصله حذف می‌شود (تا توکن فیلتر `q_<عبارت>` یک‌تکه بماند و در همه
    دکمه‌ها — صفحه‌بندی/تاگل/حذف — حفظ شود) و طول به ۱۸ نویسه محدود است.
    """
    return str(text or "").strip().replace(":", "").replace(" ", "")[:18]


def _mkt_filtered_items(data: dict, flt: str) -> list[dict]:
    """فیلتر فهرست یک سرور: all | disabled | q_<بخشی از نام کاربری/کامنت> (جستجوی قسمتی)."""
    items = data.get("items") or []
    if flt.startswith("q_"):
        _sq = flt[2:].lower()
        return ([i for i in items
                 if _sq in str(i.get("username") or "").lower()
                 or _sq in str(i.get("comment") or "").lower().replace(" ", "")]
                if _sq else list(items))
    if flt == "onlymk":
        return [i for i in items if not i.get("in_bot")]
    if flt == "disabled":
        return [i for i in items if i.get("disabled")]
    return list(items)


def _mkt_pick_item(server_id: int, flt: str, fidx: int) -> tuple[dict, dict | None]:
    """خواندن دوباره فهرست زنده و انتخاب کاربر با اندیس در همان فیلتر (برای تأیید/حذف)."""
    data = list_mikrotik_users_for_admin(server_id)
    items = _mkt_filtered_items(data, flt)
    if 0 <= fidx < len(items):
        return data, items[fidx]
    return data, None


def _acc_return_cb(acc_id: int, src: str) -> str:
    """callback بازگشت از فلوهای اکانت‌محور (نسخه 1.3.122).

    src: d=جزئیات اکانت، u<user_id>=کارت کاربر، p<pid>:<page>=اکانت‌های محصول.
    """
    if src.startswith("u") and src[1:].isdigit():
        return f"adm:user:{src[1:]}"
    if src.startswith("p") and ":" in src[1:]:
        _pid, _pg = src[1:].split(":", 1)
        return f"adm:prodaccs:{_pid}:{_pg}"
    return f"adm:acc:{acc_id}"


async def _render_acc_return(update: Update, tg_id: int, src: str, acc_id: int):
    if src.startswith("u") and src[1:].isdigit():
        await _show_user_card(update, tg_id, int(src[1:]))
    elif src.startswith("p") and ":" in src[1:]:
        _pid, _pg = src[1:].split(":", 1)
        await _show_product_accounts_admin(update, tg_id, int(_pid), int(_pg))
    else:
        await _show_account_admin(update, tg_id, acc_id)


def _acc_server_username(acc_id: int):
    with SessionLocal() as db:
        acc = db.get(UserAccount, int(acc_id))
        if not acc:
            return None
        return acc.server_id, acc.username


async def _acc_live_item(sid: int, username: str):
    _data = await asyncio.to_thread(list_mikrotik_users_for_admin, sid)
    for _it in _data.get("items") or []:
        if str(_it.get("username") or "").lower() == str(username).lower():
            return _it
    return None


async def _acc_disable_admin(update: Update, tg_id: int, acc_id: int, src: str):
    """غیرفعال‌سازی اکانت از کارت کاربر/لیست محصول/جزئیات (نسخه 1.3.122، فقط مدیر اصلی)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = _acc_return_cb(acc_id, src)
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ غیرفعال‌سازی اکانت از این صفحه فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    _su = _acc_server_username(acc_id)
    if not _su:
        await safe_edit(q, "⚠️ اکانت یافت نشد.", reply_markup=back_only(_back))
        return
    try:
        await asyncio.to_thread(set_mikrotik_user_disabled_for_admin,
                                _su[0], _su[1], True, tg_id)
    except (ValueError, MikroTikClientError) as e:
        await safe_edit(q, f"⚠️ تغییر وضعیت انجام نشد: {e}",
                        reply_markup=back_only(_back))
        return
    await _render_acc_return(update, tg_id, src, acc_id)


async def _acc_activate_picker_admin(update: Update, tg_id: int, acc_id: int, src: str):
    """بازکردن انتخاب پروفایل فعال‌سازی/تمدید یک اکانت (نسخه 1.3.122)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = _acc_return_cb(acc_id, src)
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال‌سازی/تمدید اکانت فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    _su = _acc_server_username(acc_id)
    if not _su:
        await safe_edit(q, "⚠️ اکانت یافت نشد.", reply_markup=back_only(_back))
        return
    try:
        _item = await _acc_live_item(_su[0], _su[1])
        _profiles = await asyncio.to_thread(um.list_um_profiles, _su[0])
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خطا در خواندن از MikroTik:\n{e}",
                        reply_markup=back_only(_back))
        return
    if not _item:
        await safe_edit(q, "⚠️ این کاربر روی سرور پیدا نشد.",
                        reply_markup=back_only(_back))
        return
    await _render_mkt_profile_picker(
        q, _item, _profiles,
        f"adm:accplain:{acc_id}:{src}", f"adm:accprof:{acc_id}:{src}", _back)


async def _acc_reserve_picker_admin(update: Update, tg_id: int, acc_id: int):
    """ایجاد بسته رزرو برای اکانت از پنل مدیریت (نسخه 1.3.132؛ فقط مدیر اصلی).

    هرجا امکان فعال‌سازی/تمدید اکانت هست این دکمه کنارش آمده؛ این صفحه انتخاب
    محصول است و اگر اکانت رزرو داشته باشد اطلاعاتی از همان رزرو نشان می‌دهد.
    """
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back_acc = f"adm:acc:{acc_id}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ایجاد بسته رزرو برای اکانت فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back_acc))
        return
    _card = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
    if not _card:
        await safe_edit(q, "⚠️ اکانت یافت نشد یا متعلق به شما نیست.",
                        reply_markup=back_only("admin"))
        return
    if _card.get("reserve_product_id"):
        _txt = ("📦 این اکانت همین حالا بسته رزرو دارد:\n\n"
                f"📦 محصول: {_html.escape(str(_card.get('reserve_product_name') or 'ثبت شده'))}\n"
                f"⏱ مدت: {common.fmt_duration_days(_card.get('reserve_duration_days') or 0)}"
                + (f"\n📊 حجم: {fmt_bytes(_card.get('reserve_volume_bytes') or 0)}"
                   if _card.get("reserve_volume_bytes") else "")
                + "\n\nهر اکانت فقط یک بسته رزرو هم‌زمان دارد؛ پس از فعال‌شدن آن می‌توانید رزرو جدید بسازید.")
        await safe_edit(q, _txt, reply_markup=back_only(_back_acc))
        return
    _products = admin_service.admin_visible_products(admin_service.list_products())
    if not _products:
        await safe_edit(q, "⚠️ محصول فعالی برای رزرو وجود ندارد.",
                        reply_markup=back_only(_back_acc))
        return
    _items = [(f"📦 {common.product_display_name(p)} — {rial(p.price)}"
               + ("" if any(_w in str(p.name) for _w in ("روز", "ماه", "ساعت")) else f" — {common.fmt_duration_days(p.duration_days)}")
               + (f" — {fmt_bytes(p.volume_bytes)}"
                  if p.volume_bytes and "گیگ" not in str(p.name) else ""),
               f"adm:accnewreserveprod:{acc_id}:{p.id}") for p in _products]
    await safe_edit(
        q,
        f"📦 ایجاد بسته رزرو برای اکانت «{_html.escape(str(_card.get('username') or ''))}»\n\n"
        "محصول را انتخاب کنید؛ بسته رزرو فقط ثبت می‌شود و هنگام تمام‌شدن بسته فعلی "
        "(حجم یا زمان) یا با فعال‌سازی دستی جایگزین آن می‌شود:",
        reply_markup=list_keyboard(_items, _back_acc))


async def _acc_reserve_confirm_admin(update: Update, tg_id: int, acc_id: int, pid: int):
    """صفحه تأیید ایجاد بسته رزرو برای اکانت (نسخه 1.3.132)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back_acc = f"adm:acc:{acc_id}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ایجاد بسته رزرو برای اکانت فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back_acc))
        return
    _card = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
    if not _card:
        await safe_edit(q, "⚠️ اکانت یافت نشد یا متعلق به شما نیست.",
                        reply_markup=back_only("admin"))
        return
    if _card.get("reserve_product_id"):
        await _acc_reserve_picker_admin(update, tg_id, acc_id)
        return
    _prod = next((p for p in admin_service.list_products() if p.id == int(pid)), None)
    if not _prod:
        await safe_edit(q, "⚠️ محصول یافت نشد یا غیرفعال است.",
                        reply_markup=back_only(f"adm:accnewreserve:{acc_id}"))
        return
    _txt = (f"📦 ایجاد بسته رزرو برای اکانت «{_html.escape(str(_card.get('username') or ''))}»\n\n"
            f"📦 محصول رزرو: {_html.escape(str(_prod.name))}\n"
            f"💰 قیمت: {rial(_prod.price)}\n"
            f"⏱ مدت: {common.fmt_duration_days(_prod.duration_days)}"
            + (f"\n📊 حجم: {fmt_bytes(_prod.volume_bytes)}" if _prod.volume_bytes else "")
            + "\n\nبسته فعلی تغییری نمی‌کند و هزینه‌ای هم دریافت نمی‌شود؛ رزرو هنگام "
              "تمام‌شدن بسته فعلی یا با فعال‌سازی دستی اعمال می‌شود. مطمئن هستید؟")
    await safe_edit(q, _txt,
                    reply_markup=menu([[("✅ بله، ایجاد کن",
                                          f"adm:accnewreserveadd:{acc_id}:{int(pid)}")]],
                                      f"adm:accnewreserve:{acc_id}"))


async def _acc_reserve_add_admin(update: Update, tg_id: int, acc_id: int, pid: int):
    """اجرای ایجاد بسته رزرو برای اکانت (نسخه 1.3.132)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back_acc = f"adm:acc:{acc_id}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ایجاد بسته رزرو برای اکانت فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back_acc))
        return
    try:
        _res = await asyncio.to_thread(attach_reserve_for_admin, acc_id, pid, tg_id)
    except ValueError as e:
        await safe_edit(q, f"⚠️ ایجاد بسته رزرو انجام نشد: {e}",
                        reply_markup=back_only(_back_acc))
        return
    await _show_account_admin(
        update, tg_id, acc_id,
        notice=f"\n✅ بسته رزرو «{_res['product']}» برای اکانت ایجاد شد؛ "
               "هنگام تمام‌شدن بسته فعلی یا با فعال‌سازی دستی اعمال می‌شود.")


async def _acc_plain_enable_admin(update: Update, tg_id: int, acc_id: int, src: str):
    """فقط فعال‌سازی (بدون تغییر پروفایل و مصرف) اکانت از پیکر پروفایل (نسخه 1.3.122)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = _acc_return_cb(acc_id, src)
    _picker = f"adm:accen:{acc_id}:{src}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال‌سازی اکانت فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    _su = _acc_server_username(acc_id)
    if not _su:
        await safe_edit(q, "⚠️ اکانت یافت نشد.", reply_markup=back_only(_back))
        return
    try:
        await asyncio.to_thread(set_mikrotik_user_disabled_for_admin,
                                _su[0], _su[1], False, tg_id)
    except (ValueError, MikroTikClientError) as e:
        await safe_edit(q, f"⚠️ فعال‌سازی انجام نشد: {e}",
                        reply_markup=back_only(_picker))
        return
    await _render_acc_return(update, tg_id, src, acc_id)


async def _acc_profile_confirm_admin(update: Update, tg_id: int, acc_id: int,
                                       src: str, pidx: int):
    """صفحه تأیید تمدید اکانت با پروفایل انتخابی (نسخه 1.3.122)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = _acc_return_cb(acc_id, src)
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال‌سازی/تمدید اکانت فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    _su = _acc_server_username(acc_id)
    if not _su:
        await safe_edit(q, "⚠️ اکانت یافت نشد.", reply_markup=back_only(_back))
        return
    try:
        _item = await _acc_live_item(_su[0], _su[1])
        _profiles = await asyncio.to_thread(um.list_um_profiles, _su[0])
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خطا در خواندن از MikroTik:\n{e}",
                        reply_markup=back_only(_back))
        return
    if not _item or not (0 <= pidx < len(_profiles)):
        await safe_edit(q, "⚠️ پروفایل یافت نشد.", reply_markup=back_only(_back))
        return
    await _render_mkt_profile_confirm(
        q, _item, _profiles[pidx],
        f"adm:accprofok:{acc_id}:{pidx}:{src}", f"adm:accen:{acc_id}:{src}")


async def _acc_profile_execute_admin(update: Update, tg_id: int, acc_id: int,
                                       src: str, pidx: int):
    """اجرای تمدید اکانت با پروفایل انتخابی (نسخه 1.3.122)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = _acc_return_cb(acc_id, src)
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال‌سازی/تمدید اکانت فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    _su = _acc_server_username(acc_id)
    if not _su:
        await safe_edit(q, "⚠️ اکانت یافت نشد.", reply_markup=back_only(_back))
        return
    try:
        _profiles = await asyncio.to_thread(um.list_um_profiles, _su[0])
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خطا در خواندن از MikroTik:\n{e}",
                        reply_markup=back_only(_back))
        return
    if not (0 <= pidx < len(_profiles)):
        await safe_edit(q, "⚠️ پروفایل یافت نشد.", reply_markup=back_only(_back))
        return
    await safe_edit(q, "🔄 در حال تمدید کاربر روی سرور و صفرکردن مصرف… لطفاً صبر کنید.",
                    reply_markup=back_only(_back))
    try:
        _res = await asyncio.to_thread(renew_mikrotik_user_for_admin,
                                       _su[0], _su[1], _profiles[pidx], tg_id)
    except (ValueError, MikroTikClientError) as e:
        await safe_edit(q, f"⚠️ تمدید انجام نشد: {e}",
                        reply_markup=back_only(_back))
        return
    if _res.get("usage_zeroed"):
        _pw_note = ("\n🔑 رمز فعلی کاربر از سرور خوانده و در ربات ذخیره شد؛ رمز کاربر عوض نشد و کانفیگ فعلی‌اش معتبر است."
                    if _res.get("password_source") == "server"
                    else "\n🔑 رمز کاربر عوض نشد (با همان رمز ذخیره‌شده بازسازی شد).")
        await safe_edit(q, "✅ تمدید انجام شد و مصرف کاربر صفر شد.\n"
                        f"👤 {_su[1]} — 📦 {_profiles[pidx]}" + _pw_note,
                        reply_markup=menu([[("👤 مشاهده اکانت", f"adm:acc:{acc_id}")]], _back))
        return
    await safe_edit(q, "✅ تمدید/فعال‌سازی با پروفایل انجام شد؛ اما مصرف روی سرور صفر نشد.\n"
                    f"👤 {_su[1]} — 📦 {_profiles[pidx]}\n"
                    "⚠️ رمز فعلی کاربر نه در ربات ذخیره شده و نه از سرور خوانده شد؛ برای اینکه رمز کاربر عوض نشود، کاربر روی سرور بازسازی نشد. از صفحه اکانت می‌توانید «🔑 خواندن رمز از سرور» را بزنید تا رمز فعلی ذخیره شود و تمدید بعدی مصرف را هم صفر کند.",
                    reply_markup=menu([[("👤 مشاهده اکانت", f"adm:acc:{acc_id}")]], _back))


async def _toggle_mikrotik_user_admin(update: Update, tg_id: int, sid: int,
                                      page: int, flt: str, fidx: int,
                                      disabled: int):
    """فعال/غیرفعال‌کردن کاربر میکروتیک از لیست تفصیلی یک سرور (نسخه 1.3.116،
    فقط مدیر اصلی)؛ بعد از تغییر مستقیم به همان صفحه و فیلتر برمی‌گردد."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = f"adm:mktlist:{sid}:{page}:{flt}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال/غیرفعال‌کردن کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    try:
        _data, _item = await asyncio.to_thread(_mkt_pick_item, sid, flt, fidx)
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خطا در خواندن کاربران از MikroTik:\n{e}",
                        reply_markup=back_only(_back))
        return
    if not _item:
        await _show_mikrotik_users_admin(update, tg_id, sid, page, flt)
        return
    try:
        await asyncio.to_thread(set_mikrotik_user_disabled_for_admin,
                                sid, _item["username"], bool(disabled), tg_id)
    except (ValueError, MikroTikClientError) as e:
        await safe_edit(q, f"⚠️ تغییر وضعیت انجام نشد: {e}",
                        reply_markup=back_only(_back))
        return
    # بهینه‌سازی 1.3.119: همان آیتم محلی به‌روز و بدون خواندن دوباره سرور نمایش داده می‌شود
    _item["disabled"] = bool(disabled)
    _item["expiry_category"] = "expired" if disabled else "valid"
    await _show_mikrotik_users_admin(update, tg_id, sid, page, flt, preloaded=_data)


async def _toggle_all_mikrotik_user_admin(update: Update, tg_id: int, flt: str,
                                          page: int, disabled: int, fidx: int):
    """فعال/غیرفعال‌کردن کاربر میکروتیک از نمای «همه سرورها» (نسخه 1.3.116،
    فقط مدیر اصلی)؛ کاربر با اندیس در همان فیلتر پیدا می‌شود."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال/غیرفعال‌کردن کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    await safe_edit(q, "🛰 در حال خواندن کاربران سرورها… لطفاً صبر کنید.",
                    reply_markup=back_only("adm:allusersmkt"))
    _servers, _items_all, _errs = await _fetch_all_mkt_items()
    _items = _allmkt_filtered(_items_all, flt)
    if not (0 <= fidx < len(_items)):
        await _show_all_mikrotik_users_admin(update, tg_id, flt, page)
        return
    _item = _items[fidx]
    try:
        await asyncio.to_thread(set_mikrotik_user_disabled_for_admin,
                                _item["server_id"], _item["username"],
                                bool(disabled), tg_id)
    except (ValueError, MikroTikClientError) as e:
        await safe_edit(q, f"⚠️ تغییر وضعیت انجام نشد: {e}",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    # بهینه‌سازی 1.3.119: بدون خواندن دوباره همه سرورها
    _item["disabled"] = bool(disabled)
    _item["expiry_category"] = "expired" if disabled else "valid"
    await _show_all_mikrotik_users_admin(update, tg_id, flt, page,
                                         preloaded=(_servers, _items_all, _errs))


async def _render_mkt_profile_picker(q, item, profiles, plain_cb, prof_prefix,
                                   back_cb):
    """صفحه انتخاب پروفایل UM برای فعال‌سازی/تمدید کاربر میکروتیک (نسخه 1.3.116)."""
    _states = [str(x) for x in (item.get("um_states") or []) if str(x).strip()]
    _profs_now = [str(x) for x in (item.get("um_profiles") or []) if str(x).strip()]
    lines = [
        "▶️ فعال‌سازی/تمدید کاربر میکروتیک",
        f"👤 {item.get('username')} — 🖥 {item.get('server_name') or item.get('server_id') or 'سرور'}",
        f"وضعیت فعلی روی سرور: {'⛔ disabled (غیرفعال)' if item.get('disabled') else '🟢 فعال'}"
        + (f" | state پروفایل UM: {', '.join(_states)}" if _states else ""),
    ]
    if _profs_now:
        lines.append(f"پروفایل فعلی UM: {', '.join(_profs_now)}")
    lines += [
        "",
        "پروفایل را انتخاب کنید — با انتخاب هر پروفایل، انتساب قبلی حذف و پروفایل جدید فعال می‌شود؛ اعتبار از نو شروع می‌شود و مصرف کاربر (تب Users در UM) صفر می‌شود:",
        "",
    ]
    rows = [[("▶️ فقط فعال‌سازی (بدون تغییر پروفایل و مصرف)", plain_cb)]]
    for _idx, _pname in enumerate(profiles):
        rows.append([(f"📦 {_pname}", f"{prof_prefix}:{_idx}")])
    if not profiles:
        lines.append("⚠️ پروفایلی روی سرور پیدا نشد.")
    await safe_edit(q, "\n".join(lines), reply_markup=menu(rows, back_cb))


async def _render_mkt_profile_confirm(q, item, pname, exec_cb, back_cb):
    """صفحه تأیید تمدید کاربر میکروتیک با پروفایل انتخابی (مصرف صفر می‌شود)."""
    lines = [
        f"🔄 تمدید/فعال‌سازی با پروفایل «{pname}»؟",
        "",
        f"👤 {item.get('username')} — 🖥 {item.get('server_name') or item.get('server_id') or 'سرور'}",
        f"📦 پروفایل جدید: {pname}",
        "",
        "با تأیید: انتساب پروفایل قبلی حذف، پروفایل جدید فعال (اعتبار از نو شروع می‌شود)، مصرف کاربر صفر و کاربر از حالت disabled خارج می‌شود.",
    ]
    await safe_edit(q, "\n".join(lines),
                    reply_markup=menu(
                        [[("✅ بله، تمدید کن (مصرف صفر می‌شود)", exec_cb)]], back_cb))


async def _mkt_comment_prompt_admin(update: Update, context, tg_id: int, sid: int,
                                    page: int, flt: str, fidx: int):
    """پرسیدن کامنت کاربر MikroTik از لیست تفصیلی یک سرور (نسخه 1.3.153).

    برای هر کاربر زندهٔ سرور — چه اکانت ربات داشته باشد چه فقط روی MikroTik
    باشد. متن در فلو adm_mkt_comment ثبت می‌شود.
    """
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = f"adm:mktlist:{sid}:{page}:{flt}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ثبت کامنت کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    try:
        _data, _item = await asyncio.to_thread(_mkt_pick_item, sid, flt, fidx)
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خطا در خواندن کاربران از MikroTik:\n{e}",
                        reply_markup=back_only(_back))
        return
    if not _item:
        await _show_mikrotik_users_admin(update, tg_id, sid, page, flt)
        return
    set_state(context, "adm_mkt_comment", server_id=sid,
              username=str(_item.get("username") or ""), back=_back)
    _cur153 = str(_item.get("comment") or "").strip()
    await safe_edit(q, f"💬 کامنت کاربر «{_item.get('username')}» روی {_data.get('server_name') or sid}\n"
                    f"کامنت فعلی: {_cur153 or '—'}\n\n"
                    "متن کامنت را ارسال کنید (برای پاک‌کردن کامنت روی MikroTik: -):\n"
                    "اگر روی MikroTik کامنت باشد، همان می‌ماند؛ اگر نباشد، این متن روی MikroTik اضافه می‌شود.",
                    reply_markup=back_only(_back))


async def _allmkt_comment_prompt_admin(update: Update, context, tg_id: int, flt: str,
                                       page: int, fidx: int):
    """پرسیدن کامنت کاربر MikroTik از نمای «همه کاربران یکجا» (نسخه 1.3.153)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = f"adm:allmktpage:{page}:{flt}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ثبت کامنت کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    await safe_edit(q, "🛰 در حال خواندن کاربران سرورها… لطفاً صبر کنید.",
                    reply_markup=back_only("adm:allusersmkt"))
    _servers, _items_all, _errs = await _fetch_all_mkt_items()
    _items = _allmkt_filtered(_items_all, flt)
    if not (0 <= fidx < len(_items)):
        await _show_all_mikrotik_users_admin(update, tg_id, flt, page)
        return
    _item = _items[fidx]
    set_state(context, "adm_mkt_comment", server_id=int(_item["server_id"]),
              username=str(_item.get("username") or ""), back=_back)
    _cur153 = str(_item.get("comment") or "").strip()
    await safe_edit(q, f"💬 کامنت کاربر «{_item.get('username')}» روی {_item.get('server_name')}\n"
                    f"کامنت فعلی: {_cur153 or '—'}\n\n"
                    "متن کامنت را ارسال کنید (برای پاک‌کردن کامنت روی MikroTik: -):\n"
                    "اگر روی MikroTik کامنت باشد، همان می‌ماند؛ اگر نباشد، این متن روی MikroTik اضافه می‌شود.",
                    reply_markup=back_only(_back))


async def _mkt_activate_picker_admin(update: Update, tg_id: int, sid: int,
                                     page: int, flt: str, fidx: int):
    """بازکردن انتخاب پروفایل از لیست تفصیلی یک سرور (نسخه 1.3.116)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = f"adm:mktlist:{sid}:{page}:{flt}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال/تمدید کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    try:
        _data, _item = await asyncio.to_thread(_mkt_pick_item, sid, flt, fidx)
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خطا در خواندن کاربران از MikroTik:\n{e}",
                        reply_markup=back_only(_back))
        return
    if not _item:
        await _show_mikrotik_users_admin(update, tg_id, sid, page, flt)
        return
    try:
        _profiles = await asyncio.to_thread(um.list_um_profiles, sid)
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خواندن پروفایل‌های سرور ناموفق بود:\n{e}",
                        reply_markup=back_only(_back))
        return
    await _render_mkt_profile_picker(
        q, _item, _profiles,
        f"adm:mktset:{sid}:{page}:{flt}:{fidx}:0",
        f"adm:mktprof:{sid}:{page}:{flt}:{fidx}", _back)


async def _allmkt_activate_picker_admin(update: Update, tg_id: int, flt: str,
                                        page: int, fidx: int):
    """بازکردن انتخاب پروفایل از نمای همه سرورها (نسخه 1.3.116)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال/تمدید کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    await safe_edit(q, "🛰 در حال خواندن کاربران سرورها… لطفاً صبر کنید.",
                    reply_markup=back_only("adm:allusersmkt"))
    _servers, _items_all, _errs = await _fetch_all_mkt_items()
    _items = _allmkt_filtered(_items_all, flt)
    if not (0 <= fidx < len(_items)):
        await _show_all_mikrotik_users_admin(update, tg_id, flt, page)
        return
    _item = _items[fidx]
    try:
        _profiles = await asyncio.to_thread(um.list_um_profiles, _item["server_id"])
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خواندن پروفایل‌های سرور ناموفق بود:\n{e}",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    await _render_mkt_profile_picker(
        q, _item, _profiles,
        f"adm:allmktset:{flt}:{page}:0:{fidx}",
        f"adm:allmktprof:{flt}:{page}:{fidx}",
        f"adm:allmktpage:{page}:{flt}")


async def _mkt_profile_confirm_admin(update: Update, tg_id: int, sid: int,
                                     page: int, flt: str, fidx: int, pidx: int):
    """صفحه تأیید تمدید با پروفایل انتخابی از لیست یک سرور (نسخه 1.3.116)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = f"adm:mktlist:{sid}:{page}:{flt}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال/تمدید کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    try:
        _data, _item = await asyncio.to_thread(_mkt_pick_item, sid, flt, fidx)
        _profiles = await asyncio.to_thread(um.list_um_profiles, sid)
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خطا در خواندن از MikroTik:\n{e}",
                        reply_markup=back_only(_back))
        return
    if not _item or not (0 <= pidx < len(_profiles)):
        await _show_mikrotik_users_admin(update, tg_id, sid, page, flt)
        return
    await _render_mkt_profile_confirm(
        q, _item, _profiles[pidx],
        f"adm:mktprofok:{sid}:{page}:{flt}:{fidx}:{pidx}", _back)


async def _allmkt_profile_confirm_admin(update: Update, tg_id: int, flt: str,
                                        page: int, fidx: int, pidx: int):
    """صفحه تأیید تمدید با پروفایل انتخابی از نمای همه سرورها (نسخه 1.3.116)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال/تمدید کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    await safe_edit(q, "🛰 در حال خواندن کاربران سرورها… لطفاً صبر کنید.",
                    reply_markup=back_only("adm:allusersmkt"))
    _servers, _items_all, _errs = await _fetch_all_mkt_items()
    _items = _allmkt_filtered(_items_all, flt)
    if not (0 <= fidx < len(_items)):
        await _show_all_mikrotik_users_admin(update, tg_id, flt, page)
        return
    _item = _items[fidx]
    try:
        _profiles = await asyncio.to_thread(um.list_um_profiles, _item["server_id"])
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خواندن پروفایل‌های سرور ناموفق بود:\n{e}",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    if not (0 <= pidx < len(_profiles)):
        await _show_all_mikrotik_users_admin(update, tg_id, flt, page)
        return
    await _render_mkt_profile_confirm(
        q, _item, _profiles[pidx],
        f"adm:allmktprofok:{flt}:{page}:{fidx}:{pidx}",
        f"adm:allmktpage:{page}:{flt}")


async def _mkt_profile_ok_admin(update: Update, tg_id: int, sid: int,
                                page: int, flt: str, fidx: int, pidx: int):
    """اجرای تمدید با پروفایل انتخابی از لیست یک سرور (نسخه 1.3.116)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    _back = f"adm:mktlist:{sid}:{page}:{flt}"
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال/تمدید کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only(_back))
        return
    try:
        _data, _item = await asyncio.to_thread(_mkt_pick_item, sid, flt, fidx)
        _profiles = await asyncio.to_thread(um.list_um_profiles, sid)
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خطا در خواندن از MikroTik:\n{e}",
                        reply_markup=back_only(_back))
        return
    if not _item or not (0 <= pidx < len(_profiles)):
        await _show_mikrotik_users_admin(update, tg_id, sid, page, flt)
        return
    await safe_edit(q, "🔄 در حال تمدید کاربر روی سرور و صفرکردن مصرف… لطفاً صبر کنید.",
                    reply_markup=back_only(_back))
    try:
        _res = await asyncio.to_thread(renew_mikrotik_user_for_admin,
                                       sid, _item["username"], _profiles[pidx], tg_id)
    except (ValueError, MikroTikClientError) as e:
        await safe_edit(q, f"⚠️ تمدید انجام نشد: {e}",
                        reply_markup=back_only(_back))
        return
    if not _res.get("usage_zeroed"):
        await safe_edit(q, "✅ تمدید/فعال‌سازی با پروفایل انجام شد؛ اما مصرف روی سرور صفر نشد.\n"
                        f"👤 {_item['username']} — 📦 {_profiles[pidx]}\n"
                        "⚠️ رمز فعلی کاربر نه در ربات ذخیره شده و نه از سرور خوانده شد؛ برای اینکه رمز کاربر عوض نشود، کاربر روی سرور بازسازی نشد. با «🔑 خواندن رمز از سرور» در صفحه اکانت، رمز فعلی را ذخیره کنید تا تمدید بعدی مصرف را هم صفر کند.",
                        reply_markup=menu([[("📋 بازگشت به لیست", _back)]], _back))
        return
    if _res.get("password_source") == "server":
        await safe_edit(q, "✅ تمدید انجام شد و مصرف کاربر صفر شد.\n"
                        f"👤 {_item['username']} — 📦 {_profiles[pidx]}\n"
                        "🔑 رمز فعلی کاربر از سرور خوانده و در ربات ذخیره شد؛ رمز کاربر عوض نشد و کانفیگ فعلی‌اش معتبر است.",
                        reply_markup=menu([[("📋 بازگشت به لیست", _back)]], _back))
        return
    await _show_mikrotik_users_admin(update, tg_id, sid, page, flt)


async def _allmkt_profile_ok_admin(update: Update, tg_id: int, flt: str,
                                   page: int, fidx: int, pidx: int):
    """اجرای تمدید با پروفایل انتخابی از نمای همه سرورها (نسخه 1.3.116)."""
    q = update.callback_query
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ فعال/تمدید کاربر میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    await safe_edit(q, "🛰 در حال خواندن کاربران سرورها… لطفاً صبر کنید.",
                    reply_markup=back_only("adm:allusersmkt"))
    _servers, _items_all, _errs = await _fetch_all_mkt_items()
    _items = _allmkt_filtered(_items_all, flt)
    if not (0 <= fidx < len(_items)):
        await _show_all_mikrotik_users_admin(update, tg_id, flt, page)
        return
    _item = _items[fidx]
    try:
        _profiles = await asyncio.to_thread(um.list_um_profiles, _item["server_id"])
    except MikroTikClientError as e:
        await safe_edit(q, f"⚠️ خواندن پروفایل‌های سرور ناموفق بود:\n{e}",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    if not (0 <= pidx < len(_profiles)):
        await _show_all_mikrotik_users_admin(update, tg_id, flt, page)
        return
    await safe_edit(q, "🔄 در حال تمدید کاربر روی سرور و صفرکردن مصرف… لطفاً صبر کنید.",
                    reply_markup=back_only("adm:allusersmkt"))
    try:
        _res = await asyncio.to_thread(renew_mikrotik_user_for_admin,
                                       _item["server_id"], _item["username"],
                                       _profiles[pidx], tg_id)
    except (ValueError, MikroTikClientError) as e:
        await safe_edit(q, f"⚠️ تمدید انجام نشد: {e}",
                        reply_markup=back_only("adm:allusersmkt"))
        return
    if not _res.get("usage_zeroed"):
        await safe_edit(q, "✅ تمدید/فعال‌سازی با پروفایل انجام شد؛ اما مصرف روی سرور صفر نشد.\n"
                        f"👤 {_item['username']} — 📦 {_profiles[pidx]}\n"
                        "⚠️ رمز فعلی کاربر نه در ربات ذخیره شده و نه از سرور خوانده شد؛ برای اینکه رمز کاربر عوض نشود، کاربر روی سرور بازسازی نشد. با «🔑 خواندن رمز از سرور» در صفحه اکانت، رمز فعلی را ذخیره کنید تا تمدید بعدی مصرف را هم صفر کند.",
                        reply_markup=menu([[("📋 بازگشت به لیست", "adm:allusersmkt")]],
                                          "adm:allusersmkt"))
        return
    if _res.get("password_source") == "server":
        await safe_edit(q, "✅ تمدید انجام شد و مصرف کاربر صفر شد.\n"
                        f"👤 {_item['username']} — 📦 {_profiles[pidx]}\n"
                        "🔑 رمز فعلی کاربر از سرور خوانده و در ربات ذخیره شد؛ رمز کاربر عوض نشد و کانفیگ فعلی‌اش معتبر است.",
                        reply_markup=menu([[("📋 بازگشت به لیست", "adm:allusersmkt")]],
                                          "adm:allusersmkt"))
        return
    await _show_all_mikrotik_users_admin(update, tg_id, flt, page)


async def _show_mikrotik_servers_admin(update: Update, tg_id: int):
    """انتخاب سرور برای دیدن کاربران زنده میکروتیک (فقط مدیر اصلی)."""
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ لیست کاربران میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    servers = admin_service.list_servers()
    if not servers:
        await safe_edit(update.callback_query, "⚠️ سروری ثبت نشده است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    items = [(f"🖥 {s.name} — {s.host}:{s.effective_port}",
              f"adm:mktlist:{s.id}:1:all") for s in servers]
    await safe_edit(update.callback_query,
                    "🛰 کاربران میکروتیک — سرور را انتخاب کنید:\n"
                    "فهرست زنده از User Manager خوانده می‌شود و وضعیت هر کاربر در ربات هم کنارش نوشته می‌شود.",
                    reply_markup=list_keyboard(items, "adm:userssplit", cols=1))


async def _show_mikrotik_users_admin(update: Update, tg_id: int, sid: int,
                                     page: int = 1, flt: str = "all",
                                     preloaded=None):
    """فهرست صفحه‌بندی‌شده کاربران زنده یک MikroTik با تفکیک «در ربات / فقط میکروتیک».

    حذف هر کاربر فقط برای مدیر اصلی و با صفحه تأیید است؛ حذف از میکروتیک و ربات
    کامل انجام می‌شود و مستقیم به همین فهرست (همان صفحه و فیلتر) برمی‌گردد.
    """
    if await _deny(update, tg_id, "users"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ لیست کاربران میکروتیک فقط برای مدیر اصلی است.",
                        reply_markup=back_only("adm:userssplit"))
        return
    if flt not in ("all", "disabled") and not flt.startswith("q_"):
        flt = "all"
    if preloaded is not None:
        data = preloaded
    else:
        try:
            data = await asyncio.to_thread(list_mikrotik_users_for_admin, sid)
        except MikroTikClientError as e:
            await safe_edit(update.callback_query,
                            f"⚠️ خطا در خواندن کاربران از MikroTik:\n{e}",
                            reply_markup=back_only("adm:mktusers"))
            return
    all_items = data.get("items") or []
    items = _mkt_filtered_items(data, flt)
    per_page = 10
    total = len(items)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, int(page or 1)), pages)
    start = (page - 1) * per_page
    page_items = items[start:start + per_page]
    _flt_fa = (f"🔍 جستجو: «{flt[2:]}»" if flt.startswith("q_") else
               {"all": "همه کاربران روی سرور",
                "disabled": "⛔ غیرفعال‌های روی سرور"}[flt])
    _n_valid_mk = sum(1 for i in all_items if i.get("expiry_category") == "valid")
    lines = [f"🛰 کاربران میکروتیک — {data.get('server_name') or sid}",
             f"روی سرور: {len(all_items)} کاربر | ⛔ غیرفعال روی سرور: "
             f"{sum(1 for i in all_items if i.get('disabled'))}",
             f"🟢 غیرمنقضی: {_n_valid_mk} | ⏰ منقضی: {len(all_items) - _n_valid_mk}",
             f"نمایش: {_flt_fa} — صفحه {page} از {pages} ({total} کاربر)", ""]
    if not page_items:
        lines.append("• کاربری برای نمایش نیست.")
    rows = []
    for pos, it in enumerate(page_items):
        fidx = start + pos
        src_fa = " + ".join(
            "User Manager" if src == "user-manager" else
            ("PPP Secret" if src == "ppp-secret" else str(src))
            for src in (it.get("sources") or [])) or "—"
        _st = "⛔ غیرفعال" if it.get("disabled") else "🟢 فعال"
        _expw = (" | 🟢 غیرمنقضی" if it.get("expiry_category") == "valid"
                 else " | ⏰ منقضی") if it.get("in_bot") else ""
        _sh = (f" | 🔗 اتصال همزمان: {it['shared_users']}"
               if it.get("shared_users") else "")
        _badge = (f"👤 مالک تلگرام: {it['owner_telegram_id']}"
                  if it.get("owner_telegram_id") else "")
        _umst_vals = [str(x) for x in (it.get("um_states") or []) if str(x).strip()]
        _umst = f" | state: {','.join(_umst_vals)}" if _umst_vals else ""
        lines.append(f"• {it['username']} — {_st}{_expw}{_umst} — منبع: {src_fa}{_sh}"
                     + (" | 📦رزرو" if it.get("has_reserve") else "")
                     + (f"\n   {_badge}" if _badge else "")
                     + (f"\n   💬 {it['comment']}" if str(it.get("comment") or "").strip() else ""))
        _row = []
        if it.get("bot_account_id"):
            _row.append((f"👤 {it['username']}" + (" 📦" if it.get("has_reserve") else ""),
                         f"adm:acc:{it['bot_account_id']}"))
        if it.get("disabled"):
            _tg_label, _tg_cb = "▶️ فعال‌سازی/تمدید", f"adm:mktact:{sid}:{page}:{flt}:{fidx}"
        else:
            _tg_label, _tg_cb = "⏸ غیرفعال‌سازی", f"adm:mktset:{sid}:{page}:{flt}:{fidx}:1"
        _row.append((_tg_label, _tg_cb))
        _row.append(("💬 کامنت", f"adm:mktcmt:{sid}:{page}:{flt}:{fidx}"))
        _row.append(("🗑 حذف", f"adm:mktdel:{sid}:{page}:{flt}:{fidx}"))
        rows.append(_row)
    if data.get("errors"):
        lines.append("\n⚠️ خطا در خواندن بعضی منابع روی سرور: "
                     + " | ".join(str(e) for e in data["errors"]))
    rows.append([("✅ همه کاربران" if flt == "all" else "همه کاربران",
                  f"adm:mktlist:{sid}:1:all"),
                 ("✅ غیرفعال‌های سرور" if flt == "disabled" else "⛔ غیرفعال‌های روی سرور",
                  f"adm:mktlist:{sid}:1:disabled")])
    rows.append([((f"✅ 🔍 جستجو: «{flt[2:]}» (جستجوی دوباره)" if flt.startswith("q_")
                    else "🔍 جستجوی کاربر در این سرور"),
                  f"adm:mktsearch:{sid}")])
    rows.append([("📥 Import این سرور به ربات", f"adm:srvimport:{sid}")])
    if pages > 1:
        _nav = []
        if page > 1:
            _nav.append(("⏮ صفحه قبل", f"adm:mktlist:{sid}:{page - 1}:{flt}"))
        if page < pages:
            _nav.append(("⏭ صفحه بعد", f"adm:mktlist:{sid}:{page + 1}:{flt}"))
        if _nav:
            rows.append(_nav)
    # قانون همیشگی ربات: زیر هر گزارش/صفحه، دکمه‌های بازگشت + شروع مجدد + پنل مدیریت
    rows.append([("🔙 بازگشت", "adm:mktusers"),
                 ("🏠 شروع مجدد", "main"),
                 ("🛠 پنل مدیریت", "admin")])
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=menu(rows))


# ---------------------------------------------------------------------------
# سفارش‌ها
# ---------------------------------------------------------------------------
ORDER_FILTER_FA = {
    "all": "همه سفارش‌ها", "pending": "در انتظار پرداخت",
    "awaiting_receipt": "در انتظار رسید", "reviewing": "در حال بررسی",
    "paid": "پرداخت‌شده", "rejected": "ردشده", "canceled": "لغوشده",
}


async def _show_orders_admin(update: Update, tg_id: int, flt: str = "all"):
    if await _deny(update, tg_id, "orders"):
        return
    orders = admin_service.list_orders(
        flt if flt != "all" else None,
        support_admin_id=_support_scope_id(tg_id))
    _title = "🧾 سفارش‌های کاربران من" if _support_scope_id(tg_id) is not None else "🧾 سفارش‌ها"
    lines = [f"{_title} ({ORDER_FILTER_FA.get(flt, flt)}):\n"]
    for o in orders:
        lines.append(f"#{o['id']} — {o['product']} — {rial(o['amount'])} — "
                     f"{method_fa(o['method'])} — {status_fa(o['status'])} — کاربر #{o['user_tg']}")
    filters = [[(ORDER_FILTER_FA[f], f"adm:ord:{f}")] for f in
               ("all", "pending", "awaiting_receipt", "reviewing", "paid", "rejected", "canceled")]
    filters.append([("🗄 آرشیو سفارش‌های بالای ۳ ماه", "adm:ordarchive")])
    rows = []
    if _is_super_admin(tg_id):
        # حذف سفارش فقط مدیر اصلی؛ بعد از حذف مستقیم به همین فهرست برمی‌گردد
        for o in orders:
            rows.append([(f"🗑 حذف سفارش #{o['id']}", f"adm:orddel:{o['id']}:{flt}")])
    rows += filters
    await safe_edit(update.callback_query, "\n".join(lines) or "🧾 سفارشی نیست.",
                    reply_markup=menu(rows, "admin"))


# ---------------------------------------------------------------------------
# فروشندگان / کوپن / تیکت / آموزش / دکمه و متن / گزارش / مانیتورینگ / تنظیمات / بکاپ / خروجی
# ---------------------------------------------------------------------------
async def _show_sellers_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "sellers"):
        return
    sellers = admin_service.list_sellers()
    items = [(f"{'✅' if s.status == 'active' else '⏸'} {s.full_name or s.telegram_id} — {s.commission_rate}٪",
              f"adm:seller:{s.id}") for s in sellers]
    items.append(("➕ نماینده جدید", "adm:sellernew"))
    await safe_edit(update.callback_query, "🏪 مدیریت نمایندگان:",
                    reply_markup=list_keyboard(items, "admin", cols=1))


async def _show_seller_detail(update: Update, tg_id: int, sid: int):
    if await _deny(update, tg_id, "sellers"):
        return
    st = admin_service.seller_stats(sid)
    if not st:
        await safe_edit(update.callback_query, "⚠️ نماینده یافت نشد.",
                        reply_markup=back_only("adm:sellers"))
        return
    text = (f"🏪 {st['full_name'] or st['telegram_id']}\n\n👥 مشتری: {st['customer_count']}\n"
            f"💰 مجموع فروش: {rial(st['total_sales'])}\n🎁 موجودی پورسانت: {rial(st['wallet_balance'])}\n"
            f"📊 نرخ پورسانت: {st['commission_rate']}٪\nوضعیت: {status_fa(st['status'])}")
    rows = [
        [("✏️ نرخ پورسانت", f"adm:selleredit:{sid}")],
        [("💸 تسویه موجودی پورسانت", f"adm:sellerpay:{sid}")],
        [("⏯ فعال/مسدود", f"adm:sellertoggle:{sid}")],
        [("🗑 حذف نماینده", f"adm:sellerdel:{sid}")],
    ]
    await safe_edit(update.callback_query, text, reply_markup=menu(rows, "adm:sellers"))


async def _show_coupons_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "coupons"):
        return
    coupons = admin_service.list_coupons()
    lines = ["🎟 کدهای تخفیف:\n"]
    rows = []
    for c in coupons:
        lines.append(f"{'✅' if c.active else '⏸'} {c.code} — {c.percent or ''}٪"
                     + (f" یا {rial(c.fixed)}" if c.fixed else "")
                     + f" — مصرف: {c.used}/{c.max_uses or '∞'}")
        rows.append([(f"⏯ {c.code}", f"adm:coupontoggle:{c.id}"),
                     ("🗑", f"adm:coupondel:{c.id}")])
    rows.append([("➕ کد تخفیف جدید", "adm:couponnew")])
    await safe_edit(update.callback_query, "\n".join(lines), reply_markup=menu(rows, "admin"))


async def _show_tickets_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "tickets"):
        return
    tickets = admin_service.list_open_tickets(
        support_admin_id=_support_scope_id(tg_id))

    def _tlabel(t):
        if t.get("escalated"):
            route = "ارجاع به مدیر اصلی 🚨"
        elif t.get("assigned_admin"):
            route = f"پشتیبان: {t['assigned_admin']['display_name']}"
        else:
            route = "مدیر اصلی"
        return f"🎫 {t['tracking_no']} — {t['subject'][:35]} (کاربر #{t['user_tg']} — {route})"

    items = [(_tlabel(t), f"adm:ticket:{t['id']}") for t in tickets]
    if not items:
        await safe_edit(update.callback_query, "✅ تیکت بازی وجود ندارد.",
                        reply_markup=back_only("admin"))
        return
    await safe_edit(update.callback_query, "🎫 تیکت‌های باز:",
                    reply_markup=list_keyboard(items, "admin", cols=1))


async def _show_ticket_admin(update: Update, tg_id: int, ticket_id: int):
    if await _deny(update, tg_id, "tickets"):
        return
    t = admin_service.get_ticket(ticket_id, _support_scope_id(tg_id))
    if not t:
        await safe_edit(update.callback_query,
                        "⚠️ تیکت یافت نشد یا متعلق به شما نیست.",
                        reply_markup=back_only("adm:tickets"))
        return
    if t.get("escalated"):
        responsible = "مدیر اصلی (ارجاع‌شده 🚨)"
    elif t.get("assigned_admin"):
        responsible = t["assigned_admin"]["display_name"]
    else:
        responsible = "مدیر اصلی"
    lines = [f"🎫 {t['tracking_no']} — {t['subject']}",
             f"کاربر: #{t['user_tg']} | وضعیت: {status_fa(t['status'])}",
             f"مسئول پاسخ‌گویی: {responsible}", ""]
    for m in t["messages"]:
        if m["sender"] == "user":
            who = "کاربر"
        elif m.get("sender_admin"):
            who = m["sender_admin"]["display_name"]
        else:
            who = "مدیر"
        lines.append(f"{who}: {m['text']}")
    rows = [[("✉️ پاسخ", f"adm:ticketreply:{ticket_id}"),
             ("🔒 بستن تیکت", f"adm:ticketclose:{ticket_id}")]]
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=menu(rows, "adm:tickets"))


async def _show_tutorials_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "tutorials"):
        return
    items = [(f"📱 {fa}", f"adm:tut:{os}") for os, fa in admin_service.TUTORIAL_OS_FA.items()]
    await safe_edit(update.callback_query, "📘 آموزش‌ها — سیستم‌عامل را انتخاب کنید:",
                    reply_markup=list_keyboard(items, "admin"))


async def _show_tutorials_os_admin(update: Update, tg_id: int, os_type: str):
    if await _deny(update, tg_id, "tutorials"):
        return
    tuts = admin_service.list_tutorials(os_type)
    items = [(f"• {t['title']}", f"adm:tutshow:{t['id']}") for t in tuts]
    items.append(("➕ آموزش جدید", f"adm:tutnew:{os_type}"))
    await safe_edit(update.callback_query,
                    f"📘 آموزش‌های {admin_service.TUTORIAL_OS_FA.get(os_type, os_type)}:",
                    reply_markup=list_keyboard(items, "adm:tutorials"))


async def _show_buttons_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "buttons"):
        return
    buttons = admin_service.list_buttons("main")
    lines = ["🔘 دکمه‌های منوی اصلی (کلیک روی دکمه = فعال/غیرفعال):\n"]
    rows = []
    for b in buttons:
        lines.append(f"{'✅' if b.is_active else '⏸'} [{b.sort}] {b.label} → {b.action} ({b.role_scope})")
        rows.append([(f"⏯ {b.label[:20]}", f"adm:btntoggle:{b.id}"),
                     ("✏️ ویرایش", f"adm:btnedit:{b.id}")])
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=menu(rows, "admin"))


_BOT_TEXTS = (
    ("welcome", "🌹 پیام خوش‌آمد"),
    ("help", "📘 راهنما"),
    ("maintenance", "🔧 پیام تعمیرات"),
)


def _bot_text_label(key: str) -> str:
    return next((label for k, label in _BOT_TEXTS if k == key), key)


# متن‌های پیش‌فرض کد (همان‌هایی که init_db در دیتابیس seed می‌کند)؛ برای تشخیص
# «پیش‌فرض» از «ویرایش‌شده» با متن ذخیره‌شده مقایسه می‌شوند.
_CODE_TEXT_DEFAULTS = {
    "welcome": WELCOME,
    "help": HELP_TITLE + "\n\n" + HELP_TEXT,
    "maintenance": "🔧 سامانه در حال تعمیرات است و خرید/تمدید موقتاً غیرفعال می‌باشد.\nلطفاً کمی بعد دوباره تلاش کنید.",
}


def _effective_bot_text(key: str) -> tuple[str, bool]:
    """متن مؤثر هر متن ربات (سفارشی ذخیره‌شده یا پیش‌فرض کد) + وضعیت سفارشی‌بودن."""
    custom = admin_service.get_message_text(key) or ""
    default = _CODE_TEXT_DEFAULTS.get(key, "")
    if custom and custom != default:
        return custom, True
    return default, False


def _text_copy_rows(cur: str) -> list[list[InlineKeyboardButton]]:
    """دکمه‌های کپی متن فعلی تا مدیر آن را در قسمت نوشتن بچسباند و ویرایش کند.

    تلگرام متن را مستقیم داخل باکس نوشتن کاربر نمی‌گذارد؛ دکمه copy_text متن را
    در کلیپ‌بورد می‌گذارد و مدیر فقط پیست + اصلاح می‌کند (نه تایپ از صفر).
    سقف هر دکمه کپی ۲۵۶ نویسه است، پس متن بلندتر به بخش‌های حداکثر ۲۰۰ نویسه‌ای
    تقسیم می‌شود تا به ترتیب چسبانده شوند.
    """
    if not cur:
        return []
    try:
        from telegram import CopyTextButton
    except Exception:  # noqa: BLE001 — PTB قدیمی بدون copy_text
        return []
    chunks = [cur[i:i + 200] for i in range(0, len(cur), 200)]
    rows = []
    for idx, chunk in enumerate(chunks, 1):
        label = ("📋 کپی متن فعلی" if len(chunks) == 1
                 else f"📋 کپی بخش {idx} از {len(chunks)}")
        rows.append([InlineKeyboardButton(label, copy_text=CopyTextButton(text=chunk))])
    return rows


def _text_copy_hint(cur: str) -> str:
    if not cur:
        return "متن جدید کامل را ارسال کنید:"
    n_chunks = (len(cur) + 199) // 200
    if n_chunks <= 1:
        return ("برای ویرایش بدون تایپ دوباره، روی «📋 کپی متن فعلی» بزنید تا متن در حافظه "
                "کپی شود؛ در قسمت نوشتن بچسبانید (پیست کنید)، اصلاحش کنید و ارسال کنید.")
    return (f"این متن طولانی است؛ روی دکمه‌های کپی بخش ۱ تا {n_chunks} به ترتیب بزنید و هر "
            "بخش را در قسمت نوشتن بچسبانید تا متن کامل آماده شود، بعد اصلاح و ارسال کنید.")


async def _show_texts_admin(update: Update, tg_id: int, notice: str | None = None):
    if await _deny(update, tg_id, "texts"):
        return
    lines = ([notice, ""] if notice else []) + ["📝 متن‌های ربات:", "",
             "متن فعلی هر بخش همین پایین نوشته شده است؛ برای ویرایش روی نام آن بزنید و متن جدید کامل را ارسال کنید:", ""]
    rows = []
    for key, label in _BOT_TEXTS:
        cur, is_custom = _effective_bot_text(key)
        status = "ویرایش‌شده" if is_custom else "پیش‌فرض"
        shown = cur[:1100] + ("…" if len(cur) > 1100 else "")
        lines.append(f"{label} ({status}):")
        lines.append(shown or "—")
        lines.append("")
        rows.append([(f"{label} ({status})", f"adm:textedit:{key}")])
    await safe_edit(update.callback_query, "\n".join(lines).rstrip(),
                    reply_markup=menu(rows, "admin"))


async def _show_broadcast_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "broadcast"):
        return
    _scoped = _support_scope_id(tg_id) is not None
    items = [("👥 کاربران من" if _scoped else "👥 همه کاربران", "adm:bcaud:all"),
             ("✅ کاربران فعال من" if _scoped else "✅ کاربران فعال", "adm:bcaud:active_users"),
             ("⏰ کاربران منقضی‌شده من" if _scoped else "⏰ کاربران منقضی‌شده",
              "adm:bcaud:expired_users"),
             ("🛠 مدیران", "adm:bcaud:admins"),
             ("🏪 نمایندگان", "adm:bcaud:sellers")]
    _note = " (فقط کاربران شما)" if _scoped else ""
    await safe_edit(update.callback_query,
                    f"📣 مخاطب پیام همگانی را انتخاب کنید:{_note}",
                    reply_markup=two_col(items, "admin"))


async def _show_reports_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "reports"):
        return
    r = admin_service.reports()
    lines = ["📊 گزارش‌ها و حسابداری\n",
             f"👥 کاربران: {r['users_total']} | اکانت فعال: {r['active_accounts']}",
             f"💰 فروش امروز: {rial(r['revenue_today'])}",
             f"💰 فروش ۷ روز: {rial(r['revenue_week'])}",
             f"💰 فروش ۱ ماه: {rial(r['revenue_month'])}",
             f"💰 فروش کل: {rial(r['revenue_total'])}",
             f"🏦 بدهی کیف پول‌ها: {rial(r['wallet_liability'])}",
             f"🎁 پورسانت معرف‌ها: {rial(r['commissions_referrer'])}",
             f"🏪 پورسانت فروشندگان: {rial(r['commissions_seller'])}",
             f"🧾 هزینه‌های ماه: {rial(r['expenses_month'])}",
             f"📈 سود خالص ماه (فروش-هزینه): {rial(r['net_profit_month'])}", "",
             "🏆 پرفروش‌ترین محصولات:"]
    lines += [f"• {n}: {c} سفارش ({rial(s)})" for n, c, s in r["top_products"]]
    lines.append("🏪 پرفروش‌ترین نمایندگان:")
    lines += [f"• {n}: {c} سفارش ({rial(s)})" for n, c, s in r["top_sellers"]]
    lines.append("🧾 فروش‌های تأییدشده توسط مدیران میانی/نمایندگان:")
    if r.get("rep_approved"):
        for _ra in r["rep_approved"]:
            lines.append(f"• {_ra['name']} ({_ra['kind']}): {_ra['count']} فروش — {rial(_ra['total'])}")
            lines += [f"   - {pn}: ×{pc} ({rial(ps)})" for pn, pc, ps in _ra["products"]]
        lines.append(f"💰 جمع کل این فروش‌ها: {rial(r['rep_approved_total'])}")
    else:
        lines.append("• موردی ثبت نشده است.")
    lines.append("🌐 محبوب‌ترین لوکیشن‌ها:")
    lines += [f"• {n}: {c} سفارش" for n, c in r["top_locations"]]
    kb = menu([[("🧾 هزینه جدید", "adm:expnew"),
                ("🧾 لیست هزینه‌ها", "adm:expenses")]], "admin")
    await safe_edit(update.callback_query, "\n".join(lines), reply_markup=kb)


async def _show_expenses_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "reports"):
        return
    rows = admin_service.list_expenses(15)
    lines = ["🧾 هزینه‌های عملیاتی اخیر:\n"] + [
        f"• {e['category']} — {rial(e['amount'])} — {fmt_dt(e['created_at'], False)}"
        + (f" — {e['note']}" if e["note"] else "") for e in rows]
    _btns = [[(f"🗑 حذف: {e['category'][:24]} — {rial(e['amount'])}",
               f"adm:expdel:{e['id']}")] for e in rows]
    _btns.append([("➕ هزینه جدید", "adm:expnew")])
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=menu(_btns, "adm:reports"))


async def _show_monitor_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "monitoring"):
        return
    snap = admin_service.monitoring_snapshot()
    c = snap["counts"]
    lines = ["🖥 مانیتورینگ سیستم\n",
             f"⏳ رسید در انتظار: {c['pending_receipts']} | 🎫 تیکت باز: {c['open_tickets']}",
             f"💾 دیسک آزاد: {fmt_bytes(snap['disk']['free']) if snap['disk'] else '—'}",
             f"🧠 حافظه آزاد: {fmt_bytes(snap['mem']['available']) if snap['mem'] and snap['mem'].get('available') else '—'}",
             f"⏱ Load: {snap['load'][0]:.2f}" if snap["load"] else "⏱ Load: —",
             f"🗄 اندازه DB: {fmt_bytes(snap['db_size_bytes'])}" if snap["db_size_bytes"] is not None else "🗄 اندازه DB: —",
             f"💾 آخرین بکاپ: {(snap['last_backup'] or {}).get('filename', '—')}", ""]
    for s in snap["servers"]:
        if not s["is_active"]:
            lines.append(f"⏸ {s['name']}: غیرفعال")
            continue
        ok = await asyncio.to_thread(mt_client.test_connection, s["id"])
        if ok:
            try:
                online = await asyncio.to_thread(mt_client.count_online, s["id"])
            except MikroTikClientError:
                online = "؟"
            lines.append(f"✅ {s['name']}: آنلاین | اتصال فعال OpenVPN: {online} | "
                         f"پورت مؤثر API: {s['effective_port']}")
        else:
            lines.append(f"❌ {s['name']}: آفلاین/خطای اتصال (پورت مؤثر: {s['effective_port']})")
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=back_only("admin"))


async def _fa_bool(v: str) -> str:
    return "روشن ✅" if v == "true" else "خاموش"


async def _show_settings_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "settings"):
        return
    maint = admin_service.get_setting("maintenance_mode", "false")
    auto = admin_service.get_setting("auto_renew", "false")
    ref = admin_service.get_setting("referral_enabled", "true")
    _defovpn = admin_service.get_default_ovpn_file()
    _chan = admin_service.get_setting("channel_url", "") or "—"
    _rw = admin_service.get_setting("referral_reward_percent", "5")
    _dc = admin_service.get_setting("referral_discount_percent", "0")
    _cb156 = admin_service.get_setting("renewal_cashback_percent", "0")
    _thr157 = admin_service.get_setting("referral_renewal_gift_every", "15")
    text = ("⚙️ تنظیمات سیستم\n\n"
            f"🔧 حالت تعمیرات: {await _fa_bool(maint)}\n"
            f"🔄 تمدید خودکار سراسری: {await _fa_bool(auto)}\n"
            f"🎁 سیستم معرفی: {await _fa_bool(ref)}\n"
            f"💰 پاداش معرف (از مبلغ پرداختی خریدار): {_rw}٪\n"
            f"🏷 بازگشت به کیف پول خریدارِ دارای معرف (پس از خرید موفق — تخفیف مستقیم از مبلغ کم نمی‌شود): {_dc}٪\n"
            f"🎁 بازگشت تمدیدِ بدون معرف به کیف پول: {_cb156}٪\n"
            f"🎁 هدیه دعوت: هر ۵ خریدکننده + هر {_thr157} مجموع تمدید دعوت‌شده‌ها ← یک ماه پلن ۳۰ گیگ رایگان در رزرو معرف\n"
            f"💰 پاداش مدیر میانی: در خرید اول نصف درصد معرف با معرف تقسیم می‌شود؛ در تمدیدها کل درصد برای مدیر میانی است (معرف پاداشی نمی‌گیرد)\n\n"
            f"📎 فایل خام کانفیگ پیش‌فرض: {_defovpn['file_name'] if _defovpn else '—'}\n"
            f"📣 کانال اطلاع‌رسانی: {_chan}\n\n"
            f"💳 کارت: {settings.card_number or '—'}\n👤 صاحب حساب: {settings.card_holder or '—'}")
    rows = [
        [("🔧 تعمیرات", "adm:settoggle:maintenance_mode")],
        [("🔄 تمدید خودکار", "adm:settoggle:auto_renew")],
        [("🎁 معرفی دوستان", "adm:settoggle:referral_enabled")],
        [("💰 پاداش معرف (٪)", "adm:setcard:referral_reward_percent")],
        [("🏷 بازگشت کیف پول خریدار با معرف (٪)", "adm:setcard:referral_discount_percent")],
        [("🎁 بازگشت تمدید بدون معرف (٪)", "adm:setcard:renewal_cashback_percent")],
        [("🎁 هدیه تمدید دعوت (عدد)", "adm:setcard:referral_renewal_gift_every")],
        [("💳 شماره کارت", "adm:setcard:card_number")],
        [("👤 صاحب حساب", "adm:setcard:card_holder")],
        [("📝 یادداشت پرداخت", "adm:setcard:card_note")],
        [("📎 آپلود فایل خام کانفیگ پیش‌فرض", "adm:setovpn")],
    ]
    if _defovpn:
        rows.append([("🗑 حذف فایل خام پیش‌فرض", "adm:setovpndel")])
    rows.append([("📣 لینک کانال اطلاع‌رسانی", "adm:setcard:channel_url")])
    await safe_edit(update.callback_query, text, reply_markup=menu(rows, "admin"))


async def _show_test_config_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "settings"):
        return
    cfg = admin_service.get_test_config()
    _mb = (cfg.volume_bytes or 0) / (1024 * 1024)
    _vol = "نامحدود" if not cfg.volume_bytes else f"{_mb:g} مگابایت"
    _srv = admin_service.get_server(cfg.server_id) if cfg.server_id else None
    text = ("🧪 تنظیمات اکانت تست رایگان\n\n"
            f"وضعیت: {'✅ فعال' if cfg.is_active else '⏸ غیرفعال'}\n"
            f"⏱ مدت هر تست: {cfg.duration_hours} ساعت\n"
            f"📶 حجم هر تست: {_vol}\n"
            f"🔢 سقف استفاده هر کاربر: {cfg.max_per_user} بار\n"
            f"👑 مدیر اصلی: بدون محدودیت دفعات تست (حتی وقتی تست برای کاربران غیرفعال است)\n"
            f"🖥 سرور تست: {_srv.name if _srv else '— تنظیم نشده —'}\n"
            f"🔗 پروفایل MikroTik تست: {cfg.um_profile_name or '— (ساخت خودکار توسط ربات)'}")
    rows = [
        [("⏱ مدت تست (ساعت)", "adm:testcfg_hours")],
        [("📶 حجم تست (مگابایت)", "adm:testcfg_volume")],
        [("🔢 سقف استفاده هر کاربر", "adm:testcfg_max")],
        [("🖥 سرور تست", "adm:testcfgsrvpick")],
        [("📋 انتخاب پروفایل تست از سرور", "adm:testcfgprofiles")],
        [("✍️ نام پروفایل تست (دستی)", "adm:testcfgprofmanual")],
        [("⏯ فعال/غیرفعال کردن تست رایگان", "adm:testcfgtoggle")],
    ]
    await safe_edit(update.callback_query, text, reply_markup=menu(rows, "admin"))


def _forwarded_chat(message):
    """چت مبدأ پیام فورواردشده (کانال/گروه) یا None."""
    if message is None:
        return None
    _origin = getattr(message, "forward_origin", None)
    _chat = getattr(_origin, "chat", None) if _origin is not None else None
    if _chat is None:
        _chat = getattr(message, "forward_from_chat", None)
    if _chat is None:
        return None
    _cid = getattr(_chat, "id", None)
    try:
        _cid = int(_cid)
    except (TypeError, ValueError):
        return None
    _ctype = getattr(_chat, "type", "") or ""
    if _ctype and _ctype not in ("channel", "supergroup", "group"):
        return None
    _title = getattr(_chat, "title", None) or getattr(_chat, "username", None) or ""
    return _cid, _ctype, _title


async def handle_backup_channel_forward(update: Update, context, state=None) -> bool:
    """پیام فورواردشده از کانال = اتصال همان کانال به‌عنوان مقصد بکاپ (فقط مدیر اصلی)."""
    _found = _forwarded_chat(getattr(update, "message", None) or getattr(update, "effective_message", None))
    if not _found:
        return False
    _tg = getattr(getattr(update, "effective_user", None), "id", None)
    if _tg is None:
        return False
    if not _is_super_admin(_tg):
        return False
    _cid, _ctype, _title = _found
    admin_service.set_backup_channel_id(str(_cid))
    clear_state(context)
    await update.message.reply_text(
        f"✅ کانال مقصد بکاپ ذخیره شد:\n{_title or _cid}\n🆔 {_cid}\n"
        "از این به بعد بکاپ‌ها فقط به همین کانال ارسال می‌شوند.",
        reply_markup=back_only("adm:backup"))
    return True


async def _restore_backup_confirmed(update: Update, context, tg_id: int, bid: int) -> bool:
    """بازگردانی تأییدشده: بکاپ ایمنی -> رمزگشایی/اعتبارسنجی -> بستن اتصال‌ها -> اعمال -> ری‌استارت."""
    q = update.callback_query
    if await _deny(update, tg_id, "backup"):
        return True
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ بازگردانی بکاپ فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only("adm:backup"))
        return True
    b = next((x for x in admin_service.list_backups(30) if x["id"] == bid), None)
    if not b:
        await safe_edit(q, "⚠️ بکاپ یافت نشد.", reply_markup=back_only("adm:backup"))
        return True
    path = Path(b["path"]) / b["filename"]
    if not path.is_file():
        await safe_edit(q, "⚠️ فایل بکاپ روی سرور یافت نشد.", reply_markup=back_only("adm:backup"))
        return True
    await safe_edit(q, "⏳ در حال ساخت بکاپ ایمنی از وضعیت فعلی و آماده‌سازی بازگردانی...",
                    reply_markup=back_only("adm:backup"))
    try:
        await asyncio.to_thread(path.touch)  # حذف نشود (پرون بکاپ ایمنی آن را قدیمی‌ترین نمی‌بیند)
        safety = await asyncio.to_thread(backup_job)
    except Exception as e:  # noqa: BLE001
        safety = {"status": f"error: {e}", "filename": ""}
    if not safety or safety.get("status") != "ok":
        await safe_edit(q, f"⚠️ بکاپ ایمنی ساخته نشد؛ بازگردانی متوقف شد.\n{(safety or {}).get('status', '')}",
                        reply_markup=back_only("adm:backup"))
        return True
    staged = None
    try:
        staged = await asyncio.to_thread(decrypt_backup_to_staged, path)
        await asyncio.to_thread(engine.dispose)
        await asyncio.to_thread(apply_restored_backup, staged)
    except Exception as e:  # noqa: BLE001
        await safe_edit(q, "⚠️ بازگردانی ناموفق بود؛ تغییری در دیتابیس اعمال نشد.\n"
                        f"بکاپ ایمنی ساخته شد: {safety.get('filename', '')}\nعلت: {str(e)[:300]}",
                        reply_markup=back_only("adm:backup"))
        return True
    finally:
        if staged is not None:
            try:
                Path(staged).unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
    await safe_edit(q, f"✅ بازگردانی بکاپ «{b['filename']}» انجام شد.\n"
                    "ربات در حال راه‌اندازی مجدد است؛ چند ثانیه بعد در دسترس خواهد بود.",
                    reply_markup=back_only("admin"))
    asyncio.create_task(_restart_after_update())
    return True


async def _backup_now_send(update: Update, context, tg_id: int) -> bool:
    """ساخت بکاپ تازه و ارسال آن فقط به کانال مخصوص بکاپ (دکمه فوری/ارسال به کانال)."""
    q = update.callback_query
    if await _deny(update, tg_id, "backup"):
        return True
    if not _is_super_admin(tg_id):
        await safe_edit(q, "⛔ ساخت و ارسال بکاپ فقط برای مدیر اصلی مجاز است.",
                        reply_markup=back_only("adm:backup"))
        return True
    await asyncio.to_thread(backup_job)
    latest = admin_service.latest_backup()
    if latest and latest["status"] == "ok":
        if not admin_service.get_backup_channel_id():
            await safe_edit(q, "✅ بکاپ ساخته شد ولی هنوز کانال مقصد تنظیم نشده است؛ "
                            "فایل فقط روی سرور ذخیره شد و جایی ارسال نشد.\n"
                            "از دکمه «🔗 تغییر لینک کانال بکاپ» کانال را وصل کنید.",
                            reply_markup=back_only("adm:backup"))
        else:
            try:
                await send_backup_to_channel(context.bot, latest)
                await safe_edit(q, "✅ بکاپ رمزنگاری‌شده ساخته و به کانال ارسال شد.",
                                reply_markup=back_only("adm:backup"))
            except Exception as e:  # noqa: BLE001
                await safe_edit(q, f"⚠️ بکاپ ساخته شد ولی ارسال به کانال ناموفق بود:\n{str(e)[:300]}",
                                reply_markup=back_only("adm:backup"))
    else:
        await safe_edit(q, f"⚠️ بکاپ ناموفق بود: {(latest or {}).get('status')}",
                        reply_markup=back_only("adm:backup"))
    return True


async def _show_backup_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "backup"):
        return
    try:
        admin_service.ensure_backup_defaults()
    except Exception:  # noqa: BLE001
        pass
    backups = admin_service.list_backups(7)
    _time_s = admin_service.get_backup_time()
    _chan = admin_service.get_backup_channel_id() or "— تنظیم نشده"
    _auto_s = admin_service.get_backup_auto_send()
    lines = ["💾 بکاپ‌های سیستم (رمزنگاری‌شده):\n",
             f"🕒 ساعت بکاپ روزانه: {_time_s} (به وقت ایران)",
             f"🔁 ارسال خودکار روزانه: {'روشن ✅' if _auto_s else 'خاموش ❌'}",
             f"📣 کانال دریافت بکاپ: {_chan}\n"]
    rows = [
        [("⚡ بکاپ سریع و ارسال به کانال", "adm:backupnow")],
        [("🔁 ارسال خودکار روزانه", "adm:backupauto")],
        [("🕒 ساعت بکاپ روزانه", "adm:backuptime")],
        [("🔗 تغییر لینک کانال بکاپ", "adm:backupchannel")],
    ]
    for b in backups:
        lines.append(f"• {b['filename']} — {b['status']} — "
                     f"{'🔒' if b['is_encrypted'] else 'بدون رمز'} — {fmt_bytes(b['size_bytes'])} — "
                     f"{fmt_dt(b['created_at'], False)}")
        rows.append([(f"📤 به کانال {b['filename'][:20]}", f"adm:backupsend:{b['id']}"),
                     ("♻️ بازگردانی", f"adm:backuprestore:{b['id']}")])
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=menu(rows, "admin"))


async def _show_exports_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "reports"):
        return
    items = [("👥 کاربران", "adm:exp:users"), ("🧾 سفارش‌ها", "adm:exp:orders"),
             ("💳 تراکنش‌های کیف پول", "adm:exp:transactions"),
             ("🎁 پورسانت‌ها", "adm:exp:commissions"),
             ("🏪 فروشندگان", "adm:exp:sellers"), ("📶 مصرف کاربران", "adm:exp:usage")]
    await safe_edit(update.callback_query, "📤 نوع خروجی Excel را انتخاب کنید:",
                    reply_markup=list_keyboard(items, "admin", cols=2))


def _is_super_admin(tg_id: int) -> bool:
    if tg_id in (settings.super_admin_ids or []):
        return True
    a = common.get_admin_row(tg_id)
    return bool(a and a.is_super)


async def _restart_after_update() -> None:
    """راه‌اندازی مجدد نرم پس از آپدیت: جایگزینی پروسس جاری با کد جدید (همان PID)."""
    await asyncio.sleep(2)
    try:
        os.chdir(str(updater.REPO_DIR))
        os.environ["PYTHONPATH"] = str(updater.REPO_DIR)
        os.execv(sys.executable, [sys.executable, "-m", "app.main"])
    except Exception:  # noqa: BLE001
        pass


async def _show_update_admin(update: Update, tg_id: int):
    if await _deny(update, tg_id, "settings"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ آپدیت ربات فقط برای مدیر اصلی (Super Admin) مجاز است.",
                        reply_markup=back_only("admin"))
        return
    info = await asyncio.to_thread(updater.repo_info)
    text = ("🔄 آپدیت ربات از GitHub\n\n"
            f"🤖 نسخه فعلی: {info['version']}\n"
            f"📌 کامیت: {info['commit']}\n"
            f"🌿 شعبه: {info['branch']}\n"
            f"📁 وضعیت فایل‌ها: {'تغییرات ذخیره‌نشده دارد' if info['dirty'] else 'تمیز'}\n\n"
            "با دکمه زیر آخرین نسخه از GitHub دریافت و نصب می‌شود و ربات "
            "به‌صورت خودکار راه‌اندازی مجدد خواهد شد.\n"
            "برای بازگشت به یک نسخه خاص، دکمه «انتخاب نسخه» را بزنید.")
    kb = menu([
        [("🔄 دریافت و نصب آپدیت", "adm:updateNow")],
        [("🧭 انتخاب نسخه خاص / بازگشت", "adm:versions")],
    ], "admin")
    await safe_edit(update.callback_query, text, reply_markup=kb)


async def _show_versions_admin(update: Update, tg_id: int, page: int = 0):
    """فهرست نسخه‌ها برای انتخاب نسخه خاص (فقط مدیر اصلی) — با صفحه‌بندی."""
    if await _deny(update, tg_id, "settings"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ انتخاب نسخه ربات فقط برای مدیر اصلی (Super Admin) مجاز است.",
                        reply_markup=back_only("adm:update"))
        return
    await safe_edit(update.callback_query, "🧭 در حال دریافت فهرست نسخه‌ها از GitHub…",
                    reply_markup=back_only("adm:update"))
    info = await asyncio.to_thread(updater.repo_info)
    base = await asyncio.to_thread(updater.base_version)
    versions = await asyncio.to_thread(updater.list_recent_versions, 100)
    if not versions:
        await safe_edit(update.callback_query,
                        "⚠️ فهرست نسخه‌ها دریافت نشد (احتمالاً محدودیت دسترسی GitHub یا قطعی شبکه).\n"
                        "چند دقیقه دیگر دوباره تلاش کنید.",
                        reply_markup=back_only("adm:update"))
        return
    parsed = []
    bp_bases = set()
    for tv in versions:
        disp, is_bp = updater.display_version(tv)
        parsed.append((tv, disp, is_bp))
        if is_bp:
            bp_bases.add(disp)
    entries = []
    for tv, disp, is_bp in parsed:
        if not is_bp and disp in bp_bases:
            continue  # نسخه اصلیِ بدون انتخاب نسخه؛ بک‌پورتش (با ⟳) در فهرست هست
        entries.append((tv, disp, is_bp))
    per_page = 10
    total_pages = max(1, (len(entries) + per_page - 1) // per_page)
    page = min(max(0, page), total_pages - 1)
    chunk = entries[page * per_page:(page + 1) * per_page]
    rows = []
    for tv, disp, is_bp in chunk:
        label = f"{'✅' if tv == info['version'] else '📦'} {disp}"
        if is_bp:
            label += " ⟳"
        if tv == info["version"]:
            label += " (جاری)"
        rows.append([(label, f"adm:ver:{tv}:{page}")])
    nav = []
    if page > 0:
        nav.append(("⬅️ قبلی", f"adm:vers:{page - 1}"))
    nav.append((f"📄 صفحه {page + 1} از {total_pages}", f"adm:vers:{page}"))
    if page < total_pages - 1:
        nav.append(("بعدی ➡️", f"adm:vers:{page + 1}"))
    rows.append(nav)
    header = ("🧭 نسخه موردنظر را انتخاب کنید:\n\n"
              f"🤖 نسخه جاری ربات: {info['version']}")
    if base and base != info["version"]:
        header += f"\n🧩 این بیلد بر اساس نسخه {base} ساخته شده است."
    header += ("\nعلامت ⟳ یعنی این بیلد قابلیت «انتخاب نسخه» را هم دارد.\n"
               "نسخه‌های قدیمی‌تر از ۱.۳.۹۰ انتخاب نسخه ندارند.\n"
               "با انتخاب هر نسخه، همان نسخه نصب و ربات راه‌اندازی مجدد می‌شود. "
               "داده‌ها و تنظیمات ذخیره‌شده دست‌نخورده می‌مانند.")
    await safe_edit(update.callback_query, header,
                    reply_markup=menu(rows, "adm:update"))


async def _confirm_version_admin(update: Update, tg_id: int, version: str, page: int = 0):
    """تأیید نهایی نصب نسخه انتخاب‌شده (فقط مدیر اصلی)."""
    if await _deny(update, tg_id, "settings"):
        return
    if not _is_super_admin(tg_id):
        await safe_edit(update.callback_query,
                        "⛔ انتخاب نسخه ربات فقط برای مدیر اصلی (Super Admin) مجاز است.",
                        reply_markup=back_only("adm:update"))
        return
    if not updater.is_valid_version(version):
        await safe_edit(update.callback_query, "⚠️ نسخه نامعتبر است.",
                        reply_markup=back_only(f"adm:vers:{page}"))
        return
    cur = updater.repo_info()["version"]
    disp, is_bp = updater.display_version(version)
    if is_bp:
        title = (f"🧭 نصب نسخه {disp} (بیلد {version} با قابلیت انتخاب نسخه) "
                 f"روی نسخه جاری ({cur})؟")
    else:
        title = f"🧭 نصب نسخه {version} روی نسخه جاری ({cur})؟"
    kb = menu([
        [("✅ بله، نصب نسخه و ری‌استارت", f"adm:vergo:{version}")],
        [("❌ انصراف", f"adm:vers:{page}")],
    ], f"adm:vers:{page}")
    await safe_edit(update.callback_query,
                    title + "\n\n"
                    "⚠️ ربات چند ثانیه ری‌استارت می‌شود و کد نسخه انتخاب‌شده جایگزین کد فعلی خواهد شد.\n"
                    "ستون‌های اضافه‌شده به دیتابیس توسط نسخه‌های جدیدتر حذف نمی‌شوند و مشکلی ایجاد نمی‌کنند.",
                    reply_markup=kb)

# ---------------------------------------------------------------------------
# روتر Callback مدیریت
# ---------------------------------------------------------------------------
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE,
                          data: str, tg_id: int) -> bool:
    q = update.callback_query
    if data == "admin":
        await _clear_admin_chat(update, context, tg_id)
        await _show_admin_home(update, tg_id, context)
        return True
    if data == "adm_receipts" or data == "adm:receipts":
        await _show_pending_receipts(update, tg_id)
        return True
    if data == "adm_reserves" or data == "adm:reserves":
        await _show_reserve_accounts_admin(update, tg_id)
        return True
    if data.startswith("receipt:"):
        _, rid, act = data.split(":")
        await _review_receipt(update, context, int(rid), act, tg_id)
        return True
    if not data.startswith("adm:"):
        return False
    route = data[4:]

    # حالت نما (نسخه 1.3.166): ورود به نمای کاربر/مدیر میانی — فقط مدیر اصلی
    if route == "pvdemo":
        await _show_pv_demo_menu(update, tg_id)
        return True
    if route == "pvselfuser":
        await _pv_enter_user(update, context, tg_id, tg_id, generic=True)
        return True
    if route == "pvusers":
        await _show_pv_user_picker(update, tg_id)
        return True
    if route == "pvusersearch":
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ حالت نما فقط برای مدیر اصلی مجاز است.",
                            reply_markup=back_only("admin"))
            return True
        set_state(context, "adm_pv_user_search")
        await safe_edit(q, "🔍 نام، نام کاربری، آیدی تلگرام، شماره موبایل، یا بخشی از نام کاربری/کامنت اکانت میکروتیک را ارسال کنید:",
                        reply_markup=back_only("adm:pvusers"))
        return True
    if route.startswith("pvu:"):
        _pvu_rec = _pv_user_record_by_id(route.split(":")[1])
        if _pvu_rec is None:
            await safe_edit(q, "⚠️ کاربر یافت نشد.", reply_markup=back_only("adm:pvusers"))
            return True
        _pvu_tg, _pvu_name = _pvu_rec
        if int(_pvu_tg) > 0:
            await _pv_enter_user(update, context, tg_id, int(_pvu_tg), generic=False)
        else:
            # کاربر placeholder میکروتیک: تلگرام ندارد ولی نمای رباتش باز می‌شود (نسخه 1.3.172)
            await _pv_enter_resolved(
                update, context, tg_id, int(_pvu_tg),
                f"نمای کاربر میکروتیک: {_pvu_name} (بدون تلگرام)")
        return True
    if route.startswith("pvacc:"):
        await _pv_enter_account(update, context, tg_id, int(route.split(":")[1]))
        return True
    if route.startswith("pvmt:"):
        _pvmt_parts = route.split(":", 2)
        await _pv_enter_mikrotik(update, context, tg_id, int(_pvmt_parts[1]),
                                 _pvmt_parts[2] if len(_pvmt_parts) > 2 else "")
        return True
    if route == "pvmidauto":
        _mids_auto = _pv_support_admin_rows()
        if not _mids_auto:
            await safe_edit(q, "⚠️ مدیر میانی فعالی ثبت نشده است.",
                            reply_markup=back_only("admin"))
            return True
        await _pv_enter_mid(update, context, tg_id, _mids_auto[0][0], auto=True)
        return True
    if route == "pvmids":
        await _show_pv_mid_picker(update, tg_id)
        return True
    if route.startswith("pvm:"):
        await _pv_enter_mid(update, context, tg_id, int(route.split(":")[1]))
        return True

    if route == "home":
        await _clear_admin_chat(update, context, tg_id)
        await _show_admin_home(update, tg_id, context)
    elif route == "idvs":
        await _show_identity_requests(update, tg_id)
    elif route.startswith("idvok:"):
        await _review_identity(update, context, int(route.split(":")[1]), True, tg_id)
    elif route.startswith("idvno:"):
        await _review_identity(update, context, int(route.split(":")[1]), False, tg_id)
    elif route == "syncrategb":
        await _sync_rate_prompt_admin(update, context, tg_id, "gb")
        return True
    elif route == "syncratemonth":
        await _sync_rate_prompt_admin(update, context, tg_id, "month")
        return True
    elif route == "prodsync":
        await _prodsync_server_picker_admin(update, tg_id)
        return True
    elif route.startswith("prodsyncsrv:"):
        await _prodsync_preview_admin(update, tg_id, int(route.split(":")[1]))
        return True
    elif route.startswith("prodsyncall:"):
        await _prodsync_all_admin(update, tg_id, int(route.split(":")[1]))
        return True
    elif route == "prodnamesnorm":
        await _prod_names_norm_admin(update, tg_id)
        return True
    elif route == "products":
        await _show_products_admin(update, tg_id)
    elif route.startswith("prod:"):
        await _show_product_detail(update, tg_id, int(route.split(":")[1]))
    elif route.startswith("prodaccs:"):
        _pp = route.split(":")
        await _show_product_accounts_admin(update, tg_id, int(_pp[1]),
                                           int(_pp[2]) if len(_pp) > 2 else 1)
    elif route.startswith("prodaccdelok:"):
        _, _accid, _pid, _page = route.split(":")
        _accid, _pid, _page = int(_accid), int(_pid), int(_page)
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ حذف اکانت فقط برای مدیر اصلی است.",
                            reply_markup=back_only(f"adm:prodaccs:{_pid}:{_page}"))
            return True
        if await _deny(update, tg_id, "products"):
            return True
        try:
            await asyncio.to_thread(delete_account_for_admin, _accid, tg_id)
        except (ValueError, MikroTikClientError) as e:
            await safe_edit(q, f"⚠️ حذف اکانت انجام نشد: {e}",
                            reply_markup=back_only(f"adm:prodaccs:{_pid}:{_page}"))
            return True
        # مستقیم به فهرست اکانت‌های همان محصول برمی‌گردد تا حذف بعدی همان‌جا انجام شود
        await _show_product_accounts_admin(update, tg_id, _pid, _page)
    elif route.startswith("prodaccdel:"):
        _, _accid, _pid, _page = route.split(":")
        _accid, _pid, _page = int(_accid), int(_pid), int(_page)
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ حذف اکانت فقط برای مدیر اصلی است.",
                            reply_markup=back_only(f"adm:prodaccs:{_pid}:{_page}"))
            return True
        if await _deny(update, tg_id, "products"):
            return True
        c = admin_service.get_account_card(_accid, _support_scope_id(tg_id))
        if not c:
            await safe_edit(q, "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only(f"adm:prodaccs:{_pid}:{_page}"))
            return True
        await safe_edit(q, _acc_admin_text(c) +
                        "\n\n⚠️ <b>حذف اکانت</b>: این اکانت از روی MikroTik و دیتابیس حذف می‌شود "
                        "و قابل برگشت نیست. مطمئن هستید؟",
                        reply_markup=menu(
                            [[("✅ بله، حذف شود", f"adm:prodaccdelok:{_accid}:{_pid}:{_page}")]],
                            f"adm:prodaccs:{_pid}:{_page}"),
                        parse_mode="HTML")
    elif route.startswith("prodedit:"):
        _, pid, field = route.split(":")
        if await _deny(update, tg_id, "products"):
            return True
        set_state(context, "adm_prod_edit", pid=int(pid), field=field)
        _p_cur125 = admin_service.get_product(int(pid))
        _p_label125 = PROD_FIELD_FA.get(field, field)
        _p_val125 = None
        if _p_cur125:
            _p_val125 = {
                "name": _p_cur125.name, "price": rial(_p_cur125.price),
                "duration_days": common.fmt_duration_days(_p_cur125.duration_days),
                "volume_gb": fmt_bytes(_p_cur125.volume_bytes),
                "um_profile_name": _p_cur125.um_profile_name or "— (ساخت خودکار ربات)",
                "description": _p_cur125.description, "sort": _p_cur125.sort,
            }.get(field)
        _p_line125 = _cur_line(_p_label125, _p_val125) if _p_cur125 else ""
        _p_hint148 = ("\n(فقط عدد صحیح مثبت بنویسید؛ اعشار، صفر و منفی پذیرفته نمی‌شود.)"
                      if field in ("duration_days", "volume_gb") else "")
        await safe_edit(q, _p_line125 + f"✏️ مقدار جدید «{_p_label125}» را ارسال کنید:{_p_hint148}",
                        reply_markup=back_only(f"adm:prod:{pid}"))
    elif route.startswith("prodtoggle:"):
        pid = int(route.split(":")[1])
        if not await _deny(update, tg_id, "products"):
            admin_service.toggle_product(pid)
            await _show_product_detail(update, tg_id, pid)
    elif route.startswith("proddelok:"):
        _pid = int(route.split(":")[1])
        if await _deny(update, tg_id, "products"):
            return True
        try:
            admin_service.delete_product(_pid)
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"adm:prod:{_pid}"))
            return True
        await _show_products_admin(update, tg_id)
    elif route.startswith("proddel:"):
        _pid = int(route.split(":")[1])
        if await _deny(update, tg_id, "products"):
            return True
        _p = admin_service.get_product(_pid)
        if not _p:
            await safe_edit(q, "⚠️ محصول یافت نشد.", reply_markup=back_only("adm:products"))
            return True
        kb = menu([
            [("✅ بله، حذف کن", f"adm:proddelok:{_pid}"),
             ("❌ انصراف", f"adm:prod:{_pid}")],
        ])
        await safe_edit(q, f"🗑 مطمئن هستید محصول «{_p.name}» حذف شود؟\n"
                        "محصولی که اکانت یا سفارش دارد حذف نخواهد شد و باید غیرفعال شود.",
                        reply_markup=kb)
    elif route.startswith("prodprofiles:"):
        pid = int(route.split(":")[1])
        if await _deny(update, tg_id, "products"):
            return True
        p = admin_service.get_product(pid)
        if not p:
            await safe_edit(q, "⚠️ محصول یافت نشد.", reply_markup=back_only("adm:products"))
            return True
        srv_ids = [int(x) for x in (p.server_ids or [])] or \
            [sv.id for sv in admin_service.list_servers() if sv.is_active][:1]
        names: list[str] = []
        errs: list[str] = []
        for _sid in srv_ids:
            try:
                for _n in await asyncio.to_thread(um.list_um_profiles, _sid):
                    if _n not in names:
                        names.append(_n)
            except Exception as e:  # noqa: BLE001
                errs.append(f"سرور {_sid}: {e}")
        rows = []
        for _n in names:
            if len(_n.encode("utf-8")) <= 55:
                rows.append([(f"🔗 {_n[:45]}", f"adm:prodprofset:{pid}:{_n}")])
        rows.append([("✍️ ورود دستی نام پروفایل", f"adm:prodedit:{pid}:um_profile_name")])
        rows.append([("🧹 حذف اتصال پروفایل (ساخت خودکار ربات)", f"adm:prodprofset:{pid}:")])
        _txt = "📋 پروفایل‌های User Manager روی سرورهای مرتبط با محصول را انتخاب کنید:"
        if errs:
            _txt += "\n⚠️ " + "؛ ".join(errs)[:300]
        if not names:
            _txt += "\n(هیچ پروفایلی خوانده نشد؛ می‌توانید نام را دستی وارد کنید.)"
        await safe_edit(q, _txt, reply_markup=menu(rows, f"adm:prod:{pid}"))
    elif route.startswith("prodprofset:"):
        _, _pid_s, _name = route.split(":", 2)
        if await _deny(update, tg_id, "products"):
            return True
        admin_service.update_product_field(int(_pid_s), "um_profile_name", _name or "-")
        await _show_product_detail(update, tg_id, int(_pid_s))
    elif route.startswith("prodnewsrv:"):
        _sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "products"):
            return True
        _buf = _prod_new_buf(context)
        if _buf is None:
            await safe_edit(q, "⚠️ این مرحله منقضی شده است؛ ساخت محصول را از ابتدا شروع کنید.",
                            reply_markup=back_only("adm:products"))
            return True
        _buf["_profile_server_id"] = _sid
        set_state(context, "adm_prod_new", step=len(PROD_NEW_STEPS) - 1, buf=_buf)
        _srv = admin_service.get_server(_sid)
        _srv_name = _srv.name if _srv else str(_sid)
        _foot = [[("✍️ ورود دستی نام پروفایل", "adm:prodnewprofmanual")],
                 [("🧹 ساخت خودکار ربات (بدون پروفایل اختصاصی)", "adm:prodnewprofauto")],
                 [("🖥 انتخاب سرور دیگر", "adm:prodnewprofback")]]
        try:
            _names = await asyncio.to_thread(um.list_um_profiles, _sid)
        except Exception as e:  # noqa: BLE001
            await safe_edit(q, f"⚠️ خواندن پروفایل‌های سرور «{_srv_name}» ناموفق بود:\n{e}\n\n"
                            "می‌توانید نام پروفایل را دستی وارد کنید.",
                            reply_markup=menu(_foot, "adm:prodnewprofback"))
            return True
        _rows = [[(f"🔗 {_n[:45]}", f"adm:prodnewprof:{_n}")]
                 for _n in _names
                 if len(_n.encode("utf-8")) + len("adm:prodnewprof:") <= 64]
        _rows += _foot
        _txt = f"📋 پروفایل User Manager سرور «{_srv_name}» را انتخاب کنید:"
        if not _names:
            _txt += "\n(پروفایلی خوانده نشد؛ نام را می‌توانید دستی وارد کنید.)"
        await safe_edit(q, _txt, reply_markup=menu(_rows, "adm:prodnewprofback"))
    elif route.startswith("prodnewprof:"):
        if await _deny(update, tg_id, "products"):
            return True
        _buf = _prod_new_buf(context)
        if _buf is None:
            await safe_edit(q, "⚠️ این مرحله منقضی شده است؛ ساخت محصول را از ابتدا شروع کنید.",
                            reply_markup=back_only("adm:products"))
            return True
        await _finish_product_new_callback(q, context, _buf, route.split(":", 1)[1])
    elif route == "prodnewprofauto":
        if await _deny(update, tg_id, "products"):
            return True
        _buf = _prod_new_buf(context)
        if _buf is None:
            await safe_edit(q, "⚠️ این مرحله منقضی شده است؛ ساخت محصول را از ابتدا شروع کنید.",
                            reply_markup=back_only("adm:products"))
            return True
        await _finish_product_new_callback(q, context, _buf, "-")
    elif route == "prodnewprofmanual":
        if await _deny(update, tg_id, "products"):
            return True
        _buf = _prod_new_buf(context)
        if _buf is None:
            await safe_edit(q, "⚠️ این مرحله منقضی شده است؛ ساخت محصول را از ابتدا شروع کنید.",
                            reply_markup=back_only("adm:products"))
            return True
        set_state(context, "adm_prod_new_profile", step=len(PROD_NEW_STEPS) - 1, buf=_buf)
        await safe_edit(q, "🔗 نام دقیق پروفایل User Manager روی MikroTik را ارسال کنید (مثلاً 30day-100GB):\n"
                        "حجم/مدت/محدودیت‌های همین پروفایل روی سرور اعمال می‌شود و یوزر/پسورد خودکار ساخته و تحویل کاربر داده می‌شود.\n"
                        "برای ساخت خودکار توسط ربات (بدون پروفایل اختصاصی) «-» بفرستید.",
                        reply_markup=back_only("adm:prodnewprofback"))
    elif route == "prodnewprofback":
        if await _deny(update, tg_id, "products"):
            return True
        _buf = _prod_new_buf(context)
        if _buf is None:
            await safe_edit(q, "⚠️ این مرحله منقضی شده است؛ ساخت محصول را از ابتدا شروع کنید.",
                            reply_markup=back_only("adm:products"))
            return True
        set_state(context, "adm_prod_new", step=len(PROD_NEW_STEPS) - 1, buf=_buf)
        await safe_edit(q, PROD_NEW_STEPS[-1][1] + "\n\n🖥 سرور را انتخاب کنید:",
                        reply_markup=_prod_new_profile_server_keyboard())
    elif route == "prodpricebulk":
        if await _deny(update, tg_id, "products"):
            return True
        _n_bulk = len(admin_service.list_products())
        set_state(context, "adm_prod_bulk_price")
        await safe_edit(q,
                        "💰 تغییر دسته‌جمعی قیمت همه محصولات\n\n"
                        f"همه {_n_bulk} محصول (فعال و غیرفعال) تغییر می‌کنند.\n"
                        "مبلغ را به تومان ارسال کنید:\n"
                        "• افزایش: عدد مثبت (مثلاً 10000 یا +10000)\n"
                        "• کاهش: عدد منفی (مثلاً -5000)\n"
                        "• بدون علامت، افزایش حساب می‌شود.\n\n"
                        "قیمت هیچ محصولی کمتر از صفر نمی‌شود.",
                        reply_markup=back_only("adm:products"))
    elif route.startswith("prodpricebulkdo:"):
        if await _deny(update, tg_id, "products"):
            return True
        try:
            _delta_bulk = int(route.split(":", 1)[1])
            _res_bulk = admin_service.bulk_adjust_product_prices(_delta_bulk)
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only("adm:products"))
            return True
        _amt_bulk = f"+{rial(_delta_bulk)}" if _delta_bulk > 0 else f"-{rial(-_delta_bulk)}"
        _txt_bulk = (f"✅ قیمت‌ها به‌روز شدند.\n"
                     f"مبلغ اعمال‌شده روی همه محصولات: {_amt_bulk}\n"
                     f"محصولات تغییرکرده: {_res_bulk['changed']} از {_res_bulk['total']}")
        if _res_bulk["clamped"]:
            _txt_bulk += (f"\n⚠️ {_res_bulk['clamped']} محصول به کف صفر رسیدند "
                          "(قیمت منفی نمی‌شود).")
        await safe_edit(q, _txt_bulk, reply_markup=back_only("adm:products"))
    elif route == "prodnew":
        if await _deny(update, tg_id, "products"):
            return True
        set_state(context, "adm_prod_new", step=0, buf={})
        await safe_edit(q, PROD_NEW_STEPS[0][1], reply_markup=back_only("adm:products"))
    elif route == "servers":
        await _show_servers_admin(update, tg_id)
    elif route.startswith("srv:"):
        await _show_server_detail(update, tg_id, int(route.split(":")[1]))
    elif route.startswith("srvedit:"):
        _, sid, field = route.split(":")
        if await _deny(update, tg_id, "servers"):
            return True
        if field == "use_ssl":
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ بله — اتصال امن (API-SSL)", callback_data=f"adm:srvsslset:{sid}:1"),
                InlineKeyboardButton("❌ خیر — API معمولی", callback_data=f"adm:srvsslset:{sid}:0"),
            ]])
            await safe_edit(q, "🛡 اتصال امن SSL فعال باشد؟ با دکمه انتخاب کنید:",
                            reply_markup=kb)
            return True
        set_state(context, "adm_srv_edit", sid=int(sid), field=field)
        _s_cur125 = admin_service.get_server(int(sid))
        _s_label125 = SRV_FIELD_FA.get(field, field)
        _s_line125 = ""
        if _s_cur125:
            if field == "password":
                _s_line125 = _cur_line(_s_label125, getattr(_s_cur125, "password_encrypted", None), mask=True)
            elif field == "use_ssl":
                _s_line125 = _cur_line(_s_label125, "روشن (API-SSL)" if _s_cur125.use_ssl else "خاموش (API معمولی)")
            else:
                _s_line125 = _cur_line(_s_label125, getattr(_s_cur125, field, None))
        await safe_edit(q, _s_line125 + f"✏️ مقدار جدید «{_s_label125}» را ارسال کنید:",
                        reply_markup=back_only(f"adm:srv:{sid}"))
    elif route.startswith("srvtoggle:"):
        sid = int(route.split(":")[1])
        if not await _deny(update, tg_id, "servers"):
            admin_service.toggle_server(sid)
            await _show_server_detail(update, tg_id, sid)
    elif route.startswith("srvtest:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        res = await asyncio.to_thread(mt_client.test_protocols, sid)
        s = admin_service.get_server(sid)

        def _proto_line(_label, _r):
            _r = _r or {}
            if _r.get("ok"):
                return f"{_label} (پورت {_r.get('port')}): ✅ وصل شد"
            return f"{_label} (پورت {_r.get('port')}): ❌ نشد — {str(_r.get('error') or 'ناموفق')[:160]}"

        _plain, _ssl = res.get("plain") or {}, res.get("ssl") or {}
        if _plain.get("ok") and _ssl.get("ok"):
            _summary = "✅ هر دو پروتکل کار می‌کنند."
        elif _plain.get("ok") or _ssl.get("ok"):
            _summary = "✅ دست‌کم یکی کار می‌کند؛ ربات از همان استفاده می‌کند."
        else:
            _summary = "❌ هیچ‌کدام کار نکرد؛ هاست/پورت/رمز و روشن‌بودن api و api-ssl روی MikroTik را بررسی کنید."
        msg = (f"🧪 نتیجه تست اتصال به {res.get('name') or (s.name if s else '')} ({res.get('host') or ''}):\n\n"
               f"🔓 {_proto_line('API معمولی', _plain)}\n"
               f"🔒 {_proto_line('API-SSL', _ssl)}\n\n{_summary}"
               + (f"\n\n{_srv_detail_text(s)}" if s else ""))
        await safe_edit(q, msg,
                        reply_markup=menu([[("🔐 ساخت خودکار گواهی SSL", f"adm:srvcert:{sid}")],
                                           [("🔓 بازکردن API معمولی", f"adm:srvopenplain:{sid}"),
                                            ("🔓 بازکردن API-SSL", f"adm:srvopenssl:{sid}")],
                                           [("🔒 بستن API معمولی", f"adm:srvcloseplain:{sid}"),
                                            ("🔒 بستن API-SSL", f"adm:srvclosessl:{sid}")]],
                                          f"adm:srv:{sid}"))
    elif route.startswith("srvcert:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        s = admin_service.get_server(sid)
        try:
            res = await asyncio.to_thread(mt_client.ensure_api_ssl_certificate, sid)
        except Exception as e:  # noqa: BLE001 — خطای MikroTik همان‌جا به مدیر نشان داده شود
            await safe_edit(q, f"⚠️ ساخت گواهی ناموفق بود:\n{str(e)[:300]}",
                            reply_markup=back_only(f"adm:srv:{sid}"))
            return True
        if res.get("created"):
            _head = "✅ گواهی SSL ساخته و به سرویس api-ssl اختصاص داده شد."
        elif res.get("assigned"):
            _head = "✅ گواهی موجود به سرویس api-ssl اختصاص داده شد."
        else:
            _head = "✅ گواهی SSL از قبل روی api-ssl تنظیم شده است."
        msg = (f"🔐 گواهی API-SSL سرور {s.name if s else ''}\n\n{_head}\n"
               f"نام گواهی: {res.get('cert_name')}\n"
               f"سرویس api-ssl (پورت {res.get('api_ssl_port')}): "
               f"{'فعال است' if res.get('enabled') else 'غیرفعال'}\n\n"
               "حالا «تست اتصال» را بزنید؛ هر دو پروتکل جدا تست می‌شوند.")
        await safe_edit(q, msg,
                        reply_markup=menu([[("🧪 تست هر دو پروتکل", f"adm:srvtest:{sid}")]],
                                          f"adm:srv:{sid}"))
    elif route.startswith(("srvopenplain:", "srvopenssl:")):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        s = admin_service.get_server(sid)
        _use_ssl = route.startswith("srvopenssl:")
        _label = "API-SSL" if _use_ssl else "API معمولی"
        try:
            res = await asyncio.to_thread(mt_client.enable_api_service, sid, _use_ssl)
        except Exception as e:  # noqa: BLE001 — خطای MikroTik همان‌جا به مدیر نشان داده شود
            await safe_edit(q, f"⚠️ بازکردن پورت {_label} ناموفق بود:\n{str(e)[:300]}",
                            reply_markup=back_only(f"adm:srv:{sid}"))
            return True
        if _use_ssl:
            _line = (f"🔒 API-SSL: فعال — پورت {res.get('api_ssl_port')} "
                     f"(گواهی: {res.get('cert_name')})")
        else:
            _line = f"🔓 API معمولی: فعال — پورت {res.get('api_port')}"
        msg = (f"🔓 پورت {_label} سرور {s.name if s else ''} روی MikroTik باز شد:\n\n"
               f"{_line}\n\n"
               "برای اطمینان «تست اتصال» را بزنید؛ هر دو پروتکل جدا تست می‌شوند.")
        await safe_edit(q, msg,
                        reply_markup=menu([[("🧪 تست هر دو پروتکل", f"adm:srvtest:{sid}")]],
                                          f"adm:srv:{sid}"))
    elif route.startswith(("srvcloseplain:", "srvclosessl:")):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        s = admin_service.get_server(sid)
        _use_ssl = route.startswith("srvclosessl:")
        _label = "API-SSL" if _use_ssl else "API معمولی"
        _other_label = "API معمولی" if _use_ssl else "API-SSL"
        try:
            res = await asyncio.to_thread(mt_client.disable_api_service, sid, _use_ssl)
        except Exception as e:  # noqa: BLE001 — دلیل رد (مثلاً بسته‌بودن پروتکل دیگر) همان‌جا نشان داده شود
            await safe_edit(q, f"⚠️ بستن پورت {_label} انجام نشد:\n{str(e)[:400]}",
                            reply_markup=back_only(f"adm:srv:{sid}"))
            return True
        if res.get("already_disabled"):
            _head = f"پورت {_label} از قبل روی MikroTik بسته بود."
        else:
            _head = f"پورت {_label} روی MikroTik بسته شد."
        msg = (f"🔒 بستن پورت سرور {s.name if s else ''}\n\n✅ {_head}\n"
               f"🔒 {_label}: بسته — پورت {res.get('port')}\n"
               f"🔓 {_other_label}: همچنان باز — پورت {res.get('other_port')}\n\n"
               "ربات از پروتکل دیگر به MikroTik وصل می‌شود. برای بازکردن دوباره "
               f"از دکمه «بازکردن {_label}» در صفحه سرور استفاده کنید.")
        await safe_edit(q, msg,
                        reply_markup=menu([[("🧪 تست هر دو پروتکل", f"adm:srvtest:{sid}")]],
                                          f"adm:srv:{sid}"))
    elif route.startswith("srvsslset:"):
        _, sid, val = route.split(":")
        if await _deny(update, tg_id, "servers"):
            return True
        ok, msg = admin_service.update_server_field(int(sid), "use_ssl", "true" if val == "1" else "false")
        s = admin_service.get_server(int(sid))
        txt = ("✅ " if ok else "⚠️ ") + msg + (f"\n\n{_srv_detail_text(s)}" if s else "")
        await safe_edit(q, txt, reply_markup=back_only(f"adm:srv:{sid}"))
    elif route.startswith("srvsslnew:"):
        val = route.split(":")[1]
        if await _deny(update, tg_id, "servers"):
            return True
        st = common.get_state(context)
        if not st or st.get("kind") != "adm_srv_new":
            await safe_edit(q, "⚠️ این مرحله منقضی شده است؛ ساخت سرور را از ابتدا شروع کنید.",
                            reply_markup=back_only("adm:servers"))
            return True
        buf = dict(st.get("buf") or {})
        buf["use_ssl"] = "true" if val == "1" else "false"
        set_state(context, "adm_srv_new", step=5, buf=buf)
        await safe_edit(q, SRV_NEW_STEPS[5][1], reply_markup=back_only("adm:servers"))
    elif route.startswith("srvdelok:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        try:
            admin_service.delete_server(sid)
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"adm:srv:{sid}"))
            return True
        await _show_servers_admin(update, tg_id)
    elif route.startswith("srvdel:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        s = admin_service.get_server(sid)
        if not s:
            await safe_edit(q, "⚠️ سرور یافت نشد.", reply_markup=back_only("adm:servers"))
            return True
        kb = menu([
            [("✅ بله، حذف کن", f"adm:srvdelok:{sid}"),
             ("❌ انصراف", f"adm:srv:{sid}")],
        ])
        await safe_edit(q, f"🗑 مطمئن هستید سرور «{s.name}» ({s.host}) حذف شود؟\n"
                        "اکانت‌های این سرور ابتدا باید منتقل/حذف شوند.",
                        reply_markup=kb)
    elif route.startswith("srvovpndelyes:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        try:
            admin_service.clear_server_ovpn_file(sid)
            txt = "✅ فایل .ovpn سرور حذف شد؛ از این پس کانفیگ خودکار ساخته می‌شود."
        except ValueError as e:
            txt = f"⚠️ {e}"
        await safe_edit(q, txt, reply_markup=back_only(f"adm:srv:{sid}"))
    elif route.startswith("srvovpndel:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        kb = menu([
            [("✅ بله، حذف کن", f"adm:srvovpndelyes:{sid}"),
             ("❌ انصراف", f"adm:srv:{sid}")],
        ])
        await safe_edit(q, "🗑 فایل .ovpn این سرور حذف شود؟", reply_markup=kb)
    elif route.startswith("srvovpn:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        set_state(context, "adm_srv_ovpn", sid=sid)
        await safe_edit(q, "📎 فایل .ovpn این سرور را همینجا ارسال کنید (به‌صورت فایل/Document).\n"
                        "در صورت وجود جای خالی‌های {{USERNAME}} و {{PASSWORD}} یا بلوک "
                        "<auth-user-pass>، اعتبار هر کاربر هنگام ارسال کانفیگ تزریق می‌شود.",
                        reply_markup=back_only(f"adm:srv:{sid}"))
    elif route.startswith("srvimport:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "servers"):
            return True
        await safe_edit(q, "📥 در حال خواندن کاربران از MikroTik… لطفاً صبر کنید.",
                        reply_markup=back_only(f"adm:srv:{sid}"))
        try:
            r = await asyncio.to_thread(import_server_users, sid, tg_id)
            txt = (f"📥 Import کاربران سرور انجام شد.\nواردشده: {r['imported']} | "
                   f"تکراری/ردشده: {r['skipped']} | مجموع روی سرور: {r['total']}\n"
                   "کاربران واردشده بدون مالک هستند و با کد Claim ثبت می‌شوند.")
            if r.get("errors"):
                txt += "\n\n⚠️ خطای منبع:\n" + "\n".join(f"• {e}" for e in r["errors"])
        except MikroTikClientError as e:
            txt = f"⚠️ خطا در خواندن کاربران سرور: {e}"
        except Exception as e:  # noqa: BLE001 — هیچ خطایی نباید بی‌صدا گم شود
            txt = f"⚠️ خطای غیرمنتظره در Import: {e}"
        await safe_edit(q, txt, reply_markup=back_only(f"adm:srv:{sid}"))
    elif route == "srvnew":
        if await _deny(update, tg_id, "servers"):
            return True
        set_state(context, "adm_srv_new", step=0, buf={})
        await safe_edit(q, SRV_NEW_STEPS[0][1], reply_markup=back_only("adm:servers"))
    elif route == "users":
        await _show_users_admin(update, tg_id, 1)
    elif route.startswith("userspage:"):
        await _show_users_admin(update, tg_id, int(route.split(":")[1]))
    elif route == "allusers":
        await _show_all_users_admin(update, tg_id, 1, "all")
    elif route.startswith("allusersflt:"):
        await _show_all_users_admin(update, tg_id, 1, route.split(":", 1)[1])
    elif route.startswith("alluserspage:"):
        _au = route.split(":")
        await _show_all_users_admin(update, tg_id, int(_au[1]),
                                    _au[2] if len(_au) > 2 else "all")
    elif route == "allusersmkt":
        await _show_all_mikrotik_users_admin(update, tg_id, "all", 1)
    elif route.startswith("allmktflt:"):
        await _show_all_mikrotik_users_admin(update, tg_id, route.split(":", 1)[1], 1)
    elif route.startswith("allmktpage:"):
        _am = route.split(":")
        await _show_all_mikrotik_users_admin(
            update, tg_id, _am[2] if len(_am) > 2 else "all", int(_am[1]))
    elif route == "userssplit":
        await _show_users_split_admin(update, tg_id)
    elif route == "mktusers":
        await _show_mikrotik_servers_admin(update, tg_id)
    elif route.startswith("mktsearch:"):
        _sid_search = int(route.split(":")[1])
        if await _deny(update, tg_id, "users"):
            return True
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ لیست کاربران میکروتیک فقط برای مدیر اصلی است.",
                            reply_markup=back_only("adm:mktusers"))
            return True
        set_state(context, "adm_mkt_search", sid=_sid_search)
        await safe_edit(q, "🔍 جستجو در کاربران این سرور\n\n"
                        "بخشی از نام کاربری را ارسال کنید (مثلاً چند حرف از اول یا وسط یوزر)؛ "
                        "کاربران منطبق نشان داده می‌شوند:",
                        reply_markup=back_only(f"adm:mktlist:{_sid_search}:1:all"))
    elif route == "allmktsearch":
        if await _deny(update, tg_id, "users"):
            return True
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ لیست کاربران میکروتیک فقط برای مدیر اصلی است.",
                            reply_markup=back_only("adm:allusers"))
            return True
        set_state(context, "adm_allmkt_search")
        await safe_edit(q, "🔍 جستجو در کاربران همه سرورها\n\n"
                        "بخشی از نام کاربری را ارسال کنید (مثلاً چند حرف از اول یا وسط یوزر)؛ "
                        "کاربران منطبق از همه سرورها نشان داده می‌شوند:",
                        reply_markup=back_only("adm:allusersmkt"))
    elif route.startswith("mktlist:"):
        _mp = route.split(":")
        await _show_mikrotik_users_admin(
            update, tg_id, int(_mp[1]), int(_mp[2]) if len(_mp) > 2 else 1,
            _mp[3] if len(_mp) > 3 else "all")
    elif route.startswith("mktact:"):
        _mp = route.split(":")
        await _mkt_activate_picker_admin(
            update, tg_id, int(_mp[1]), int(_mp[2]), _mp[3], int(_mp[4]))
        return True
    elif route.startswith("mktprofok:"):
        _mp = route.split(":")
        await _mkt_profile_ok_admin(
            update, tg_id, int(_mp[1]), int(_mp[2]), _mp[3], int(_mp[4]), int(_mp[5]))
        return True
    elif route.startswith("mktprof:"):
        _mp = route.split(":")
        await _mkt_profile_confirm_admin(
            update, tg_id, int(_mp[1]), int(_mp[2]), _mp[3], int(_mp[4]), int(_mp[5]))
        return True
    elif route.startswith("allmktact:"):
        _mp = route.split(":")
        await _allmkt_activate_picker_admin(
            update, tg_id, _mp[1], int(_mp[2]), int(_mp[3]))
        return True
    elif route.startswith("mktcmt:"):
        _mp = route.split(":")
        await _mkt_comment_prompt_admin(
            update, context, tg_id, int(_mp[1]), int(_mp[2]), _mp[3], int(_mp[4]))
        return True
    elif route.startswith("allmktcmt:"):
        _mp = route.split(":")
        await _allmkt_comment_prompt_admin(
            update, context, tg_id, _mp[1], int(_mp[2]), int(_mp[3]))
        return True
    elif route.startswith("allmktprofok:"):
        _mp = route.split(":")
        await _allmkt_profile_ok_admin(
            update, tg_id, _mp[1], int(_mp[2]), int(_mp[3]), int(_mp[4]))
        return True
    elif route.startswith("allmktprof:"):
        _mp = route.split(":")
        await _allmkt_profile_confirm_admin(
            update, tg_id, _mp[1], int(_mp[2]), int(_mp[3]), int(_mp[4]))
        return True
    elif route.startswith("mktset:"):
        _mp = route.split(":")
        await _toggle_mikrotik_user_admin(
            update, tg_id, int(_mp[1]), int(_mp[2]), _mp[3], int(_mp[4]), int(_mp[5]))
        return True
    elif route.startswith("allmktset:"):
        _mp = route.split(":")
        await _toggle_all_mikrotik_user_admin(
            update, tg_id, _mp[1], int(_mp[2]), int(_mp[3]), int(_mp[4]))
        return True
    elif route.startswith("mktdelok:"):
        _mp = route.split(":")
        _sid, _mpage, _mflt, _mfidx = int(_mp[1]), int(_mp[2]), _mp[3], int(_mp[4])
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ حذف کاربر میکروتیک فقط برای مدیر اصلی است.",
                            reply_markup=back_only(f"adm:mktlist:{_sid}:{_mpage}:{_mflt}"))
            return True
        if await _deny(update, tg_id, "users"):
            return True
        try:
            _mdata, _mitem = await asyncio.to_thread(_mkt_pick_item, _sid, _mflt, _mfidx)
        except MikroTikClientError as e:
            await safe_edit(q, f"⚠️ خطا در خواندن کاربران از MikroTik:\n{e}",
                            reply_markup=back_only(f"adm:mktlist:{_sid}:{_mpage}:{_mflt}"))
            return True
        if not _mitem:
            # فهرست عوض شده؛ همان فهرست تازه نشان داده می‌شود تا چیزی اشتباه حذف نشود
            await _show_mikrotik_users_admin(update, tg_id, _sid, _mpage, _mflt)
            return True
        try:
            await asyncio.to_thread(delete_mikrotik_user_for_admin,
                                    _sid, _mitem["username"], tg_id)
        except (ValueError, MikroTikClientError) as e:
            await safe_edit(q, f"⚠️ حذف انجام نشد: {e}",
                            reply_markup=back_only(f"adm:mktlist:{_sid}:{_mpage}:{_mflt}"))
            return True
        # مستقیم به همان فهرست برمی‌گردد تا حذف بعدی همان‌جا انجام شود
        await _show_mikrotik_users_admin(update, tg_id, _sid, _mpage, _mflt)
    elif route.startswith("mktdel:"):
        _mp = route.split(":")
        _sid, _mpage, _mflt, _mfidx = int(_mp[1]), int(_mp[2]), _mp[3], int(_mp[4])
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ حذف کاربر میکروتیک فقط برای مدیر اصلی است.",
                            reply_markup=back_only(f"adm:mktlist:{_sid}:{_mpage}:{_mflt}"))
            return True
        if await _deny(update, tg_id, "users"):
            return True
        try:
            _mdata, _mitem = await asyncio.to_thread(_mkt_pick_item, _sid, _mflt, _mfidx)
        except MikroTikClientError as e:
            await safe_edit(q, f"⚠️ خطا در خواندن کاربران از MikroTik:\n{e}",
                            reply_markup=back_only(f"adm:mktlist:{_sid}:{_mpage}:{_mflt}"))
            return True
        if not _mitem:
            await _show_mikrotik_users_admin(update, tg_id, _sid, _mpage, _mflt)
            return True
        if _mitem.get("in_bot"):
            _own66 = (f"مالک تلگرام: {_mitem['owner_telegram_id']}"
                      if _mitem.get("owner_telegram_id")
                      else "بدون مالک (ایمپورت‌شده)")
            _bot_line = (f"🤖 این کاربر در ربات هم هست ({_own66})؛ "
                         "سطر اکانتش از دیتابیس ربات هم پاک می‌شود.")
        else:
            _bot_line = "⚠️ این کاربر فقط روی میکروتیک است و در ربات نیست."
        await safe_edit(q,
                        f"👤 کاربر MikroTik:\n"
                        f"<code>{_html.escape(str(_mitem['username']))}</code>\n\n"
                        f"{_bot_line}\n\n"
                        "⚠️ <b>حذف کامل</b>: این کاربر از روی MikroTik (User Manager و "
                        "PPP Secret) حذف می‌شود و قابل برگشت نیست. مطمئن هستید؟",
                        reply_markup=menu(
                            [[("✅ بله، حذف شود",
                               f"adm:mktdelok:{_sid}:{_mpage}:{_mflt}:{_mfidx}")]],
                            f"adm:mktlist:{_sid}:{_mpage}:{_mflt}"),
                        parse_mode="HTML")
    elif route == "newuser":
        await _newuser_product_picker_admin(update, tg_id)
        return True
    elif route.startswith("newuserprod:"):
        await _newuser_server_picker_admin(
            update, context, tg_id, int(route.split(":")[1]))
        return True
    elif route.startswith("newusersrv:"):
        await _newuser_owner_prompt_admin(
            update, context, tg_id, int(route.split(":")[1]))
        return True
    elif route == "pppsecret":
        await _pppsecret_start_admin(update, tg_id)
        return True
    elif route.startswith("pppsecsrv:"):
        await _pppsecret_server_admin(
            update, context, tg_id, int(route.split(":")[1]))
        return True
    elif route.startswith("pppstpl:"):
        await _pppsecret_template_admin(
            update, context, tg_id, int(route.split(":")[1]))
        return True
    elif route.startswith("pppmanual:"):
        await _pppsecret_manual_admin(
            update, context, tg_id, int(route.split(":")[1]))
        return True
    elif route.startswith("pppsvc:"):
        await _pppsecret_service_admin(
            update, context, tg_id, route.split(":", 1)[1])
        return True
    elif route.startswith("pppprof:"):
        await _pppsecret_profile_admin(
            update, context, tg_id, int(route.split(":")[1]))
        return True
    elif route == "usersearch":
        if await _deny(update, tg_id, "users"):
            return True
        set_state(context, "adm_search_user")
        await safe_edit(q, "🔍 جستجوی کاربر\n\nشناسه تلگرام، @username، نام یا نام OpenVPN را ارسال کنید:",
                        reply_markup=back_only("adm:users"))
    elif route.startswith("userblock:"):
        uid = int(route.split(":")[1])
        if await _deny(update, tg_id, "users"):
            return True
        card = admin_service.get_user_card(uid, _support_scope_id(tg_id))
        if not card:
            await safe_edit(q, "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        new_status = "active" if card["status"] == "blocked" else "blocked"
        admin_service.set_user_status(uid, new_status, tg_id)
        await _show_user_card(update, tg_id, uid)
    elif route.startswith("userwallet:"):
        if await _deny(update, tg_id, "users"):
            return True
        _uid = int(route.split(":")[1])
        if not _can_manage_user(tg_id, _uid):
            await safe_edit(q, "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        set_state(context, "adm_user_wallet1", user_id=_uid)
        await safe_edit(q, _cur_line("موجودی کیف پول", rial(wallet_svc.get_balance(_uid)))
                        + "💰 موجودی جدید کیف پول (تومان) را ارسال کنید:",
                        reply_markup=back_only("admin"))
    elif route.startswith("usersend:"):
        if await _deny(update, tg_id, "users"):
            return True
        _uid = int(route.split(":")[1])
        if not _can_manage_user(tg_id, _uid):
            await safe_edit(q, "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        set_state(context, "adm_send_user", user_id=_uid)
        await safe_edit(q, "✉️ پیام اختصاصی برای کاربر را ارسال کنید:",
                        reply_markup=back_only("admin"))
    elif route.startswith("refsearch:"):
        # دکمه جستجوی کاربر در صفحه تعیین معرف پنل مدیریت (نسخه 1.3.161)
        if await _deny(update, tg_id, "users"):
            return True
        _uid161 = int(route.split(":")[1])
        if not _can_manage_user(tg_id, _uid161):
            await safe_edit(q, "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        set_state(context, "adm_user_ref_search", user_id=_uid161)
        await safe_edit(q, "🔍 بخشی از نام، نام‌کاربری، آیدی تلگرام یا شماره موبایل کاربر را ارسال کنید:",
                        reply_markup=back_only(f"adm:user:{_uid161}"))
    elif route.startswith("refpickmt:"):
        # انتخاب معرف از کاربران زنده میکروتیک؛ کاربر میکروتیک جزو کاربران ربات می‌شود (نسخه 1.3.164)
        if await _deny(update, tg_id, "users"):
            return True
        _pp164 = route.split(":", 3)
        _tuid164, _sid164 = int(_pp164[1]), int(_pp164[2])
        _uname164 = _pp164[3] if len(_pp164) > 3 else ""
        if not _can_manage_user(tg_id, _tuid164):
            await safe_edit(q, "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        from app.services import referral as _refsvc164
        _ok164, _msg164 = _refsvc164.admin_set_referrer_to_mikrotik_user(
            _tuid164, _sid164, _uname164, tg_id)
        await safe_edit(q, ("✅ " if _ok164 else "⚠️ ") + _msg164,
                        reply_markup=back_only(f"adm:user:{_tuid164}"))
    elif route.startswith("refpick:"):
        # انتخاب معرف از نتایج جستجوی کاربران (نسخه 1.3.160)
        if await _deny(update, tg_id, "users"):
            return True
        _pp160 = route.split(":")
        _tuid160, _cuid160 = int(_pp160[1]), int(_pp160[2])
        if not _can_manage_user(tg_id, _tuid160):
            await safe_edit(q, "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        from app.services import referral as _refsvc160
        _ok160, _msg160 = _refsvc160.admin_set_referrer(_tuid160, _cuid160, tg_id)
        await safe_edit(q, ("✅ " if _ok160 else "⚠️ ") + _msg160,
                        reply_markup=back_only(f"adm:user:{_tuid160}"))
    elif route.startswith("userref:"):
        # تعیین/تغییر/پاک‌کردن معرف کاربر از پنل مدیریت (نسخه 1.3.159)
        if await _deny(update, tg_id, "users"):
            return True
        _uid = int(route.split(":")[1])
        if not _can_manage_user(tg_id, _uid):
            await safe_edit(q, "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        set_state(context, "adm_user_referrer", user_id=_uid)
        _card159 = admin_service.get_user_card(_uid, _support_scope_id(tg_id))
        _ref159 = (_card159 or {}).get("referrer") or {}
        _cur159 = (f"{_ref159.get('first_name') or ''} (@{_ref159.get('username') or '—'})"
                   if _ref159 else "ثبت نشده")
        _nm159 = ((_card159 or {}).get("first_name") or "")
        await safe_edit(q, f"🎁 معرف فعلی {_nm159}: {_cur159}\n\n"
                        "معرف جدید را ارسال کنید: آیدی عددی تلگرام، @نام‌کاربری یا شماره موبایل.\n"
                        "با دکمه زیر هم می‌توانید کاربر را جستجو و از لیست انتخاب کنید.\n"
                        "برای پاک‌کردن معرف کاربر: -",
                        reply_markup=menu(
                            [[("🔍 جستجوی کاربر", f"adm:refsearch:{_uid}")]],
                            f"adm:user:{_uid}"))
    elif route.startswith("user:"):
        await _show_user_card(update, tg_id, int(route.split(":")[1]))
    elif route.startswith("accconc:"):
        acc_id = int(route.split(":")[1])
        if await _deny(update, tg_id, "users"):
            return True
        if not _can_manage_account(tg_id, acc_id):
            await safe_edit(q, "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        set_state(context, "adm_acc_concurrent", acc_id=acc_id)
        _c_cur125 = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
        _c_line125 = (_cur_line("تعداد اتصال همزمان", _c_cur125.get("concurrent_limit"))
                      if _c_cur125 else "")
        await safe_edit(q, _c_line125 + "🔗 تعداد اتصال همزمان مجاز این اکانت را ارسال کنید (۱ تا ۲۰):",
                        reply_markup=back_only(f"adm:acc:{acc_id}"))
    elif route.startswith("acccomment:"):
        acc_id = int(route.split(":")[1])
        if await _deny(update, tg_id, "users"):
            return True
        if not _can_manage_account(tg_id, acc_id):
            await safe_edit(q, "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        set_state(context, "adm_acc_comment", acc_id=acc_id)
        # اول کامنت فعلی از MikroTik خوانده می‌شود تا مقدار درست نمایش داده شود (نسخه 1.3.151)
        try:
            await asyncio.to_thread(refresh_account_comment, acc_id)
        except Exception:  # noqa: BLE001 — نشد؛ مقدار ذخیره‌شده ربات نشان داده می‌شود
            pass
        _c_cur151 = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
        _c_line151 = (_cur_line("کامنت", _c_cur151.get("comment"))
                      if _c_cur151 else "")
        await safe_edit(q, _c_line151 + "💬 کامنت اکانت را ارسال کنید (برای پاک‌کردن: -):\n"
                        "اگر روی MikroTik کامنت باشد، همان خوانده می‌شود و در ربات ذخیره می‌گردد؛ "
                        "اگر نباشد، این متن روی MikroTik هم اضافه می‌شود.",
                        reply_markup=back_only(f"adm:acc:{acc_id}"))
    elif route.startswith("accsusp:"):
        acc_id = int(route.split(":")[1])
        if not await _deny(update, tg_id, "users"):
            if not _can_manage_account(tg_id, acc_id):
                await safe_edit(q, "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                                reply_markup=back_only("adm:users"))
                return True
            try:
                await asyncio.to_thread(suspend_account, acc_id, None, tg_id)
            except MikroTikClientError as e:
                await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"adm:acc:{acc_id}"))
                return True
            await _show_account_admin(update, tg_id, acc_id)
    elif route.startswith("accres:"):
        acc_id = int(route.split(":")[1])
        if not await _deny(update, tg_id, "users"):
            if not _can_manage_account(tg_id, acc_id):
                await safe_edit(q, "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                                reply_markup=back_only("adm:users"))
                return True
            try:
                await asyncio.to_thread(resume_account, acc_id, None, tg_id)
            except (ValueError, MikroTikClientError) as e:
                await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"adm:acc:{acc_id}"))
                return True
            await _show_account_admin(update, tg_id, acc_id)
    elif route.startswith("accdelok:"):
        acc_id = int(route.split(":")[1])
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ حذف اکانت فقط برای مدیر اصلی است.",
                            reply_markup=back_only("admin"))
            return True
        if await _deny(update, tg_id, "users"):
            return True
        try:
            _res_del = await asyncio.to_thread(delete_account_for_admin, acc_id, tg_id)
        except (ValueError, MikroTikClientError) as e:
            await safe_edit(q, f"⚠️ حذف اکانت انجام نشد: {e}",
                            reply_markup=back_only(f"adm:acc:{acc_id}"))
            return True
        if _res_del.get("user_id"):
            # مستقیم فهرست اکانت‌های همان کاربر نمایش داده می‌شود (بدون هیچ پیام
            # «حذف شد») تا پشت سر هم هرچند اکانت خواستید از همان فهرست حذف کنید.
            await _show_user_card(update, tg_id, _res_del["user_id"])
        else:
            await safe_edit(q, f"✅ اکانت «{_html.escape(str(_res_del['username']))}» حذف شد.",
                            reply_markup=back_only("adm:users"))
    elif route.startswith("accdel:"):
        acc_id = int(route.split(":")[1])
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ حذف اکانت فقط برای مدیر اصلی است.",
                            reply_markup=back_only("admin"))
            return True
        if await _deny(update, tg_id, "users"):
            return True
        c = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
        if not c:
            await safe_edit(q, "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        await safe_edit(q, _acc_admin_text(c) +
                        "\n\n⚠️ <b>حذف اکانت</b>: این اکانت از روی MikroTik و دیتابیس حذف می‌شود "
                        "و قابل برگشت نیست. مطمئن هستید؟",
                        reply_markup=menu([[("✅ بله، حذف شود", f"adm:accdelok:{acc_id}")]],
                                          f"adm:acc:{acc_id}"),
                        parse_mode="HTML")
    elif route.startswith("accclaim:"):
        acc_id = int(route.split(":")[1])
        if await _deny(update, tg_id, "users"):
            return True
        c = admin_service.get_account_card(acc_id, _support_scope_id(tg_id))
        if not c:
            await safe_edit(q, "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:users"))
            return True
        code = generate_claim_code(acc_id, tg_id)
        await safe_edit(q, _acc_admin_text(c) +
                        f"\n\n🔑 کد ثبت مالکیت:\n<code>{_html.escape(str(code))}</code>\n"
                        "این کد را به صاحب اکانت بدهید تا در ربات بخش «ثبت اکانت قبلی» وارد کند.",
                        reply_markup=back_only(f"adm:acc:{acc_id}"), parse_mode="HTML")
    elif route.startswith("accpwset:"):
        await _fetch_account_password_admin(update, context, tg_id, int(route.split(":")[1]))
    elif route.startswith("accfg:"):
        await _send_account_config_to_admin(update, context, int(route.split(":")[1]), tg_id)
    elif route.startswith("accdis:"):
        _ap = route.split(":")
        await _acc_disable_admin(update, tg_id, int(_ap[1]),
                                 ":".join(_ap[2:]) or "d")
        return True
    elif route.startswith("accen:"):
        _ap = route.split(":")
        await _acc_activate_picker_admin(update, tg_id, int(_ap[1]),
                                         ":".join(_ap[2:]) or "d")
        return True
    elif route.startswith("accplain:"):
        _ap = route.split(":")
        await _acc_plain_enable_admin(update, tg_id, int(_ap[1]),
                                      ":".join(_ap[2:]) or "d")
        return True
    elif route.startswith("accprofok:"):
        _ap = route.split(":")
        await _acc_profile_execute_admin(update, tg_id, int(_ap[1]),
                                         ":".join(_ap[3:]) or "d", int(_ap[2]))
        return True
    elif route.startswith("accprof:"):
        _ap = route.split(":")
        await _acc_profile_confirm_admin(update, tg_id, int(_ap[1]),
                                         ":".join(_ap[2:-1]) or "d", int(_ap[-1]))
        return True
    elif route.startswith("accnewreserveprod:"):
        _ap = route.split(":")
        await _acc_reserve_confirm_admin(update, tg_id, int(_ap[1]), int(_ap[2]))
        return True
    elif route.startswith("accnewreserveadd:"):
        _ap = route.split(":")
        await _acc_reserve_add_admin(update, tg_id, int(_ap[1]), int(_ap[2]))
        return True
    elif route.startswith("accnewreserve:"):
        await _acc_reserve_picker_admin(update, tg_id, int(route.split(":")[1]))
        return True
    elif route.startswith("acc:"):
        await _show_account_admin(update, tg_id, int(route.split(":")[1]))
    elif route == "orders":
        await _show_orders_admin(update, tg_id)
    elif route.startswith("ord:"):
        flt = route.split(":", 1)[1]
        if flt == "archive":
            if await _deny(update, tg_id, "orders"):
                return True
            n = await asyncio.to_thread(archive_old_orders, 90)
            await safe_edit(q, f"🗄 تعداد {n} سفارش قدیمی آرشیو شد (سوابق مالی حفظ شده است).",
                            reply_markup=back_only("adm:orders"))
        else:
            await _show_orders_admin(update, tg_id, flt)
    elif route.startswith("prodords:"):
        _pp = route.split(":")
        await _show_product_orders_admin(update, tg_id, int(_pp[1]),
                                         int(_pp[2]) if len(_pp) > 2 else 1)
    elif route.startswith("prodorddelok:"):
        _, _oid, _pid, _page = route.split(":")
        _oid, _pid, _page = int(_oid), int(_pid), int(_page)
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ حذف سفارش فقط برای مدیر اصلی است.",
                            reply_markup=back_only(f"adm:prodords:{_pid}:{_page}"))
            return True
        if await _deny(update, tg_id, "products"):
            return True
        try:
            await asyncio.to_thread(admin_service.delete_order_for_admin, _oid, tg_id)
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}",
                            reply_markup=back_only(f"adm:prodords:{_pid}:{_page}"))
            return True
        await _show_product_orders_admin(update, tg_id, _pid, _page)
    elif route.startswith("prodorddel:"):
        _, _oid, _pid, _page = route.split(":")
        await _confirm_delete_order(
            update, tg_id, int(_oid),
            f"adm:prodorddelok:{_oid}:{_pid}:{_page}", f"adm:prodords:{_pid}:{_page}")
    elif route.startswith("orddelok:"):
        _oid = int(route.split(":")[1])
        _flt = route.split(":")[2] if len(route.split(":")) > 2 else "all"
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ حذف سفارش فقط برای مدیر اصلی است.",
                            reply_markup=back_only(f"adm:ord:{_flt}"))
            return True
        if await _deny(update, tg_id, "orders"):
            return True
        try:
            await asyncio.to_thread(admin_service.delete_order_for_admin, _oid, tg_id)
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}",
                            reply_markup=back_only(f"adm:ord:{_flt}"))
            return True
        await _show_orders_admin(update, tg_id, _flt)
    elif route.startswith("orddel:"):
        _oid = int(route.split(":")[1])
        _flt = route.split(":")[2] if len(route.split(":")) > 2 else "all"
        await _confirm_delete_order(
            update, tg_id, _oid,
            f"adm:orddelok:{_oid}:{_flt}", f"adm:ord:{_flt}")
    elif route == "sellers":
        await _show_sellers_admin(update, tg_id)
    elif route.startswith("seller:"):
        await _show_seller_detail(update, tg_id, int(route.split(":")[1]))
    elif route.startswith("selleredit:"):
        if await _deny(update, tg_id, "sellers"):
            return True
        _sid_rate125 = int(route.split(":")[1])
        set_state(context, "adm_seller_rate", sid=_sid_rate125)
        _seller_cur125 = admin_service.get_seller(_sid_rate125)
        _rate_line125 = (_cur_line("نرخ پورسانت (٪)", _seller_cur125.commission_rate)
                         if _seller_cur125 else "")
        await safe_edit(q, _rate_line125 + "📊 نرخ پورسانت جدید (درصد) را ارسال کنید:",
                        reply_markup=back_only("admin"))
    elif route.startswith("sellerpay:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "sellers"):
            return True
        amount = admin_service.seller_payout(sid, tg_id)
        s = admin_service.get_seller(sid)
        if s:
            try:
                await context.bot.send_message(
                    chat_id=s.telegram_id,
                    text=f"💸 پورسانت شما به مبلغ {rial(amount)} تسویه شد.",
                    reply_markup=common.result_keyboard(s.telegram_id, "main"))
            except Exception:  # noqa: BLE001
                pass
        await _show_seller_detail(update, tg_id, sid)
    elif route.startswith("sellertoggle:"):
        sid = int(route.split(":")[1])
        if not await _deny(update, tg_id, "sellers"):
            admin_service.toggle_seller(sid)
            await _show_seller_detail(update, tg_id, sid)
    elif route.startswith("sellerdelok:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "sellers"):
            return True
        _ok, _msg = admin_service.delete_seller(sid)
        await safe_edit(q, ("✅ " if _ok else "⚠️ ") + _msg,
                        reply_markup=back_only("adm:sellers"))
    elif route.startswith("sellerdel:"):
        sid = int(route.split(":")[1])
        if await _deny(update, tg_id, "sellers"):
            return True
        s = admin_service.get_seller(sid)
        if not s:
            await safe_edit(q, "⚠️ نماینده یافت نشد.",
                            reply_markup=back_only("adm:sellers"))
            return True
        kb = menu([
            [("✅ بله، حذف کن", f"adm:sellerdelok:{sid}"),
             ("❌ انصراف", f"adm:seller:{sid}")],
        ])
        await safe_edit(q, f"🗑 مطمئن هستید نماینده «{s.full_name or s.telegram_id}» حذف شود؟\n"
                        "اگر سابقه فروش داشته باشد فقط مسدود می‌شود تا گزارش‌ها حفظ شود.",
                        reply_markup=kb)
    elif route == "sellernew":
        if await _deny(update, tg_id, "sellers"):
            return True
        set_state(context, "adm_seller_new", step=0, buf={})
        await safe_edit(q, "🏪 شناسه عددی تلگرام نماینده را ارسال کنید:",
                        reply_markup=back_only("adm:sellers"))
    elif route == "coupons":
        await _show_coupons_admin(update, tg_id)
    elif route.startswith("coupontoggle:"):
        cid = int(route.split(":")[1])
        if not await _deny(update, tg_id, "coupons"):
            admin_service.toggle_coupon(cid)
            await _show_coupons_admin(update, tg_id)
    elif route.startswith("coupondelok:"):
        cid = int(route.split(":")[1])
        if await _deny(update, tg_id, "coupons"):
            return True
        _ok, _msg = admin_service.delete_coupon(cid)
        if _ok:
            await _show_coupons_admin(update, tg_id)
        else:
            await safe_edit(q, "⚠️ " + _msg, reply_markup=back_only("adm:coupons"))
    elif route.startswith("coupondel:"):
        cid = int(route.split(":")[1])
        if await _deny(update, tg_id, "coupons"):
            return True
        _c = admin_service.get_coupon(cid)
        if not _c:
            await safe_edit(q, "⚠️ کوپن یافت نشد.", reply_markup=back_only("adm:coupons"))
            return True
        kb = menu([
            [("✅ بله، حذف کن", f"adm:coupondelok:{cid}"),
             ("❌ انصراف", "adm:coupons")],
        ])
        await safe_edit(q, f"🗑 مطمئن هستید کد تخفیف «{_c.code}» حذف شود؟\n"
                        "کوپنی که مصرف شده حذف نخواهد شد و باید غیرفعال شود.",
                        reply_markup=kb)
    elif route == "couponnew":
        if await _deny(update, tg_id, "coupons"):
            return True
        set_state(context, "adm_coupon_new", step=0, buf={})
        await safe_edit(q, "🎟 کد تخفیف را ارسال کنید:", reply_markup=back_only("adm:coupons"))
    elif route == "tickets":
        await _show_tickets_admin(update, tg_id)
    elif route.startswith("ticketreply:"):
        if await _deny(update, tg_id, "tickets"):
            return True
        _tid = int(route.split(":")[1])
        if not admin_service.get_ticket(_tid, _support_scope_id(tg_id)):
            await safe_edit(q, "⛔ تیکت یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:tickets"))
            return True
        set_state(context, "adm_ticket_reply", ticket_id=_tid)
        await safe_edit(q, "✉️ پاسخ مدیر را ارسال کنید:",
                        reply_markup=back_only("adm:tickets"))
    elif route.startswith("ticketclose:"):
        tid = int(route.split(":")[1])
        if await _deny(update, tg_id, "tickets"):
            return True
        t = admin_service.get_ticket(tid, _support_scope_id(tg_id))
        if not t:
            await safe_edit(q, "⛔ تیکت یافت نشد یا متعلق به شما نیست.",
                            reply_markup=back_only("adm:tickets"))
            return True
        admin_service.set_ticket_status(tid, "closed")
        if t and t.get("user_tg"):
            try:
                await context.bot.send_message(
                    chat_id=t["user_tg"], text=f"🎫 تیکت {t['tracking_no']} بسته شد.",
                    reply_markup=common.result_keyboard(t["user_tg"], f"myticket:{tid}"))
            except Exception:  # noqa: BLE001
                pass
        await _show_ticket_admin(update, tg_id, tid)
    elif route.startswith("ticket:"):
        await _show_ticket_admin(update, tg_id, int(route.split(":")[1]))
    elif route == "tutorials":
        await _show_tutorials_admin(update, tg_id)
    elif route.startswith("tutnew:"):
        os_type = route.split(":", 1)[1]
        if await _deny(update, tg_id, "tutorials"):
            return True
        set_state(context, "adm_tut_new", os=os_type, step=0, buf={})
        await safe_edit(q, "📘 متن/توضیح آموزش را ارسال کنید:",
                        reply_markup=back_only(f"adm:tut:{os_type}"))
    elif route.startswith("tutdel:"):
        tid = int(route.split(":")[1])
        if await _deny(update, tg_id, "tutorials"):
            return True
        admin_service.delete_tutorial(tid)
        await safe_edit(q, "✅ آموزش حذف شد.", reply_markup=back_only("adm:tutorials"))
    elif route.startswith("tutshow:"):
        tid = int(route.split(":")[1])
        tut = next((t for t in admin_service.list_tutorials() if t["id"] == tid), None)
        if not tut:
            await safe_edit(q, "⚠️ آموزش یافت نشد.", reply_markup=back_only("adm:tutorials"))
            return True
        kb = menu([[("🗑 حذف آموزش", f"adm:tutdel:{tid}")]], f"adm:tut:{tut['os_type']}")
        if tut.get("file_id") and tut.get("media_type") in ("video", "animation"):
            await safe_edit(q, "🎬 پیش‌نمایش ویدئو در پیام بعدی ارسال می‌شود…",
                            reply_markup=kb)
            caption = (tut["text"] or "")[:1024]
            try:
                if tut["media_type"] == "animation":
                    await context.bot.send_animation(
                        chat_id=update.effective_chat.id, animation=tut["file_id"],
                        caption=caption, reply_markup=kb)
                else:
                    await context.bot.send_video(
                        chat_id=update.effective_chat.id, video=tut["file_id"],
                        caption=caption, reply_markup=kb)
                return True
            except Exception:  # noqa: BLE001 — فایل نامعتبر؛ سقوط به نمایش متنی
                pass
        await safe_edit(q, tut["text"] or "", reply_markup=kb)
    elif route.startswith("tut:"):
        await _show_tutorials_os_admin(update, tg_id, route.split(":", 1)[1])
    elif route == "buttons":
        await _show_buttons_admin(update, tg_id)
    elif route.startswith("btntoggle:"):
        bid = int(route.split(":")[1])
        if not await _deny(update, tg_id, "buttons"):
            admin_service.toggle_button(bid)
            await _show_buttons_admin(update, tg_id)
    elif route.startswith("btnedit:"):
        if await _deny(update, tg_id, "buttons"):
            return True
        _bid_edit125 = int(route.split(":")[1])
        set_state(context, "adm_btn_edit", bid=_bid_edit125, step=0, buf={})
        _btn_cur125 = _button_values(_bid_edit125)
        _btn_line125 = _cur_line("متن دکمه", _btn_cur125[0]) if _btn_cur125[0] else ""
        await safe_edit(q, _btn_line125 + "🔘 متن جدید دکمه را ارسال کنید:",
                        reply_markup=back_only("adm:buttons"))
    elif route == "texts":
        await _show_texts_admin(update, tg_id)
    elif route.startswith("textedit:"):
        key = route.split(":", 1)[1]
        if await _deny(update, tg_id, "texts"):
            return True
        cur, is_custom = _effective_bot_text(key)
        set_state(context, "adm_text_edit", key=key)
        _kb_rows = _text_copy_rows(cur)
        _kb_rows.append([InlineKeyboardButton("🔹 بازگردانی به پیش‌فرض",
                                       callback_data=f"adm:textreset:{key}")])
        _kb_rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data="adm:texts"),
                         InlineKeyboardButton("🏠 شروع مجدد", callback_data="main")])
        _kb_rows.append([InlineKeyboardButton("🛠 پنل مدیریت", callback_data="admin")])
        await safe_edit(q, f"✏️ ویرایش {_bot_text_label(key)}\nوضعیت: {'متن سفارشی' if is_custom else 'متن پیش‌فرض ربات'}\n\n📝 متن فعلی:\n{cur[:600]}\n\n{_text_copy_hint(cur)}\nیا متن جدید کامل را از اول بنویسید.\nبرای برگرداندن متن پیش‌فرض روی دکمه «🔹 بازگردانی به پیش‌فرض» بزنید (یا فقط «-» بفرستید):",
                        reply_markup=InlineKeyboardMarkup(_kb_rows))
    elif route.startswith("textreset:"):
        key = route.split(":", 1)[1]
        if await _deny(update, tg_id, "texts"):
            return True
        admin_service.set_message_text(key, "")
        clear_state(context)
        await _show_texts_admin(update, tg_id, notice="🔹 متن به پیش‌فرض ربات برگشت.")
    elif route == "broadcast":
        await _show_broadcast_admin(update, tg_id)
    elif route.startswith("bcaud:"):
        if await _deny(update, tg_id, "broadcast"):
            return True
        set_state(context, "adm_broadcast", audience=route.split(":", 1)[1])
        await safe_edit(q, "📣 متن پیام همگانی را ارسال کنید:",
                        reply_markup=back_only("adm:broadcast"))
    elif route == "reports":
        await _show_reports_admin(update, tg_id)
    elif route == "expenses":
        await _show_expenses_admin(update, tg_id)
    elif route == "expnew":
        if await _deny(update, tg_id, "reports"):
            return True
        set_state(context, "adm_expense_new", step=0, buf={})
        await safe_edit(q, "🧾 دسته هزینه را ارسال کنید (مثلاً سرور/لایسنس):",
                        reply_markup=back_only("adm:reports"))
    elif route.startswith("expdelok:"):
        _eid = int(route.split(":")[1])
        if await _deny(update, tg_id, "reports"):
            return True
        _ok, _msg = admin_service.delete_expense(_eid)
        if _ok:
            await _show_expenses_admin(update, tg_id)
        else:
            await safe_edit(q, "⚠️ " + _msg, reply_markup=back_only("adm:expenses"))
    elif route.startswith("expdel:"):
        _eid = int(route.split(":")[1])
        if await _deny(update, tg_id, "reports"):
            return True
        _e = next((x for x in admin_service.list_expenses(100) if x["id"] == _eid), None)
        if not _e:
            await safe_edit(q, "⚠️ هزینه یافت نشد.", reply_markup=back_only("adm:expenses"))
            return True
        kb = menu([
            [("✅ بله، حذف کن", f"adm:expdelok:{_eid}"),
             ("❌ انصراف", "adm:expenses")],
        ])
        await safe_edit(q, f"🗑 مطمئن هستید هزینه «{_e['category']} — {rial(_e['amount'])}» حذف شود؟",
                        reply_markup=kb)
    elif route == "monitor":
        await _show_monitor_admin(update, tg_id)
    elif route == "setsearch":
        if await _deny(update, tg_id):
            return True
        set_state(context, "adm_set_search")
        await safe_edit(q, "🔍 جستجوی تنظیمات پنل\n\n"
                        "کلمه‌ای از نام تنظیم را بفرستید (مثلاً: بکاپ، کارت، معرفی، تست، کانال، "
                        "تعمیرات، آپدیت، سرور، پیام همگانی) تا دکمه خودش را نشان دهم:",
                        reply_markup=back_only("admin"))
    elif route == "mycard":
        await _show_my_card(update, tg_id)
    elif route in ("mycardnum", "mycardholder", "mycardnote"):
        if await _deny(update, tg_id):
            return True
        _field = {"mycardnum": "number", "mycardholder": "holder",
                  "mycardnote": "note"}[route]
        set_state(context, "adm_my_card", field=_field)
        _my_cur125 = admin_service.get_own_card(tg_id) or {}
        _my_labels125 = {"number": "شماره کارت", "holder": "نام صاحب حساب",
                         "note": "یادداشت پرداخت"}
        _prompt = {
            "number": "💳 شماره کارت ۱۶ رقمی خود را ارسال کنید (بدون فاصله یا خط تیره هم می‌توانید بفرستید):",
            "holder": "👤 نام صاحب حساب (نام روی کارت) را ارسال کنید:",
            "note": "📝 یادداشت پرداخت را ارسال کنید (برای خالی‌کردن «-» بفرستید):",
        }[_field]
        await safe_edit(q, _cur_line(_my_labels125[_field], _my_cur125.get(_field)) + _prompt,
                        reply_markup=back_only("adm:mycard"))
    elif route == "mycarddel":
        if await _deny(update, tg_id):
            return True
        admin_service.clear_own_card(tg_id)
        await _show_my_card(
            update, tg_id,
            notice="🗑 کارت اختصاصی شما حذف شد؛ از حالا کارت مدیر اصلی به کاربران شما نمایش داده می‌شود.")
    elif route == "settings":
        await _show_settings_admin(update, tg_id)
    elif route.startswith("settoggle:"):
        key = route.split(":", 1)[1]
        if not await _deny(update, tg_id, "settings"):
            admin_service.toggle_setting(key)
            await _show_settings_admin(update, tg_id)
    elif route.startswith("setcard:"):
        field = route.split(":", 1)[1]
        if await _deny(update, tg_id, "settings"):
            return True
        set_state(context, "adm_set_card", field=field)
        _hint = " (درصد بین ۰ تا ۱۰۰)" if (field.startswith("referral_") and field.endswith("_percent")) or field == "renewal_cashback_percent" else ""
        if field == "referral_renewal_gift_every":
            _hint = " (عدد صحیح مثبت؛ مجموع تمدید دعوت‌شده‌ها برای هدیه دوباره معرف)"
        if field == "channel_url":
            _hint = "\n(لینک کامل مثل https://t.me/... یا @نام_کانال؛ برای حذف نمایش دکمه «-» بفرستید)"
        _set_labels125 = {"card_number": "شماره کارت", "card_holder": "صاحب حساب",
                          "card_note": "یادداشت پرداخت",
                          "channel_url": "لینک کانال اطلاع‌رسانی",
                          "referral_reward_percent": "پاداش معرف (٪)",
                          "referral_discount_percent": "بازگشت کیف پول خریدار با معرف (٪)",
                          "renewal_cashback_percent": "بازگشت تمدید بدون معرف (٪)",
                          "referral_renewal_gift_every": "هدیه تمدید دعوت (عدد)"}
        _set_label125 = _set_labels125.get(field, field)
        _set_cur125 = admin_service.get_setting(field)
        if _set_cur125 is None and field in ("card_number", "card_holder", "card_note"):
            _set_cur125 = getattr(settings, field, None)
        await safe_edit(q, _cur_line(_set_label125, _set_cur125)
                        + f"✏️ مقدار جدید «{_set_label125}» را ارسال کنید{_hint}:",
                        reply_markup=back_only("adm:settings"))
    elif route.startswith("testcfgsrv:"):
        if await _deny(update, tg_id, "settings"):
            return True
        _sid = int(route.split(":")[1])
        admin_service.update_test_config("server_id", _sid or None)
        await _show_test_config_admin(update, tg_id)
    elif route.startswith("testcfgprofset:"):
        if await _deny(update, tg_id, "settings"):
            return True
        _pname = route.split(":", 1)[1]
        admin_service.update_test_config("um_profile_name", _pname or "-")
        await _show_test_config_admin(update, tg_id)
    elif route == "testcfgprofiles":
        if await _deny(update, tg_id, "settings"):
            return True
        _cfg = admin_service.get_test_config()
        _sid = _cfg.server_id or next(
            (sv.id for sv in admin_service.list_servers() if sv.is_active), None)
        if not _sid:
            await safe_edit(q, "⚠️ اول سرور تست را انتخاب کنید.",
                            reply_markup=back_only("adm:testcfg"))
            return True
        try:
            _names = await asyncio.to_thread(um.list_um_profiles, _sid)
        except Exception as e:  # noqa: BLE001
            await safe_edit(q, f"⚠️ خواندن پروفایل‌های سرور ناموفق بود:\n{e}",
                            reply_markup=back_only("adm:testcfg"))
            return True
        _rows = [[(f"🔗 {_n[:45]}", f"adm:testcfgprofset:{_n}")]
                 for _n in _names if len(_n.encode("utf-8")) <= 55]
        _rows.append([("✍️ ورود دستی نام پروفایل", "adm:testcfgprofmanual")])
        _rows.append([("🧹 حذف اتصال پروفایل (ساخت خودکار ربات)", "adm:testcfgprofset:")])
        _txt = "📋 پروفایل User Manager سرور تست را انتخاب کنید:"
        if not _names:
            _txt += "\n(پروفایلی خوانده نشد؛ نام را می‌توانید دستی وارد کنید.)"
        await safe_edit(q, _txt, reply_markup=menu(_rows, "adm:testcfg"))
    elif route == "testcfgprofmanual":
        if await _deny(update, tg_id, "settings"):
            return True
        set_state(context, "adm_test_profile")
        await safe_edit(q, _cur_line("پروفایل سرور تست",
                                     admin_service.get_test_config().um_profile_name)
                        + "🔗 نام دقیق پروفایل User Manager سرور تست را ارسال کنید "
                        "(برای حذف اتصال و ساخت خودکار ربات «-» بفرستید):",
                        reply_markup=back_only("adm:testcfg"))
    elif route == "testcfgsrvpick":
        if await _deny(update, tg_id, "settings"):
            return True
        _rows = [[(f"🖥 {sv.name} ({sv.host})", f"adm:testcfgsrv:{sv.id}")]
                 for sv in admin_service.list_servers()]
        _rows.append([("🚫 بدون سرور (حذف انتخاب)", "adm:testcfgsrv:0")])
        await safe_edit(q, "🖥 سرور ساخت اکانت تست را انتخاب کنید:",
                        reply_markup=menu(_rows, "adm:testcfg"))
    elif route == "testcfg":
        await _show_test_config_admin(update, tg_id)
    elif route == "testcfg_hours":
        if await _deny(update, tg_id, "settings"):
            return True
        set_state(context, "adm_test_hours")
        await safe_edit(q, _cur_line("مدت اکانت تست (ساعت)",
                                     admin_service.get_test_config().duration_hours)
                        + "⏱ مدت اکانت تست را به ساعت ارسال کنید (مثلاً 2):",
                        reply_markup=back_only("adm:testcfg"))
    elif route == "testcfg_volume":
        if await _deny(update, tg_id, "settings"):
            return True
        set_state(context, "adm_test_volume")
        _cfg_vol125 = admin_service.get_test_config()
        await safe_edit(q, _cur_line("حجم اکانت تست (مگابایت)",
                                     int(_cfg_vol125.volume_bytes or 0) // (1024 * 1024))
                        + "📶 حجم اکانت تست را به مگابایت ارسال کنید (مثلاً 500؛ 0 = نامحدود):",
                        reply_markup=back_only("adm:testcfg"))
    elif route == "testcfg_max":
        if await _deny(update, tg_id, "settings"):
            return True
        set_state(context, "adm_test_max")
        await safe_edit(q, _cur_line("سقف استفاده هر کاربر از تست",
                                     admin_service.get_test_config().max_per_user)
                        + "🔢 هر کاربر چند بار می‌تواند اکانت تست بگیرد؟:",
                        reply_markup=back_only("adm:testcfg"))
    elif route == "testcfgtoggle":
        if await _deny(update, tg_id, "settings"):
            return True
        _cfg = admin_service.get_test_config()
        admin_service.update_test_config("is_active", not _cfg.is_active)
        await _show_test_config_admin(update, tg_id)
    elif route == "setovpn":
        if await _deny(update, tg_id, "settings"):
            return True
        set_state(context, "adm_default_ovpn")
        await safe_edit(q, "📎 فایل خام کانفیگ (.ovpn) را همینجا ارسال کنید (به‌صورت فایل/Document).\n"
                        "این فایل برای همه سرورهایی که فایل اختصاصی ندارند استفاده می‌شود؛ "
                        "سرتیفیکیت‌ها و تنظیماتش دست‌نخورده می‌مانند و ربات فقط یوزر/پسورد هر کاربر را جایگزین می‌کند.",
                        reply_markup=back_only("adm:settings"))
    elif route == "setovpndel":
        if await _deny(update, tg_id, "settings"):
            return True
        kb = menu([
            [("✅ بله، حذف کن", "adm:setovpndelyes"),
             ("❌ انصراف", "adm:settings")],
        ])
        await safe_edit(q, "🗑 فایل خام کانفیگ پیش‌فرض حذف شود؟ از این به بعد برای سرورهای بدون فایل اختصاصی، کانفیگ خودکار ساخته می‌شود.",
                        reply_markup=kb)
    elif route == "setovpndelyes":
        if await _deny(update, tg_id, "settings"):
            return True
        admin_service.clear_default_ovpn_file()
        await _show_settings_admin(update, tg_id)
    elif route == "update":
        await _show_update_admin(update, tg_id)
    elif route == "updateNow":
        if await _deny(update, tg_id, "settings"):
            return True
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ آپدیت ربات فقط برای مدیر اصلی (Super Admin) مجاز است.",
                            reply_markup=back_only("admin"))
            return True
        await safe_edit(q, "🔄 در حال دریافت آپدیت از GitHub و نصب وابستگی‌ها…\n"
                        "ممکن است تا یک دقیقه طول بکشد.",
                        reply_markup=back_only("adm:update"))
        try:
            res = await asyncio.to_thread(updater.pull_and_install_deps)
        except Exception as e:  # noqa: BLE001
            await safe_edit(q, f"⚠️ آپدیت انجام نشد:\n{str(e)[-1500:]}",
                            reply_markup=back_only("adm:update"))
            return True
        if not res["updated"]:
            await safe_edit(q, f"✅ ربات به‌روز است و آپدیت جدیدی پیدا نشد.\n"
                            f"🤖 نسخه: {res['after']['version']} | کامیت: {res['after']['commit']}",
                            reply_markup=back_only("adm:update"))
            return True
        await safe_edit(q,
                        f"✅ آپدیت دریافت شد.\n"
                        f"🤖 نسخه جدید: {res['after']['version']}\n"
                        f"📌 کامیت: {res['after']['commit']}\n"
                        f"📦 {res['deps']}\n\n"
                        "🔄 ربات در حال راه‌اندازی مجدد است؛ چند ثانیه بعد در دسترس خواهد بود.",
                        reply_markup=back_only("admin"))
        asyncio.create_task(_restart_after_update())
    elif route == "versions":
        await _show_versions_admin(update, tg_id)
    elif route.startswith("vers:"):
        _pg = route[5:]
        await _show_versions_admin(update, tg_id, int(_pg) if _pg.isdigit() else 0)
    elif route.startswith("ver:"):
        _vp = route[4:].split(":")
        await _confirm_version_admin(update, tg_id, _vp[0].strip(),
                                     int(_vp[1]) if len(_vp) > 1 and _vp[1].isdigit() else 0)
    elif route.startswith("vergo:"):
        version = route[6:].strip()
        if await _deny(update, tg_id, "settings"):
            return True
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ انتخاب نسخه ربات فقط برای مدیر اصلی (Super Admin) مجاز است.",
                            reply_markup=back_only("adm:update"))
            return True
        if not updater.is_valid_version(version):
            await safe_edit(q, "⚠️ نسخه نامعتبر است.",
                            reply_markup=back_only("adm:versions"))
            return True
        await safe_edit(q, f"🧭 در حال دریافت نسخه {version} از GitHub و نصب آن…\n"
                        "ممکن است تا یک دقیقه طول بکشد.",
                        reply_markup=back_only("adm:update"))
        try:
            res = await asyncio.to_thread(updater.apply_version, version)
        except Exception as e:  # noqa: BLE001
            await safe_edit(q, f"⚠️ نصب نسخه انجام نشد:\n{str(e)[-1500:]}",
                            reply_markup=back_only("adm:update"))
            return True
        try:
            db = SessionLocal()
            try:
                admin_service._audit(db, "admin", tg_id, "bot_version_switch",
                                     "bot", None,
                                     {"target": version,
                                      "resulting": res["after"]["version"]})
                db.commit()
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            pass
        await safe_edit(q,
                        f"✅ نسخه {version} نصب شد.\n"
                        f"🤖 نسخه روی دیسک: {res['after']['version']}\n"
                        f"📦 {res['deps']}\n\n"
                        "🔄 ربات در حال راه‌اندازی مجدد است؛ چند ثانیه بعد با نسخه انتخاب‌شده در دسترس خواهد بود.",
                        reply_markup=back_only("admin"))
        asyncio.create_task(_restart_after_update())
    elif route == "backup":
        await _show_backup_admin(update, tg_id)
    elif route in ("backupnow", "backuplatest"):
        return await _backup_now_send(update, context, tg_id)
    elif route.startswith("backupsend:"):
        bid = int(route.split(":")[1])
        if await _deny(update, tg_id, "backup"):
            return True
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ ارسال بکاپ فقط برای مدیر اصلی مجاز است.",
                            reply_markup=back_only("adm:backup"))
            return True
        b = next((x for x in admin_service.list_backups(30) if x["id"] == bid), None)
        if not b:
            await safe_edit(q, "⚠️ بکاپ یافت نشد.", reply_markup=back_only("adm:backup"))
            return True
        if not admin_service.get_backup_channel_id():
            await safe_edit(q, "⚠️ هنوز کانال مقصد بکاپ تنظیم نشده است؛ فایل جایی ارسال نشد.\n"
                            "از دکمه «🔗 تغییر لینک کانال بکاپ» کانال را وصل کنید.",
                            reply_markup=back_only("adm:backup"))
            return True
        try:
            await send_backup_to_channel(context.bot, b)
            await safe_edit(q, "✅ فایل بکاپ به کانال ارسال شد.",
                            reply_markup=back_only("adm:backup"))
        except Exception as e:  # noqa: BLE001
            await safe_edit(q, f"⚠️ ارسال به کانال ناموفق بود:\n{str(e)[:300]}",
                            reply_markup=back_only("adm:backup"))
    elif route == "backuptime":
        if await _deny(update, tg_id, "backup"):
            return True
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ تغییر ساعت بکاپ فقط برای مدیر اصلی مجاز است.",
                            reply_markup=back_only("adm:backup"))
            return True
        set_state(context, "adm_backup_time")
        await safe_edit(q, f"🕒 ساعت بکاپ روزانه را به وقت ایران ارسال کنید (مثلاً 22 یا 8 یا 03:00).\n"
                        f"ساعت فعلی: {admin_service.get_backup_time()}",
                        reply_markup=back_only("adm:backup"))
    elif route == "backupchannel":
        if await _deny(update, tg_id, "backup"):
            return True
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ تغییر لینک کانال بکاپ فقط برای مدیر اصلی مجاز است.",
                            reply_markup=back_only("adm:backup"))
            return True
        set_state(context, "adm_backup_channel")
        await safe_edit(q, _cur_line("کانال مقصد بکاپ",
                                      admin_service.get_backup_channel_id())
                        + "🔗 لینک/کانال مقصد بکاپ را از اینجا تغییر دهید:\n"
                        "۱) هر پیامی را از داخل کانال (که ربات در آن ادمین است) به همین چت فوروارد کنید، یا\n"
                        "۲) شناسه عددی کانال (مثل -1001234567890) یا @نام_عمومی_کانال را بفرستید.\n"
                        "⚠️ لینک دعوت https://t.me/+... برای ارسال مستقیم قابل استفاده نیست.\n"
                        "برای حذف مقصد «-» بفرستید.",
                        reply_markup=back_only("adm:backup"))
    elif route == "backupauto":
        if await _deny(update, tg_id, "backup"):
            return True
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ روشن/خاموش‌کردن ارسال خودکار بکاپ فقط برای مدیر اصلی مجاز است.",
                            reply_markup=back_only("adm:backup"))
            return True
        admin_service.set_backup_auto_send(not admin_service.get_backup_auto_send())
        await _show_backup_admin(update, tg_id)
        return True
    elif route.startswith("backuprestoreok:"):
        _bid = int(route.split(":")[1])
        await _restore_backup_confirmed(update, context, tg_id, _bid)
    elif route.startswith("backuprestore:"):
        _bid = int(route.split(":")[1])
        if await _deny(update, tg_id, "backup"):
            return True
        if not _is_super_admin(tg_id):
            await safe_edit(q, "⛔ بازگردانی بکاپ فقط برای مدیر اصلی مجاز است.",
                            reply_markup=back_only("adm:backup"))
            return True
        _b = next((x for x in admin_service.list_backups(30) if x["id"] == _bid), None)
        if not _b:
            await safe_edit(q, "⚠️ بکاپ یافت نشد.", reply_markup=back_only("adm:backup"))
            return True
        await safe_edit(q, f"♻️ بازگردانی بکاپ «{_b['filename']}» ({fmt_dt(_b['created_at'], False)})؟\n\n"
                        "⚠️ دیتابیس فعلی با محتوای این بکاپ جایگزین می‌شود و تغییرات بعد از آن بکاپ از بین می‌رود.\n"
                        "قبل از بازگردانی، یک بکاپ ایمنی از وضعیت فعلی ساخته می‌شود.",
                        reply_markup=menu([[("✅ بله، بازگردانی کن", f"adm:backuprestoreok:{_bid}")],
                                           [("❌ انصراف", "adm:backup")]], "adm:backup"))
    elif route == "exports":
        await _show_exports_admin(update, tg_id)
    elif route.startswith("exp:"):
        kind = route.split(":", 1)[1]
        if await _deny(update, tg_id, "reports"):
            return True
        try:
            from app.services import export as export_svc
            data = await asyncio.to_thread(
                export_svc.build_excel, kind, _support_scope_id(tg_id))
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only("adm:exports"))
            return True
        await context.bot.send_document(chat_id=tg_id, document=data,
                                        filename=f"{kind}.xlsx",
                                        caption="📤 خروجی Excel",
                                        reply_markup=back_only("adm:exports"))
        await safe_edit(q, "✅ فایل Excel ارسال شد.", reply_markup=back_only("adm:exports"))
    else:
        return False
    return True


# ---------------------------------------------------------------------------
# ورودی متنی مدیریت
# ---------------------------------------------------------------------------
async def _finish_step(update, context, steps, state, text, next_prompt_reply):
    """مدیریت گام‌های چندمرحله‌ای ساخت (برگرداندن داده نهایی یا None)."""
    step = int(state.get("step") or 0)
    buf = dict(state.get("buf") or {})
    buf[steps[step][0]] = text.strip()
    step += 1
    if step < len(steps):
        set_state(context, state["kind"], step=step, buf=buf,
                  **{k: v for k, v in state.items()
                     if k not in ("kind", "step", "buf")})
        markup = None
        _prompt = steps[step][1]
        if state.get("kind") == "adm_srv_new" and steps[step][0] == "use_ssl":
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ بله — اتصال امن (API-SSL)", callback_data="adm:srvsslnew:1"),
                InlineKeyboardButton("❌ خیر — API معمولی", callback_data="adm:srvsslnew:0"),
            ]])
        await update.message.reply_text(_prompt, reply_markup=markup)
        return None
    clear_state(context)
    return buf


def _num(raw: str, fa: str) -> int:
    try:
        return int(common.en_digits(str(raw)).replace(",", "").replace("٬", "").strip())
    except ValueError:
        raise ValueError(f"«{fa}» باید عدد باشد")


def _float(raw: str, fa: str) -> float:
    try:
        return float(common.en_digits(str(raw)).replace(",", "").strip())
    except ValueError:
        raise ValueError(f"«{fa}» باید عدد باشد")


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE,
                          state: dict) -> bool:
    """دریافت فایل .ovpn آپلودی مدیر: برای سرور (adm_srv_ovpn) یا پیش‌فرض سراسری (adm_default_ovpn)."""
    if not state or state.get("kind") not in ("adm_srv_ovpn", "adm_default_ovpn"):
        return False
    _is_default = state.get("kind") == "adm_default_ovpn"
    tg_id = _pv_tg(context, update.effective_user.id)
    doc = update.message.document if update.message else None
    if not doc:
        return False
    if not is_admin(tg_id) or not has_perm(tg_id, "settings" if _is_default else "servers"):
        clear_state(context)
        await update.message.reply_text(NOT_AUTHORIZED,
                                        reply_markup=common.result_keyboard(tg_id, "main"))
        return True
    sid = int(state.get("sid") or 0)
    _back = "adm:settings" if _is_default else f"adm:srv:{sid}"
    filename = doc.file_name or ""
    if not filename.lower().endswith(".ovpn"):
        await update.message.reply_text("⚠️ لطفاً فقط فایل با پسوند .ovpn ارسال کنید.",
                                        reply_markup=back_only(_back))
        return True
    if doc.file_size and doc.file_size > admin_service.OVPN_FILE_MAX_BYTES:
        await update.message.reply_text("⚠️ حجم فایل بیش از حد مجاز است (حداکثر ۱ مگابایت).",
                                        reply_markup=back_only(_back))
        return True
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        data = bytes(await tg_file.download_as_bytearray())
        if _is_default:
            admin_service.set_default_ovpn_file(filename, data)
        else:
            admin_service.set_server_ovpn_file(sid, filename, data)
    except ValueError as e:
        await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only(_back))
        return True
    except Exception as e:  # noqa: BLE001
        await update.message.reply_text(f"⚠️ دریافت فایل ناموفق بود: {e}",
                                        reply_markup=back_only(_back))
        return True
    clear_state(context)
    if _is_default:
        _ok_txt = (f"✅ فایل خام «{filename}» به‌عنوان پیش‌فرض ثبت شد.\n"
                   "از این پس برای هر سروری که فایل اختصاصی ندارد، همین فایل (با سرتیفیکیت‌ها و "
                   "تنظیمات خودش، فقط با یوزر/پسورد هر کاربر) برای کاربران ارسال می‌شود.")
    else:
        _ok_txt = f"✅ فایل «{filename}» برای سرور ثبت شد و از این پس کانفیگ کاربران همین فایل خواهد بود."
    await update.message.reply_text(_ok_txt, reply_markup=back_only(_back))
    return True


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE,
                       state: dict) -> bool:
    """دریافت ویدئوی آموزش در مرحله ساخت آموزش (state: adm_tut_new, step=1)."""
    if not state or state.get("kind") != "adm_tut_new":
        return False
    tg_id = _pv_tg(context, update.effective_user.id)
    if not is_admin(tg_id) or not has_perm(tg_id, "tutorials"):
        clear_state(context)
        await update.message.reply_text(NOT_AUTHORIZED,
                                        reply_markup=common.result_keyboard(tg_id, "main"))
        return True
    if int(state.get("step") or 0) != 1:
        await update.message.reply_text(
            "🎬 الان مرحله ویدئو نیست. برای ویدئو باید در مرحله ساخت آموزش، "
            "بعد از متن، فایل ویدئو بفرستید یا «-» بفرستید.",
            reply_markup=back_only("adm:tutorials"))
        return True
    msg = update.message
    file_id, media_type = None, None
    if getattr(msg, "video", None):
        file_id, media_type = msg.video.file_id, "video"
    elif getattr(msg, "video_note", None):
        file_id, media_type = msg.video_note.file_id, "video"
    elif getattr(msg, "animation", None):
        file_id, media_type = msg.animation.file_id, "animation"
    elif getattr(msg, "document", None):
        doc = msg.document
        mime = (doc.mime_type or "").lower()
        fname = (doc.file_name or "").lower()
        if mime.startswith("video/") or fname.endswith((".mp4", ".mov", ".mkv", ".webm", ".avi")):
            file_id, media_type = doc.file_id, "video"
    if not file_id:
        await update.message.reply_text(
            "⚠️ فایل ارسالی ویدئو نیست. یک فایل ویدئو (مثلاً mp4) بفرستید یا «-» بفرستید.",
            reply_markup=back_only("adm:tutorials"))
        return True
    buf = dict(state.get("buf") or {})
    buf["file_id"] = file_id
    buf["media_type"] = media_type
    set_state(context, "adm_tut_new", os=state.get("os") or "android", step=2, buf=buf)
    await update.message.reply_text(
        "✅ ویدئو دریافت شد.\n⬇️ لینک دانلود نرم‌افزار را ارسال کنید («-» یعنی بدون لینک):",
        reply_markup=back_only("adm:tutorials"))
    return True


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE,
                      state: dict, text: str) -> bool:
    kind = state.get("kind")
    tg_id = _pv_tg(context, update.effective_user.id)
    if not kind or not kind.startswith("adm_"):
        return False
    clear = True  # اکثر فلوها یک‌مرحله‌ای‌اند؛ چندمرحله‌ای‌ها خودشان clear می‌کنند

    if kind == "adm_pv_user_search":
        # جستجوی کاربر برای «حالت نما» (نسخه 1.3.166) — فقط مدیر اصلی.
        # سه منبع (نسخه 1.3.170): کاربران ربات (همان جستجوی اصلی نرمال‌شده)،
        # اکانت‌های ایمپورت‌شده بدون مالک، و کاربران زنده فقط-میکروتیک — با
        # تطابق بخشی از نام کاربری اکانت یا کامنت در هر سه.
        clear_state(context)
        if not _is_super_admin(tg_id):
            await update.message.reply_text(
                "⛔ حالت نما فقط برای مدیر اصلی مجاز است.",
                reply_markup=back_only("admin"))
            return True
        _res_pv = admin_service.search_users(text, limit=50)
        _rows_pv = []
        _seen_pv_users172 = set()
        _added_pv_acc172 = set()

        def _pv_user_row172(_c172):
            _tg172 = int(_c172.get("telegram_id") or 0)
            _nm172 = (_c172.get("first_name") or _c172.get("username") or "کاربر")
            if _tg172 > 0 and _c172.get("username"):
                _lb172 = f"👤 {_nm172} (@{_c172.get('username')} | {_tg172})"
            elif _tg172 > 0:
                _lb172 = f"👤 {_nm172} ({_tg172})"
            else:
                _lb172 = f"👤 {_nm172} — کاربر MikroTik (بدون تلگرام)"
            return [(_lb172, f"adm:pvu:{_c172['id']}")]

        for _c172 in _res_pv:
            _cid172 = int(_c172.get("id") or 0)
            if not _cid172 or _cid172 in _seen_pv_users172:
                continue
            _seen_pv_users172.add(_cid172)
            _rows_pv.append(_pv_user_row172(_c172))
        for _a172 in admin_service.search_unclaimed_accounts(text, limit=50):
            _aid172 = int(_a172.get("id") or 0)
            if not _aid172 or _aid172 in _added_pv_acc172:
                continue
            _added_pv_acc172.add(_aid172)
            _lb172 = (f"🔑 {_a172['username']} — ایمپورت MikroTik "
                      f"(بدون مالک) — {_a172.get('server_name') or '—'}")
            _cmt172 = str(_a172.get("comment") or "").strip()
            if _cmt172:
                _lb172 += f" — کامنت: {_cmt172[:60]}"
            _rows_pv.append([(_lb172, f"adm:pvacc:{_aid172}")])
        _all170 = {"bot_users": [], "mikrotik_users": [], "live_errors": []}
        try:
            from app.services import referral as _ref_pv170
            _all170 = _ref_pv170.search_all_users_for_ref(text, limit=50)
        except Exception:  # noqa: BLE001 — نبود نتیجه زنده نباید جستجو را بشکند
            pass
        # ادغام کاربران رباتِ جستجوی یکجا که در جستجوی اصلی نیامده‌اند (نسخه 1.3.171).
        # کاربران placeholder میکروتیک (تلگرام منفی) هم با adm:pvu نمایش داده می‌شوند
        # و نمایشان باز می‌شود؛ حذفشان در نسخه قبل نتیجه جستجو را خالی می‌کرد (نسخه 1.3.172).
        for _c172 in _all170.get("bot_users") or []:
            _cid172 = int(_c172.get("id") or 0)
            if not _cid172 or _cid172 in _seen_pv_users172:
                continue
            _seen_pv_users172.add(_cid172)
            _rows_pv.append(_pv_user_row172(_c172))
        _live170 = _all170.get("mikrotik_users") or []
        for _m172 in _live170:
            _uname172 = str(_m172.get("username") or "")
            _srv172 = _m172.get("server_name") or "—"
            _cmt172 = str(_m172.get("comment") or "").strip()
            _acc172 = _m172.get("account_id")
            if _acc172 is not None:
                # اکانت در دیتابیس هست ولی ممکن است چون کامنتش در دیتابیس خالی/قدیمی
                # است در بخش بدون مالک بالا نیامده باشد؛ نتیجه زنده را دور نریز (نسخه 1.3.172).
                _aid172 = int(_acc172)
                if _aid172 in _added_pv_acc172:
                    continue
                _added_pv_acc172.add(_aid172)
                _lb172 = f"🔑 {_uname172} — اکانت MikroTik در ربات — {_srv172}"
                if _cmt172:
                    _lb172 += f" — کامنت: {_cmt172[:60]}"
                _rows_pv.append([(_lb172, f"adm:pvacc:{_aid172}")])
            else:
                _lb172 = f"📡 {_uname172} — {_srv172} (فقط میکروتیک)"
                if _cmt172:
                    _lb172 += f" — کامنت: {_cmt172[:60]}"
                _rows_pv.append([(_lb172, f"adm:pvmt:{_m172['server_id']}:{_uname172}")])
        _rows_pv = _rows_pv[:50]
        if _rows_pv:
            await update.message.reply_text(
                "👁 کاربر موردنظر را انتخاب کنید:",
                reply_markup=menu(_rows_pv, "adm:pvusers"))
        else:
            # تشخیص علت خالی بودن (نسخه 1.3.171): اگر خواندن سرورها خطا داشته
            # باشد همین‌جا دیده می‌شود تا «یافت نشد» با قطع بودن سرور اشتباه نشود.
            _diag170 = ("🔍 بررسی شد و نتیجه‌ای نبود: در کاربران/اکانت‌های دیتابیس "
                        "(نام کاربری/کامنت ذخیره‌شده و اکانت بدون مالک) و در کاربران "
                        "زنده سرورهای MikroTik (نام کاربری/کامنت روی سرور) این عبارت "
                        "پیدا نشد.")
            _lerr170 = _all170.get("live_errors") or []
            if _lerr170:
                _diag170 += ("\n⚠️ خطای خواندن بعضی سرورها: "
                             + " | ".join(str(x)[:120] for x in _lerr170[:3]))
            await update.message.reply_text(
                "⚠️ کاربری با این مشخصات یافت نشد.\n" + _diag170,
                reply_markup=back_only("adm:pvusers"))
        return True

    if kind == "adm_mkt_search":
        clear_state(context)
        _sq124 = _sanitize_search_q(text)
        _sid124 = int(state.get("sid") or 0)
        if not _sq124:
            await update.message.reply_text(
                "⚠️ عبارت جستجو خالی است؛ بخشی از نام کاربری یا کامنت را بفرستید.",
                reply_markup=back_only(f"adm:mktlist:{_sid124}:1:all"))
            return True
        await update.message.reply_text(
            f"🔍 جستجو: «{_sq124}»\nروی دکمه بزنید تا کاربران این سرور که نام کاربری یا کامنت‌شان این بخش را دارد نشان داده شوند:",
            reply_markup=menu(
                [[(f"🔍 مشاهده نتایج «{_sq124}»", f"adm:mktlist:{_sid124}:1:q_{_sq124}")]],
                f"adm:mktlist:{_sid124}:1:all"))
        return True

    if kind == "adm_allmkt_search":
        clear_state(context)
        _sq124 = _sanitize_search_q(text)
        if not _sq124:
            await update.message.reply_text(
                "⚠️ عبارت جستجو خالی است؛ بخشی از نام کاربری یا کامنت را بفرستید.",
                reply_markup=back_only("adm:allusersmkt"))
            return True
        await update.message.reply_text(
            f"🔍 جستجو: «{_sq124}»\nروی دکمه بزنید تا کاربران همه سرورها که نام کاربری یا کامنت‌شان این بخش را دارد نشان داده شوند:",
            reply_markup=menu(
                [[(f"🔍 مشاهده نتایج «{_sq124}»", f"adm:allmktflt:q_{_sq124}")]],
                "adm:allusersmkt"))
        return True

    if kind == "adm_ppp_secret":
        _buf141 = dict(state.get("buf") or {})
        if not _is_super_admin(tg_id):
            clear_state(context)
            await update.message.reply_text(
                "⛔ ساخت سکرت PPP فقط برای مدیر اصلی است.",
                reply_markup=back_only("adm:userssplit"))
            return True
        _raw141 = str(text or "").strip()
        if not _buf141.get("name"):
            if not _raw141 or any(ch.isspace() for ch in _raw141) or len(_raw141) > 64:
                await update.message.reply_text(
                    "⚠️ نام کاربری سکرت باید بدون فاصله و بین ۱ تا ۶۴ نویسه باشد؛ دوباره ارسال کنید:",
                    reply_markup=back_only("adm:userssplit"))
                return True
            _buf141["name"] = _raw141
            set_state(context, "adm_ppp_secret", buf=_buf141)
            await update.message.reply_text(
                "🔑 رمز سکرت را ارسال کنید؛ برای رمز = نام کاربری (مثل hasan/hasan) فقط «-» بفرستید:",
                reply_markup=back_only("adm:userssplit"))
            return True
        _buf141["password"] = _buf141["name"] if _raw141 in ("-", "") else _raw141
        if _buf141.get("template_name"):
            clear_state(context)
            await update.message.reply_text(
                "🔄 در حال ساخت سکرت PPP روی MikroTik… لطفاً صبر کنید.",
                reply_markup=back_only("adm:userssplit"))
            try:
                _res141 = await asyncio.to_thread(
                    create_ppp_secret_for_admin,
                    int(_buf141.get("server_id") or 0), str(_buf141["name"]),
                    str(_buf141["password"]), "any", "default",
                    str(_buf141["template_name"]), tg_id)
            except (ValueError, MikroTikClientError) as e:
                await update.message.reply_text(
                    f"⚠️ ساخت سکرت PPP انجام نشد: {e}",
                    reply_markup=back_only("adm:userssplit"))
                return True
            _txt141 = ("✅ سکرت PPP ساخته شد!\n\n"
                       f"👤 نام: <code>{_html.escape(str(_res141['name']))}</code>\n"
                       f"🔑 رمز: <code>{_html.escape(str(_res141['password']))}</code>\n"
                       f"🔐 سرویس: {_html.escape(str(_res141['service']))}\n"
                       f"📋 پروفایل: {_html.escape(str(_res141['profile']))} "
                       f"(از قالب «{_html.escape(str(_res141.get('template') or ''))}»)\n"
                       f"🖥 سرور: {_html.escape(str(_res141['server_name']))}")
            await update.message.reply_text(
                _txt141, reply_markup=back_only("adm:userssplit"),
                parse_mode="HTML")
            return True
        set_state(context, "adm_ppp_secret", buf=_buf141)
        _svc_rows141 = [
            [("any — همه سرویس‌ها", "adm:pppsvc:any")],
            [("ovpn", "adm:pppsvc:ovpn")],
            [("pppoe", "adm:pppsvc:pppoe")],
            [("l2tp", "adm:pppsvc:l2tp")],
            [("pptp", "adm:pppsvc:pptp")],
            [("sstp", "adm:pppsvc:sstp")],
        ]
        await update.message.reply_text(
            f"🔐 سکرت «{_buf141['name']}» ساخته می‌شود.\nسرویس PPP را انتخاب کنید:",
            reply_markup=menu(_svc_rows141, "adm:userssplit"))
        return True

    if kind == "adm_new_user":
        _buf136 = dict(state.get("buf") or {})
        clear_state(context)
        if not _is_super_admin(tg_id):
            await update.message.reply_text(
                "⛔ ساخت کاربر جدید فقط برای مدیر اصلی است.",
                reply_markup=back_only("adm:userssplit"))
            return True
        _raw136 = str(text or "").strip()
        _owner_tg136 = None
        if _raw136 not in ("-", "بدون مالک", "بدونمالک", "none", "None"):
            _digits136 = "".join(ch for ch in _raw136 if ch.isdigit())
            if not _digits136:
                await update.message.reply_text(
                    "⚠️ شناسه تلگرام باید عدد باشد یا برای بدون مالک «-» بفرستید.",
                    reply_markup=back_only("adm:userssplit"))
                return True
            _owner_tg136 = int(_digits136)
        _pid136, _sid136 = _buf136.get("product_id"), _buf136.get("server_id")
        if not _pid136 or not _sid136:
            await update.message.reply_text(
                "⚠️ اطلاعات ساخت کاربر کامل نیست؛ از «ساخت کاربر جدید» دوباره شروع کنید.",
                reply_markup=back_only("adm:userssplit"))
            return True
        await update.message.reply_text(
            "🔄 در حال ساخت کاربر روی MikroTik… لطفاً صبر کنید.",
            reply_markup=back_only("adm:userssplit"))
        try:
            _res136 = await asyncio.to_thread(
                create_account_for_admin, int(_pid136), int(_sid136), _owner_tg136, tg_id)
        except (ValueError, MikroTikClientError) as e:
            await update.message.reply_text(
                f"⚠️ ساخت کاربر انجام نشد: {e}",
                reply_markup=back_only("adm:userssplit"))
            return True
        _txt136 = ("✅ کاربر جدید ساخته شد!\n\n"
                   f"👤 نام کاربری: <code>{_html.escape(str(_res136['username']))}</code>\n"
                   f"🔑 رمز: <code>{_html.escape(str(_res136['password']))}</code>\n"
                   f"📦 محصول: {_html.escape(str(_res136.get('product') or ''))}\n"
                   f"🖥 سرور: {_html.escape(str(_res136.get('server_name') or ''))}\n"
                   f"⏱ انقضا: {fmt_dt(_res136.get('expires_at'), False)}\n"
                   + (f"👤 مالک (تلگرام): {_owner_tg136}" if _owner_tg136 else "👤 مالک: بدون مالک (قابل Claim)"))
        await update.message.reply_text(
            _txt136,
            reply_markup=menu(
                [[("📄 دریافت کانفیگ", f"adm:accfg:{_res136['account_id']}"),
                  ("👤 صفحه اکانت", f"adm:acc:{_res136['account_id']}")]],
                "adm:userssplit"),
            parse_mode="HTML")
        return True

    if kind in ("adm_sync_rate_gb", "adm_sync_rate_month"):
        _is_gb137 = (kind == "adm_sync_rate_gb")
        clear_state(context)
        if not _is_super_admin(tg_id):
            await update.message.reply_text(
                "⛔ تغییر نرخ‌های فرمول قیمت فقط برای مدیر اصلی است.",
                reply_markup=back_only("adm:prodsync"))
            return True
        _label137 = "قیمت هر گیگ" if _is_gb137 else "هزینه ماهانه سرور"
        try:
            _v137 = _num(text, _label137)
        except ValueError as e:
            await update.message.reply_text(
                f"⚠️ {e}", reply_markup=back_only("adm:prodsync"))
            return True
        if _v137 < 0 or _v137 > 100000000:
            await update.message.reply_text(
                "⚠️ مبلغ باید بین ۰ تا ۱۰۰٬۰۰۰٬۰۰۰ تومان باشد.",
                reply_markup=back_only("adm:prodsync"))
            return True
        _per137, _mon137 = admin_service.set_um_profile_rates(
            per_gb_toman=_v137 if _is_gb137 else None,
            monthly_toman=None if _is_gb137 else _v137)
        _formula_n140 = sum(
            1 for _p140 in admin_service.list_products()
            if admin_service.is_formula_product(_p140))
        await update.message.reply_text(
            f"✅ نرخ ذخیره شد.\n💰 قیمت هر گیگ: {int(_per137):,} تومان\n"
            f"🗓 هزینه ماهانه سرور: {int(_mon137):,} تومان\n"
            f"🔄 همه محصولات فرمولی ({_formula_n140} محصول) با نرخ جدید به‌روز شدند.",
            reply_markup=back_only("adm:prodsync"))
        return True

    if kind == "adm_search_user":
        clear_state(context)
        _scope = _support_scope_id(tg_id)
        results = admin_service.search_users(text, support_admin_id=_scope)
        # اکانت‌های ایمپورت‌شده از MikroTik بدون مالک: فقط مدیر اصلی (بدون محدوده پشتیبان)
        unclaimed = (admin_service.search_unclaimed_accounts(text)
                     if _scope is None else [])
        if not results and not unclaimed:
            # به‌جای بن‌بست، لیست کاربران اخیر را برای انتخاب نشان بده
            recent = admin_service.list_users(1, 10, _scope)["items"]

            def _lbl(u):
                _nm = ((u["first_name"] or "") + (f" {u['last_name']}" if u["last_name"] else "")).strip() or "—"
                _un = f"@{u['username']}" if u["username"] else "بدون آیدی"
                return (f"👤 {_nm} ({_un}) — #{u['telegram_id']}", f"adm:user:{u['id']}")

            await update.message.reply_text(
                "⚠️ با این عبارت نتیجه‌ای پیدا نشد. بخشی از نام/نام کاربری/شماره/کامنت را بزنید "
                "یا از لیست زیر کاربر را انتخاب کنید:",
                reply_markup=list_keyboard([_lbl(u) for u in recent], "adm:users"))
            return True
        items = [(f"👤 {r['first_name'] or ''} {r['last_name'] or ''} "
                  f"(@{r['username'] or '—'} #{r['telegram_id']})"
                  + (f" ☎{r['phone_number']}" if r.get("phone_number") else ""),
                  f"adm:user:{r['id']}") for r in results]
        items += [(f"🔑 {a['username']} — ایمپورت MikroTik (بدون مالک) — {a['server_name']}",
                   f"adm:acc:{a['id']}") for a in unclaimed]
        await update.message.reply_text(f"👥 نتایج جستجو ({len(items)} مورد):",
                                        reply_markup=list_keyboard(items, "adm:users"))
        return True

    if kind == "adm_set_search":
        clear_state(context)
        _results = _search_settings(tg_id, text)
        if _results:
            _items = list(_results) + [("🔍 جستجوی دوباره", "adm:setsearch")]
            await update.message.reply_text(
                f"🔍 نتایج جستجوی تنظیمات برای «{text.strip()[:60]}» ({len(_results)} مورد):",
                reply_markup=list_keyboard(_items, "admin", cols=2))
        else:
            await update.message.reply_text(
                f"🔍 نتیجه‌ای برای «{text.strip()[:60]}» در تنظیمات پیدا نشد.\n"
                "کلمه دیگری امتحان کنید؛ مثلاً: بکاپ، کارت، معرفی، تست، کانال، تعمیرات، "
                "آپدیت، سرور، گواهی، پیام همگانی.",
                reply_markup=list_keyboard([("🔍 جستجوی دوباره", "adm:setsearch")],
                                           "admin", cols=2))
        return True

    if kind == "adm_user_ref_search":
        _uid161 = int(state.get("user_id") or 0)
        if not _can_manage_user(tg_id, _uid161):
            await update.message.reply_text(
                "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                reply_markup=back_only("adm:users"))
            return True
        clear_state(context)
        from app.services import referral as _refsvc161
        _res161 = _refsvc161.search_all_users_for_ref(text, exclude_user_id=_uid161)
        _rows161 = _ref_pick_rows164(_uid161, _res161)
        if not _rows161:
            await update.message.reply_text(
                "⚠️ کاربری با این مشخصات یافت نشد.",
                reply_markup=back_only(f"adm:user:{_uid161}"))
            return True
        await update.message.reply_text(
            "🔍 معرف را از لیست زیر انتخاب کنید:",
            reply_markup=menu(_rows161, f"adm:user:{_uid161}"))
        return True

    if kind == "adm_user_referrer":
        _uid159 = int(state.get("user_id") or 0)
        if not _can_manage_user(tg_id, _uid159):
            await update.message.reply_text(
                "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                reply_markup=back_only("adm:users"))
            return True
        clear_state(context)
        from app.services import referral as _refsvc159
        _txt159 = text.strip()
        if _txt159 == "-":
            _ok159, _msg159 = _refsvc159.admin_set_referrer(_uid159, None, tg_id)
        else:
            _refu159 = _refsvc159.find_user_for_admin_ref(
                _txt159, exclude_user_id=_uid159)
            if not _refu159:
                # جستجو بین همه کاربران یکجا: ربات + میکروتیک (نسخه 1.3.164)
                _res160 = _refsvc159.search_all_users_for_ref(
                    _txt159, exclude_user_id=_uid159)
                _rows160 = _ref_pick_rows164(_uid159, _res160)
                if _rows160:
                    await update.message.reply_text(
                        "🔍 معرف را از لیست زیر انتخاب کنید:",
                        reply_markup=menu(_rows160, f"adm:user:{_uid159}"))
                    return True
                await update.message.reply_text(
                    "⚠️ کاربری با این آیدی/نام‌کاربری/شماره موبایل یافت نشد.",
                    reply_markup=back_only(f"adm:user:{_uid159}"))
                return True
            _ok159, _msg159 = _refsvc159.admin_set_referrer(_uid159, _refu159.id, tg_id)
        await update.message.reply_text(
            ("✅ " if _ok159 else "⚠️ ") + _msg159,
            reply_markup=back_only(f"adm:user:{_uid159}"))
        return True

    if kind == "adm_user_wallet1":
        try:
            new_bal = _num(text, "موجودی جدید") * 10
        except ValueError as e:
            await update.message.reply_text(
                f"⚠️ {e}",
                reply_markup=back_only(f"adm:user:{int(state['user_id'])}"))
            return True
        set_state(context, "adm_user_wallet2", user_id=state.get("user_id"),
                  new_balance=new_bal)
        await update.message.reply_text(
            "📝 دلیل اصلاح موجودی را ارسال کنید (در سند مالی ثبت می‌شود):",
            reply_markup=back_only(f"adm:user:{int(state['user_id'])}"))
        return True

    if kind == "adm_user_wallet2":
        clear_state(context)
        if not _can_manage_user(tg_id, int(state["user_id"])):
            await update.message.reply_text(
                "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                reply_markup=back_only("adm:users"))
            return True
        wallet_svc.adjust(int(state["user_id"]), int(state["new_balance"]), text, tg_id)
        await update.message.reply_text("✅ موجودی کیف پول با ثبت سند مالی اصلاح شد.",
                                        reply_markup=back_only(f"adm:user:{int(state['user_id'])}"))
        return True

    if kind == "adm_send_user":
        clear_state(context)
        card = admin_service.get_user_card(int(state["user_id"]), _support_scope_id(tg_id))
        if not card:
            await update.message.reply_text(
                "⛔ کاربر یافت نشد یا متعلق به شما نیست.",
                reply_markup=back_only("adm:users"))
            return True
        if card:
            try:
                await context.bot.send_message(
                    chat_id=card["telegram_id"], text=text,
                    reply_markup=common.result_keyboard(card["telegram_id"], "main"))
                await update.message.reply_text("✅ پیام اختصاصی ارسال شد.",
                                                reply_markup=back_only("admin"))
            except Exception as e:  # noqa: BLE001
                await update.message.reply_text(f"⚠️ ارسال ناموفق بود: {e}",
                                                reply_markup=back_only("admin"))
        return True

    if kind == "adm_mkt_comment":
        clear_state(context)
        _back153 = str(state.get("back") or "adm:userssplit")
        if not _is_super_admin(tg_id):
            await update.message.reply_text(
                "⛔ ثبت کامنت کاربر میکروتیک فقط برای مدیر اصلی است.",
                reply_markup=back_only("admin"))
            return True
        _sid153 = int(state.get("server_id") or 0)
        _uname153 = str(state.get("username") or "")
        try:
            _r153 = await asyncio.to_thread(
                set_server_user_comment_for_admin, _sid153, _uname153, text)
        except (ValueError, MikroTikClientError) as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only(_back153))
            return True
        if _r153.get("source") == "mikrotik":
            _msg153 = (f"💬 روی MikroTik برای این کاربر کامنت بود و همان خوانده شد:\n"
                       f"{_r153.get('comment')}")
        elif _r153.get("pushed"):
            _where153 = ("در ربات هم ذخیره شد و روی MikroTik اضافه گردید"
                         if _r153.get("account_id") else "روی MikroTik اضافه گردید")
            _msg153 = f"✅ کامنت ثبت شد ({_where153}):\n{_r153.get('comment') or '— (پاک شد)'}"
        elif _r153.get("reachable"):
            _msg153 = (f"✅ کامنت ثبت شد:\n{_r153.get('comment') or '— (پاک شد)'}\n"
                       "⚠️ روی MikroTik نوشته نشد؛ در همگام‌سازی بعدی تلاش می‌شود.")
        else:
            _msg153 = (f"✅ کامنت در ربات ذخیره شد:\n{_r153.get('comment') or '— (پاک شد)'}\n"
                       "⚠️ سرور در دسترس نبود؛ اگر MikroTik کامنت نداشته باشد، در "
                       "همگام‌سازی بعدی روی آن اضافه می‌شود.")
        await update.message.reply_text(_msg153, reply_markup=back_only(_back153))
        return True

    if kind == "adm_acc_comment":
        clear_state(context)
        acc_id = int(state["acc_id"])
        if not _can_manage_account(tg_id, acc_id):
            await update.message.reply_text(
                "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                reply_markup=back_only("adm:users"))
            return True
        try:
            _r151 = await asyncio.to_thread(set_account_comment_for_admin, acc_id, text)
        except (ValueError, MikroTikClientError) as e:
            await update.message.reply_text(f"⚠️ {e}",
                                            reply_markup=back_only(f"adm:acc:{acc_id}"))
            return True
        if _r151.get("source") == "mikrotik":
            _msg151 = (f"💬 روی MikroTik برای این کاربر کامنت بود و همان خوانده شد:\n"
                       f"{_r151.get('comment')}\nدر ربات هم ذخیره گردید.")
        elif _r151.get("pushed"):
            _msg151 = (f"✅ کامنت در ربات ذخیره و روی MikroTik هم اضافه شد:\n"
                       f"{_r151.get('comment')}")
        elif _r151.get("reachable"):
            _msg151 = (f"✅ کامنت در ربات ذخیره شد:\n{_r151.get('comment') or '— (پاک شد)'}\n"
                       "⚠️ روی MikroTik نوشته نشد؛ در همگام‌سازی بعدی تلاش می‌شود.")
        else:
            _msg151 = (f"✅ کامنت در ربات ذخیره شد:\n{_r151.get('comment') or '— (پاک شد)'}\n"
                       "⚠️ سرور در دسترس نبود؛ اگر MikroTik کامنت نداشته باشد، در "
                       "همگام‌سازی بعدی روی آن اضافه می‌شود.")
        await update.message.reply_text(_msg151, reply_markup=back_only(f"adm:acc:{acc_id}"))
        return True

    if kind == "adm_acc_concurrent":
        clear_state(context)
        acc_id = int(state["acc_id"])
        if not _can_manage_account(tg_id, acc_id):
            await update.message.reply_text(
                "⛔ اکانت یافت نشد یا متعلق به شما نیست.",
                reply_markup=back_only("adm:users"))
            return True
        try:
            n = _num(text, "تعداد اتصال همزمان")
            r = await asyncio.to_thread(set_account_concurrent, acc_id, n, tg_id)
        except (ValueError, MikroTikClientError) as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only(f"adm:acc:{acc_id}"))
            return True
        await update.message.reply_text(
            f"✅ اتصال همزمان اکانت {r['username']} روی {r['concurrent_limit']} تنظیم شد "
            "و در MikroTik/User Manager اعمال گردید.",
            reply_markup=back_only(f"adm:acc:{acc_id}"))
        return True

    if kind == "adm_prod_edit":
        clear_state(context)
        _pid147 = int(state["pid"])
        ok, msg = admin_service.update_product_field(
            _pid147, state["field"], text)
        if ok and state.get("field") == "volume_gb":
            # حجم محصول منبع حقیقت است: همان لحظه روی MikroTik هم اعمال می‌شود (نسخه 1.3.147)
            try:
                _p147 = admin_service.get_product(_pid147)
                _bound147 = (str(getattr(_p147, "um_profile_name", None) or "").strip()
                             if _p147 else "")
                if _p147 and _bound147:
                    _sids147 = [int(x) for x in (_p147.server_ids or [])] or [
                        int(s.id) for s in admin_service.list_servers() if s.is_active]
                    _done147 = False
                    for _sid147 in _sids147:
                        await asyncio.to_thread(
                            um.ensure_profile_volume, _sid147, _bound147,
                            int(_p147.volume_bytes or 0))
                        _done147 = True
                    if _done147:
                        msg += "\n📦 حجم جدید روی MikroTik هم اعمال شد."
            except Exception:  # noqa: BLE001 — ویرایش محصول ذخیره شده؛ اصلاح MikroTik در job دوره‌ای هم می‌آید
                pass
        await update.message.reply_text(("✅ " if ok else "⚠️ ") + msg,
                                        reply_markup=back_only(f"adm:prod:{_pid147}"))
        return True

    if kind == "adm_prod_bulk_price":
        try:
            _delta_bulk = admin_service.parse_price_delta(text)
        except ValueError as e:
            await update.message.reply_text(
                f"⚠️ {e}\nمبلغ درست را بفرستید یا با بازگشت انصراف دهید.",
                reply_markup=back_only("adm:products"))
            return True
        clear_state(context)
        _n_bulk = len(admin_service.list_products())
        _amt_bulk = f"+{rial(_delta_bulk)}" if _delta_bulk > 0 else f"-{rial(-_delta_bulk)}"
        _verb_bulk = "افزایش" if _delta_bulk > 0 else "کاهش"
        await update.message.reply_text(
            "💰 تغییر دسته‌جمعی قیمت همه محصولات\n\n"
            f"مبلغ {_verb_bulk}: {_amt_bulk}\n"
            f"روی همه {_n_bulk} محصول (فعال و غیرفعال) اعمال می‌شود.\n"
            "قیمت هیچ محصولی کمتر از صفر نمی‌شود.\n\nمطمئن هستید؟",
            reply_markup=menu(
                [[(f"✅ بله، {_verb_bulk} بده", f"adm:prodpricebulkdo:{_delta_bulk}")],
                 [("❌ انصراف", "adm:products")]],
                "adm:products"))
        return True

    if kind == "adm_prod_new_profile":
        clear_state(context)
        _buf143 = dict(state.get("buf") or {})
        try:
            p = _create_product_from_new_buf(_buf143, text.strip())
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only("adm:products"))
            return True
        _built143 = await _ensure_created_product_profile(p, _buf143)
        _txt143 = _product_new_success_text(p)
        if p.um_profile_name and not _built143:
            _txt143 += "\n⚠️ ساخت پروفایل روی MikroTik انجام نشد؛ هنگام اولین فروش خودکار ساخته می‌شود."
        await update.message.reply_text(
            _txt143,
            reply_markup=back_only(f"adm:prod:{p.id}"))
        return True

    if kind == "adm_prod_new":
        # ماه و حجم فقط عدد صحیح مثبت قبول می‌شوند (نسخه 1.3.148)؛ مقدار
        # نامعتبر همان‌جا رد می‌شود و مرحله عوض نمی‌شود تا مدیر دوباره بفرستد.
        _step148 = int(state.get("step") or 0)
        if 0 <= _step148 < len(PROD_NEW_STEPS):
            _field148, _prompt148 = PROD_NEW_STEPS[_step148]
            try:
                if _field148 == "duration_months":
                    admin_service.duration_months_to_days(text, "مدت (ماه)")
                elif _field148 == "volume_gb":
                    admin_service.parse_positive_int(text, "حجم (گیگابایت)")
            except ValueError as _e148:
                await update.message.reply_text(
                    f"⚠️ {_e148}\n\n{_prompt148}",
                    reply_markup=back_only("adm:products"))
                return True
        buf = await _finish_step(update, context, PROD_NEW_STEPS, state, text, None)
        if buf is None:
            return True
        try:
            _prof144 = await _resolve_product_profile_for_new(buf)
            p = _create_product_from_new_buf(buf, _prof144 or buf.get("um_profile_name"))
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only("adm:products"))
            return True
        _built143 = await _ensure_created_product_profile(p, buf)
        _txt143 = _product_new_success_text(p)
        if p.um_profile_name and not _built143:
            _txt143 += "\n⚠️ ساخت پروفایل روی MikroTik انجام نشد؛ هنگام اولین فروش خودکار ساخته می‌شود."
        await update.message.reply_text(
            _txt143,
            reply_markup=back_only(f"adm:prod:{p.id}"))
        return True

    if kind == "adm_srv_edit":
        clear_state(context)
        ok, msg = admin_service.update_server_field(
            int(state["sid"]), state["field"], text)
        await update.message.reply_text(("✅ " if ok else "⚠️ ") + msg,
                                        reply_markup=back_only(f"adm:srv:{int(state['sid'])}"))
        return True

    if kind == "adm_srv_new":
        # مرحله SSL با دکمه شیشه‌ای انتخاب می‌شود؛ متن فقط به‌عنوان جایگزین پشتیبانی می‌شود
        if int(state.get("step") or 0) == 4:
            try:
                admin_service._parse_bool(text)  # noqa: SLF001
            except ValueError:
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ بله — اتصال امن (API-SSL)", callback_data="adm:srvsslnew:1"),
                    InlineKeyboardButton("❌ خیر — API معمولی", callback_data="adm:srvsslnew:0"),
                ]])
                await update.message.reply_text("🛡 لطفاً با دکمه‌ها انتخاب کنید:", reply_markup=kb)
                return True
        buf = await _finish_step(update, context, SRV_NEW_STEPS, state, text, None)
        if buf is None:
            return True
        try:
            use_ssl = admin_service._parse_bool(buf["use_ssl"])  # noqa: SLF001
            data = {
                "name": buf["name"], "host": buf["host"],
                "api_port": _num(buf["api_port"], "پورت API"),
                "api_ssl_port": _num(buf["api_ssl_port"], "پورت API-SSL"),
                "use_ssl": use_ssl, "username": buf["username"],
                "password": buf["password"],
                "location_id": None if buf["location_id"].strip() in ("-", "0")
                               else _num(buf["location_id"], "لوکیشن"),
            }
            s = admin_service.create_server(data)
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only("adm:servers"))
            return True
        await update.message.reply_text(
            f"✅ سرور «{s.name}» ثبت شد.\n🌐 {s.host}:{s.effective_port} "
            f"({'API-SSL' if s.use_ssl else 'API'})\nبرای تست اتصال از پنل سرورها اقدام کنید.",
            reply_markup=back_only(f"adm:srv:{s.id}"))
        return True

    if kind == "adm_seller_new":
        steps = [("telegram_id", ""), ("full_name", "🏪 نام و نام خانوادگی نماینده را ارسال کنید:"),
                 ("commission_rate", "📊 نرخ پورسانت (درصد) را ارسال کنید:")]
        buf = await _finish_step(update, context, steps, state, text, None)
        if buf is None:
            return True
        try:
            s = admin_service.create_seller({
                "telegram_id": _num(buf["telegram_id"], "شناسه تلگرام"),
                "full_name": buf["full_name"],
                "commission_rate": _float(buf["commission_rate"], "پورسانت")})
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only("adm:sellers"))
            return True
        # لینک دعوت اختصاصی نماینده ساخته و برای خودش هم ارسال می‌شود (نسخه 1.3.104)
        _seller_link = ""
        try:
            _me = await context.bot.get_me()
            _seller_link = f"https://t.me/{_me.username}?start=ref_{s.telegram_id}"
        except Exception:  # noqa: BLE001
            _seller_link = ""
        if _seller_link:
            try:
                await context.bot.send_message(
                    chat_id=s.telegram_id,
                    text="🏪 شما به‌عنوان نماینده فروش در ربات ثبت شدید!\n\n"
                         "🔗 لینک دعوت اختصاصی شما (برای کپی، روی لینک ضربه بزنید):\n"
                         f"<code>{_seller_link}</code>\n\n"
                         "هر کاربری که با این لینک وارد ربات شود مشتری شما حساب می‌شود و "
                         "خریدها و رسیدهایش در پنل نمایندگی شما ثبت می‌گردد؛ رسیدهای او را "
                         "می‌توانید خودتان از پنل نمایندگی تأیید کنید.\n"
                         "لینک و آمار مشتریانتان هر وقت در پنل نمایندگی، دکمه «🔗 لینک دعوت من» است.",
                    parse_mode="HTML",
                    reply_markup=common.result_keyboard(s.telegram_id, "main"))
            except Exception:  # noqa: BLE001
                pass
        await update.message.reply_text(
            f"✅ نماینده «{s.full_name}» ثبت شد."
            + (f"\n🔗 لینک دعوت او:\n{_seller_link}\nلینک برای خود نماینده هم ارسال شد."
               if _seller_link else ""),
            reply_markup=back_only("adm:sellers"))
        return True

    if kind == "adm_seller_rate":
        clear_state(context)
        ok, msg = admin_service.update_seller_rate(int(state["sid"]), text)
        await update.message.reply_text(("✅ " if ok else "⚠️ ") + msg,
                                        reply_markup=back_only("adm:sellers"))
        return True

    if kind == "adm_coupon_new":
        steps = [("code", ""), ("percent", "🎟 درصد تخفیف را ارسال کنید:"),
                 ("max_uses", "🔢 سقف تعداد مصرف را ارسال کنید (0=نامحدود):")]
        buf = await _finish_step(update, context, steps, state, text, None)
        if buf is None:
            return True
        try:
            c = admin_service.create_coupon(buf["code"],
                                            _float(buf["percent"], "درصد تخفیف"),
                                            _num(buf["max_uses"], "سقف مصرف"))
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only("adm:coupons"))
            return True
        await update.message.reply_text(f"✅ کد تخفیف «{c.code}» ساخته شد.",
                                        reply_markup=back_only("adm:coupons"))
        return True

    if kind == "adm_ticket_reply":
        clear_state(context)
        tid = int(state["ticket_id"])
        t = admin_service.get_ticket(tid, _support_scope_id(tg_id))
        if not t:
            await update.message.reply_text(
                "⛔ تیکت یافت نشد یا متعلق به شما نیست.",
                reply_markup=back_only("adm:tickets"))
            return True
        admin_service.add_ticket_message(tid, "admin", text, tg_id)
        t = admin_service.get_ticket(tid)
        if t and t.get("user_tg"):
            try:
                await context.bot.send_message(
                    chat_id=t["user_tg"],
                    text=f"🎫 پاسخ پشتیبانی برای تیکت {t['tracking_no']}:\n{text}",
                    reply_markup=common.result_keyboard(t["user_tg"], f"myticket:{tid}"))
            except Exception:  # noqa: BLE001
                pass
        await update.message.reply_text("✅ پاسخ شما به تیکت ارسال شد.",
                                        reply_markup=back_only("adm:tickets"))
        return True

    if kind == "adm_tut_new":
        step = int(state.get("step") or 0)
        buf = dict(state.get("buf") or {})
        os_type = state.get("os") or "android"
        if step == 0:
            buf["text"] = text
            set_state(context, "adm_tut_new", os=os_type, step=1, buf=buf)
            await update.message.reply_text(
                "🎬 حالا ویدئوی آموزشی را همینجا ارسال کنید (به‌صورت Video یا فایل ویدئو).\n"
                "برای آموزش متنی، «-» بفرستید:",
                reply_markup=back_only(f"adm:tut:{os_type}"))
            return True
        if step == 1:
            if text.strip() == "-":
                buf["media_type"] = "text"
                buf["file_id"] = None
                set_state(context, "adm_tut_new", os=os_type, step=2, buf=buf)
                await update.message.reply_text(
                    "⬇️ لینک دانلود نرم‌افزار را ارسال کنید («-» یعنی بدون لینک):",
                    reply_markup=back_only(f"adm:tut:{os_type}"))
                return True
            await update.message.reply_text(
                "🎬 برای افزودن ویدئو، فایل ویدئو را ارسال کنید؛ "
                "برای آموزش متنی «-» بفرستید:",
                reply_markup=back_only(f"adm:tut:{os_type}"))
            return True
        # step == 2: لینک دانلود
        clear_state(context)
        url = text.strip()
        _body = buf.get("text", "") or ""
        _title = buf.get("title") or ""
        if not _title:
            # مرحله عنوان حذف شده است؛ عنوانِ ذخیره‌شده برای شناسایی آموزش در پنل
            # مدیریت از خط اول متن ساخته می‌شود (روی دکمه کاربر هیچ‌وقت توضیح نمی‌آید)
            _lines = [_ln.strip() for _ln in _body.splitlines() if _ln.strip()]
            _title = (_lines[0][:80] if _lines else "آموزش")
        admin_service.create_tutorial(
            os_type, _title, _body,
            None if url in ("-", "") else url,
            media_type=buf.get("media_type") or "text",
            file_id=buf.get("file_id"))
        await update.message.reply_text(
            "✅ آموزش ثبت شد.", reply_markup=back_only(f"adm:tut:{os_type}"))
        return True

    if kind == "adm_btn_edit":
        _btn_cur125b = _button_values(int(state["bid"]))
        _sort_line125 = (_cur_line("ترتیب نمایش", _btn_cur125b[1])
                         if _btn_cur125b[1] is not None else "")
        steps = [("label", ""), ("sort", _sort_line125 + "🔢 عدد ترتیب نمایش را ارسال کنید:")]
        buf = await _finish_step(update, context, steps, state, text, None)
        if buf is None:
            return True
        try:
            admin_service.update_button(int(state["bid"]), label=buf["label"],
                                        sort=_num(buf["sort"], "ترتیب"))
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only("admin"))
            return True
        await update.message.reply_text("✅ دکمه به‌روزرسانی شد.", reply_markup=back_only("admin"))
        return True

    if kind == "adm_text_edit":
        clear_state(context)
        _key = state["key"]
        if text.strip() == "-":
            admin_service.set_message_text(_key, "")
            await update.message.reply_text("🔹 متن به پیش‌فرض ربات برگشت.",
                                            reply_markup=back_only("adm:texts"))
            return True
        admin_service.set_message_text(_key, text)
        await update.message.reply_text("✅ متن ربات به‌روزرسانی شد.",
                                        reply_markup=back_only("adm:texts"))
        return True

    if kind == "adm_broadcast":
        clear_state(context)
        audience = state.get("audience") or "all"
        tg_ids = admin_service.audience_tg_ids(
            audience, support_admin_id=_support_scope_id(tg_id))
        nid = admin_service.create_notification({"kind": audience}, text, tg_id)
        sent = fail = 0
        for i, uid_tg in enumerate(tg_ids):
            try:
                await context.bot.send_message(
                    chat_id=uid_tg, text=text,
                    reply_markup=common.result_keyboard(uid_tg, "main"))
                sent += 1
            except Exception:  # noqa: BLE001
                fail += 1
            if i and i % 100 == 0:
                await asyncio.sleep(0.3)
        admin_service.finish_notification(nid, sent, fail)
        await update.message.reply_text(
            f"📣 پیام همگانی ارسال شد.\n✅ موفق: {sent}\n❌ ناموفق: {fail}",
            reply_markup=back_only("admin"))
        return True

    if kind == "adm_expense_new":
        steps = [("category", ""), ("amount", "💰 مبلغ هزینه (تومان) را ارسال کنید:"),
                 ("note", "📝 توضیح کوتاه را ارسال کنید («-» یعنی بدون توضیح):")]
        buf = await _finish_step(update, context, steps, state, text, None)
        if buf is None:
            return True
        try:
            admin_service.add_expense(buf["category"],
                                      _num(buf["amount"], "مبلغ هزینه") * 10,
                                      "" if buf["note"].strip() == "-" else buf["note"],
                                      tg_id)
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only("admin"))
            return True
        await update.message.reply_text("✅ هزینه ثبت شد.", reply_markup=back_only("admin"))
        return True

    if kind == "adm_backup_time":
        clear_state(context)
        try:
            _norm = admin_service.set_backup_time(text or "")
        except ValueError:
            await update.message.reply_text(
                "⚠️ ساعت معتبر نیست؛ مثلاً فقط 22 یا 8 یا به شکل 03:00 (به وقت ایران) بفرستید.",
                reply_markup=back_only("adm:backup"))
            return True
        try:
            _jq = getattr(getattr(context, "application", None), "job_queue", None)
            if _jq:
                schedule_daily_backup(_jq)
        except Exception:  # noqa: BLE001
            pass
        await update.message.reply_text(
            f"✅ ساعت بکاپ روزانه {_norm} (به وقت ایران) ذخیره شد.",
            reply_markup=back_only("adm:backup"))
        return True

    if kind == "adm_backup_channel":
        if await handle_backup_channel_forward(update, context, state):
            return True
        clear_state(context)
        _raw = (text or "").strip()
        if _raw == "-":
            admin_service.set_backup_channel_id("")
            await update.message.reply_text(
                "✅ کانال مقصد بکاپ حذف شد؛ بکاپ‌ها دیگر جایی ارسال نمی‌شوند.",
                reply_markup=back_only("adm:backup"))
            return True
        _dest, _err = None, None
        if _raw.startswith("@"):
            if re.fullmatch(r"@[A-Za-z0-9_]{5,32}", _raw):
                _dest = _raw
            else:
                _err = "نام عمومی کانال معتبر نیست (مثل @mybackupchannel)."
        elif re.search(r"t\.me/\+", _raw):
            _err = ("لینک دعوت (https://t.me/+...) مستقیم قابل استفاده نیست؛ "
                    "یک پیام از داخل کانال فوروارد کنید یا شناسه عددی کانال (-100...) بفرستید.")
        elif "t.me/" in _raw:
            _uname = _raw.split("t.me/", 1)[1].strip("/").split("/")[0].split("?")[0]
            if re.fullmatch(r"[A-Za-z0-9_]{5,32}", _uname or ""):
                _dest = "@" + _uname
            else:
                _err = "لینک کانال معتبر نیست."
        elif re.fullmatch(r"-\d+", _raw):
            _dest = _raw
        else:
            _err = "شناسه کانال باید عددی و با -100 شروع شود، یا @نام_عمومی_کانال باشد."
        if _err or not _dest:
            await update.message.reply_text(f"⚠️ {_err}", reply_markup=back_only("adm:backup"))
            return True
        if _dest.startswith("@"):
            try:
                _chat = await context.bot.get_chat(_dest)
                _cid = getattr(_chat, "id", None)
                if isinstance(_cid, int):
                    _dest = str(_cid)
            except Exception:  # noqa: BLE001 — نام عمومی خودش هم مقصد معتبر است
                pass
        admin_service.set_backup_channel_id(_dest)
        await update.message.reply_text(
            f"✅ کانال مقصد بکاپ ذخیره شد: {_dest}\nبکاپ‌ها فقط به همین کانال ارسال می‌شوند.",
            reply_markup=back_only("adm:backup"))
        return True

    if kind == "adm_test_profile":
        clear_state(context)
        _cfg = admin_service.update_test_config("um_profile_name", text.strip())
        _show = _cfg.um_profile_name or "— (ساخت خودکار ربات)"
        await update.message.reply_text(
            f"✅ پروفایل تست ذخیره شد: {_show}",
            reply_markup=back_only("adm:testcfg"))
        return True

    if kind in ("adm_test_hours", "adm_test_volume", "adm_test_max"):
        clear_state(context)
        _field = {"adm_test_hours": "duration_hours", "adm_test_volume": "volume_mb",
                  "adm_test_max": "max_per_user"}[kind]
        _label = {"duration_hours": "مدت تست (ساعت)", "volume_mb": "حجم تست (مگابایت)",
                  "max_per_user": "سقف استفاده هر کاربر"}[_field]
        try:
            _v = _num(text, _label)
            admin_service.update_test_config(_field, _v)
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only("adm:testcfg"))
            return True
        await update.message.reply_text(f"✅ {_label} ذخیره شد.",
                                        reply_markup=back_only("adm:testcfg"))
        return True

    if kind == "adm_my_card":
        clear_state(context)
        _field = state.get("field", "number")
        _val = text.strip()
        try:
            admin_service.set_own_card(tg_id, _field, "" if _val == "-" else _val)
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}", reply_markup=back_only("adm:mycard"))
            return True
        await update.message.reply_text(
            "✅ کارت پرداخت شما ذخیره شد. کاربرانی که پشتیبان فروششان شما هستید "
            "از حالا این کارت را می‌بینند و رسیدشان را خودتان بررسی می‌کنید.",
            reply_markup=back_only("adm:mycard"))
        return True

    if kind == "adm_set_card":
        clear_state(context)
        field = state["field"]
        if field in ("referral_reward_percent", "referral_discount_percent",
                     "renewal_cashback_percent"):
            _raw = common.en_digits(text).strip().replace(",", "").replace("٬", "").replace("٪", "").replace("%", "")
            try:
                _v = float(_raw)
                if not (0 <= _v <= 100):
                    raise ValueError
            except ValueError:
                await update.message.reply_text("⚠️ درصد باید عددی بین ۰ تا ۱۰۰ باشد.",
                                                reply_markup=back_only("adm:settings"))
                return True
            admin_service.set_setting(field, f"{_v:g}")
            await update.message.reply_text("✅ تنظیم معرف ذخیره شد و از خریدهای بعدی اعمال می‌شود.",
                                            reply_markup=back_only("adm:settings"))
        elif field == "referral_renewal_gift_every":
            try:
                _thr_v157 = admin_service.parse_positive_int(text, "عدد مجموع تمدید")
            except ValueError as e:
                await update.message.reply_text(f"⚠️ {e}",
                                                reply_markup=back_only("adm:settings"))
                return True
            admin_service.set_setting(field, str(_thr_v157))
            await update.message.reply_text(
                f"✅ ذخیره شد: به‌ازای هر {_thr_v157} مجموع تمدیدِ دعوت‌شده‌ها، هدیه یک ماه پلن ۳۰ گیگ رایگان در رزرو معرف فعال می‌شود.",
                reply_markup=back_only("adm:settings"))
        elif field == "channel_url":
            _v = text.strip()
            if _v == "-":
                admin_service.set_setting("channel_url", "")
                await update.message.reply_text("✅ دکمه کانال از صفحه ورود اول حذف شد.",
                                                reply_markup=back_only("adm:settings"))
                return True
            if _v.startswith("@"):
                _v = "https://t.me/" + _v[1:].strip()
            if not _v.startswith(("https://", "http://", "tg://")):
                await update.message.reply_text(
                    "⚠️ لینک معتبر نیست؛ لینک کامل کانال (https://t.me/...) یا @نام_کانال بفرستید.",
                    reply_markup=back_only("adm:settings"))
                return True
            admin_service.set_setting("channel_url", _v)
            await update.message.reply_text(
                "✅ لینک کانال ذخیره شد و دکمه عضویت در صفحه ورود اول کاربران نمایش داده می‌شود.",
                reply_markup=back_only("adm:settings"))
        elif field in ("card_number", "card_holder", "card_note"):
            admin_service.set_setting(field, text.strip())
            await update.message.reply_text(
                "✅ تنظیم ذخیره شد. توجه: اطلاعات کارت هنگام نمایش به کاربر از DB خوانده می‌شود؛ "
                "در صورت استفاده از .env فایل را هم به‌روز نگه دارید.",
                reply_markup=back_only("adm:settings"))
        return True

    return False
