"""ورودی اصلی ربات تلگرام — روتر بین هندلرهای کاربر و مدیر.

جریان‌ها:
- کاربر: خرید/تمدید (کیف پول و کارت‌به‌کارت)، شارژ کیف پول، اکانت تست،
  اکانت‌های من (کانفیگ/تعلیق/اضافی/انتقال سرور)، آموزش اتصال، تیکت، Claim، نماینده.
- مدیر: پنل کامل (محصول، سرور با پورت API/API-SSL، کاربر و اتصال همزمان،
  سفارش، رسید، نماینده، کوپن، تیکت، آموزش، متن/دکمه پویا، پیام همگانی،
  گزارش/Excel، مانیتورینگ، تعمیرات، بکاپ رمزنگاری‌شده، هزینه‌ها).

فراخوانی‌های MikroTik با asyncio.to_thread اجرا می‌شوند تا Event Loop بلاک نشود.
"""
from __future__ import annotations
import asyncio
import logging

from sqlalchemy import func, select
from telegram import Update
from telegram.error import Conflict
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, ExtBot,
    MessageHandler, filters,
)

from app.config import settings
from app.version import APP_VERSION

logger = logging.getLogger(__name__)
from app.database import SessionLocal
from app.models import Admin, Commission, Order, PaymentReceipt, Product, Seller, User, UserAccount
from app.bot import admin_handlers, common, user_handlers
from app.bot.common import build_ovpn_config, get_or_create_user  # re-export (تست‌ها/سازگاری)
from app.bot.i18n import PAYMENT_RECEIPT_SENT
from app.services import admin_service
from app.services import referral as referral_svc
from app.scheduler.jobs import (BACKGROUND_JOBS_ENABLED, schedule_daily_backup,
                                  send_expiry_reminders, start_scheduler,
                                  volume_reserve_job)

__all__ = ["build_application", "build_ovpn_config", "get_or_create_user", "main"]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # هر بار ورود با /start یا /menu: شروع کاملاً تازه (بدون حالت/مرحله قبلی)
    context.user_data.clear()
    user = get_or_create_user(update)
    if user.status == "blocked":
        await update.message.reply_text("⛔ حساب کاربری شما مسدود است.",
                                        reply_markup=common.result_keyboard(user.telegram_id, "main"))
        return
    if common.is_admin(user.telegram_id):
        # مدیر همیشه مستقیم وارد پنل مدیریت می‌شود؛ ورود با /start سابقه چت
        # مدیر را هم پاک می‌کند (پیام /start و همه پیام‌های ردیابی‌شده قبلی).
        await common.delete_message_quietly(
            context.bot, user.telegram_id,
            getattr(update.message, "message_id", None))
        await common.clear_admin_chat_history(context.bot, user.telegram_id)
        await admin_handlers.show_admin_home_message(context.bot, user.telegram_id)
        return
    # ورود با لینک دعوت برای کاربر قدیمیِ بدون معرف: معرف از payload لینک ثبت می‌شود (نسخه 1.3.157)
    if not user.referrer_id:
        _args157 = (update.message and update.message.text
                    and update.message.text.split()) or []
        if len(_args157) > 1 and (_args157[1].startswith("ref_")
                                  or _args157[1].startswith("ref=")):
            try:
                if referral_svc.set_referrer_by_telegram_id(user.id, int(_args157[1][4:])):
                    user = get_or_create_user(update)
            except ValueError:
                pass
    # اولین ورود: اگر معرف ندارد و سؤال «معرف داری؟» هنوز پرسیده نشده، اول آن را نشان بده
    # (مدیران و کاربران دارای معرف از لینک دعوت، نیازی به پرسش ندارند)
    if (not common.is_admin(user.telegram_id) and referral_svc.referral_enabled()
            and not user.referrer_id and not user.referral_prompted):
        await user_handlers.show_referral_prompt(update, user.telegram_id)
        return
    if user.referrer_id and not user.referral_prompted:
        referral_svc.mark_prompted(user.id)
    await user_handlers.show_main(update, user.telegram_id)


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        await q.answer()
    except Exception:  # noqa: BLE001 — منقضی‌شدن callback نباید کلیک (مثل تأیید رسید) را خراب کند (نسخه 1.3.173)
        pass
    data = q.data or ""
    tg_id = q.from_user.id
    # «حالت نما» (نسخه 1.3.166): مدیر اصلی به‌جای کاربر/مدیر میانی عمل می‌کند؛
    # همه مسیرها با هویت مؤثرِ شخصِ تحت نما اجرا می‌شوند و user_data پاک نمی‌شود
    # (وگرنه حالت نما با «شروع مجدد» از بین می‌رفت).
    _pv = (context.user_data or {}).get("pv") or {}
    if _pv.get("tg"):
        if data == "pv:exit":
            context.user_data.pop("pv", None)
            try:
                common.clear_state(context)
            except Exception:  # noqa: BLE001
                pass
            await admin_handlers.handle_callback(update, context, "admin", tg_id)
            return
        _eff_pv = int(_pv["tg"])
        if _pv.get("kind") == "user":
            if (data == "main" or data == "usermain" or data == "admin"
                    or data == "adm:home" or data.startswith(("adm:", "receipt:"))):
                await user_handlers.handle_callback(update, context, "main", _eff_pv)
            else:
                await user_handlers.handle_callback(update, context, data, _eff_pv)
        else:  # نمای مدیر میانی
            if data == "admin" or data == "adm_receipts" or data.startswith(("adm:", "receipt:")):
                await admin_handlers.handle_callback(update, context, data, _eff_pv)
            elif data == "main":
                await admin_handlers.handle_callback(update, context, "admin", _eff_pv)
            elif data == "usermain":
                await user_handlers.handle_callback(update, context, "main", _eff_pv)
            else:
                await user_handlers.handle_callback(update, context, data, _eff_pv)
        return
    if data in ("main", "admin", "adm:home", "usermain"):
        # بازگشت به خانه = شروع تازه (پاک‌شدن هر مرحله ورودی متنی باقی‌مانده)
        context.user_data.clear()
        if common.is_admin(tg_id):
            # مدیر: اول سابقه چت پاک می‌شود، بعد دستور اجرا می‌شود
            # (پیام جاری پنل می‌ماند تا روی همان ویرایش شود)
            _keep = getattr(getattr(q, "message", None), "message_id", None)
            await common.clear_admin_chat_history(context.bot, tg_id, keep_message_id=_keep)
    if data == "admin" or data == "adm_receipts" or data.startswith(("adm:", "receipt:")):
        await admin_handlers.handle_callback(update, context, data, tg_id)
    elif data == "main" and common.is_admin(tg_id):
        # «شروع مجدد» برای مدیر = بازگشت به پنل مدیریت (مثل /start مدیر)
        await admin_handlers.handle_callback(update, context, "admin", tg_id)
    elif data == "usermain":
        # «بازگشت» از صفحه اصلی پنل مدیریت = منوی کاربری ربات (خرید/تست برای خود مدیر)
        await user_handlers.handle_callback(update, context, "main", tg_id)
    else:
        await user_handlers.handle_callback(update, context, data, tg_id)


async def _main_admin_home_shortcut(update: Update,
                                    context: ContextTypes.DEFAULT_TYPE) -> bool:
    """«شروع مجدد»/«پنل مدیریت» به‌صورت متن در هر مرحله‌ای (فقط مدیران):
    اول سابقه چت و مرحله جاری پاک می‌شود، بعد پنل مدیریت اجرا می‌گردد."""
    try:
        tg_id = int(getattr(getattr(update, "effective_user", None), "id", None))
    except Exception:  # noqa: BLE001
        return False
    if not common.is_admin(tg_id):
        return False
    _msg = getattr(update, "message", None)
    _text = (getattr(_msg, "text", "") or "").strip()
    if not (_text.endswith("شروع مجدد") or _text.endswith("پنل مدیریت")):
        return False
    context.user_data.clear()
    await common.delete_message_quietly(
        context.bot, tg_id, getattr(_msg, "message_id", None))
    await common.clear_admin_chat_history(context.bot, tg_id)
    await admin_handlers.show_admin_home_message(context.bot, tg_id)
    return True


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _pv_pre = (getattr(context, "user_data", None) or {}).get("pv") or {}
    if not _pv_pre.get("tg") and await _main_admin_home_shortcut(update, context):
        return
    state = common.get_state(context)
    if not state or not update.message or not update.message.text:
        return
    # ارقام فارسی/عربی در کل ربات (مدیر و کاربر) مثل ارقام انگلیسی پذیرفته می‌شوند (نسخه 1.3.160)
    text = common.en_digits(update.message.text)
    kind = state.get("kind") or ""
    # «حالت نما» (نسخه 1.3.166): پیام‌ها با هویت شخصِ تحت نما پردازش می‌شوند
    # (هویت مؤثر در ابتدای هندلرهای کاربر/مدیر اعمال می‌گردد).
    _pv = _pv_pre
    if _pv.get("tg"):
        if _pv.get("kind") == "mid" and kind.startswith("adm_"):
            try:
                await admin_handlers.handle_text(update, context, state, text)
            finally:
                _adm_tg = (getattr(getattr(update, "effective_user", None), "id", None)
                           or getattr(getattr(update, "effective_chat", None), "id", None))
                common.track_sent_message(_adm_tg, getattr(update.message, "message_id", None))
                await common.delete_message_quietly(
                    context.bot, _adm_tg, getattr(update.message, "message_id", None))
        else:
            await user_handlers.handle_text(update, context, state, text)
        return
    if kind.startswith("adm_"):
        try:
            await admin_handlers.handle_text(update, context, state, text)
        finally:
            # پیام ورودی مدیر در فلوهای پنل هم از سابقه چت پاک شود (تلاش بی‌صدا)
            _adm_tg = (getattr(getattr(update, "effective_user", None), "id", None)
                       or getattr(getattr(update, "effective_chat", None), "id", None))
            common.track_sent_message(_adm_tg, getattr(update.message, "message_id", None))
            await common.delete_message_quietly(
                context.bot, _adm_tg, getattr(update.message, "message_id", None))
    else:
        await user_handlers.handle_text(update, context, state, text)


async def receipt_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دریافت تصویر رسید کارت‌به‌کارت و اطلاع به مدیران."""
    _state = common.get_state(context)
    if _state and _state.get("kind") == "adm_backup_channel":
        await admin_handlers.handle_backup_channel_forward(update, context, _state)
        return
    if not update.message or not update.message.photo:
        return
    tg_id = update.message.from_user.id
    with SessionLocal() as db:
        user = db.scalar(common.stmt_user(tg_id))
        if not user:
            return
        order = db.query(Order).filter(
            Order.user_id == user.id, Order.status == "awaiting_receipt"
        ).order_by(Order.created_at.desc()).first()
        if not order:
            await update.message.reply_text(
                "⚠️ سفارش در انتظار رسیدی یافت نشد.",
                reply_markup=common.result_keyboard(tg_id, "main"))
            return
        db.add(PaymentReceipt(
            order_id=order.id, user_id=user.id,
            photo_file_id=update.message.photo[-1].file_id, status="pending"))
        order.status = "reviewing"
        # نماینده فروشنده این سفارش هم اعلان رسید می‌گیرد تا خودش تأیید کند (نسخه 1.3.103)
        _seller_row = db.get(Seller, order.seller_id) if order.seller_id else None
        seller_tg = _seller_row.telegram_id if _seller_row else None
        # نام محصول و مبلغ سفارش برای اعلان رسید به مدیر تا با رسید تطبیق دهد (نسخه 1.3.127)
        _prod_name = "شارژ کیف پول"
        if order.product_id:
            _pr = db.get(Product, order.product_id)
            _prod_name = _pr.name if _pr else "محصول"
        _amt = int(order.amount or 0)
        _wu = int((order.commission_snapshot or {}).get("wallet_used_amount") or 0)
        _buyer = f"@{user.username}" if user.username else (user.first_name or "")
        # مانده کیف پول خریدار بعد از کسر سهم کیف پول از سفارش (نسخه 1.3.156)
        from app.services.wallet import compute_balance as _compute_bal156
        _wbal156 = _compute_bal156(db, user.id)
        # جزئیات مالی کامل سفارش برای اعلان رسید مدیر (نسخه 1.3.165): مبلغ محصول،
        # تخفیف کد، کسر از کیف پول (یا عدم استفاده)، مبلغ کارت، مانده کیف پول و
        # واریزی‌های پس از تأیید — تا مدیر بدون حدس رسید را تأیید کند.
        _snap165 = dict(order.commission_snapshot or {})
        _orig165 = int(_snap165.get("original_price") or _amt)
        _coup165 = int(_snap165.get("discount") or 0)
        _coup_code165 = str(_snap165.get("coupon_code") or "")
        _refdisc165 = int(_snap165.get("referral_discount_amount") or 0)
        _comm165 = int(db.query(func.coalesce(func.sum(Commission.amount), 0)).filter(
            Commission.order_id == order.id,
            Commission.beneficiary_user_id.is_not(None),
            Commission.status == "pending").scalar() or 0)
        # کامنت اکانت تمدیدی در اعلان رسید به مدیر نشان داده می‌شود (نسخه 1.3.152)
        _acc_cmt152 = ""
        _acc_id152 = order.account_id
        if _acc_id152:
            _acc152 = db.get(UserAccount, _acc_id152)
            if _acc152:
                _acc_cmt152 = str(getattr(_acc152, "comment", "") or "")
        db.commit()
        order_id, user_id = order.id, user.id
    # اعلان بر اساس صاحب کارت پرداخت (نسخه 1.3.94): اگر پشتیبان فروش کارت
    # اختصاصی دارد، رسید برای او و مدیر اصلی می‌رود؛ اگر ندارد، واریز به کارت
    # مدیر اصلی انجام شده و اعلان فقط برای مدیر اصلی است. کاربر بدون
    # پشتیبان برای همه مدیران (فروش جدید) اعلان می‌شود.
    _support = admin_service.get_support_contact(user_id)
    _owners = admin_service.owner_admin_tg_ids()
    _pay_card = admin_service.payment_card_for_user(user_id)
    if _support and _pay_card.get("source") == "admin" and _pay_card.get("admin_telegram_id"):
        admin_ids = [int(_pay_card["admin_telegram_id"]), *_owners]
    elif _support:
        admin_ids = [*_owners]
    else:
        with SessionLocal() as db:
            admin_ids = [*_owners, *db.scalars(select(Admin.telegram_id).where(
                Admin.is_active.is_(True))).all()]
    if seller_tg:
        admin_ids = [seller_tg, *admin_ids]
    # کامنت اکانت از دیتابیس می‌آید (آخرین سینک روزانه ساعت ۲۴ با MikroTik، نسخه 1.3.179)؛
    # اعلان رسید دیگر برای کامنت به سرور وصل نمی‌شود.
    await update.message.reply_text(
        PAYMENT_RECEIPT_SENT + f"\nشماره سفارش: {order_id}",
        reply_markup=common.result_keyboard(tg_id, "main"))
    _fin165 = f"💰 جزئیات مالی سفارش:\n• مبلغ سفارش: {common.rial(_amt)}\n"
    if _coup165:
        _fin165 += (f"• مبلغ محصول قبل از کد تخفیف: {common.rial(_orig165)} — تخفیف کد"
                    f"{f' ({_coup_code165})' if _coup_code165 else ''}: {common.rial(_coup165)}\n")
    if _wu:
        _fin165 += (f"• کسر از کیف پول خریدار: {common.rial(_wu)}\n"
                    f"• مبلغ قابل پرداخت با کارت: {common.rial(_amt - _wu)}\n")
    else:
        _fin165 += ("• کسر از کیف پول خریدار: ۰ تومان — از کیف پول استفاده نشده است\n"
                    f"• مبلغ قابل پرداخت با کارت: {common.rial(_amt)}\n")
    _fin165 += f"• مانده کیف پول خریدار: {common.rial(_wbal156)}\n"
    if _refdisc165:
        _fin165 += (f"• پس از تأیید رسید: {common.rial(_refdisc165)} بابت بازگشت خرید با معرف "
                    "به کیف پول خریدار واریز می‌شود\n")
    if _comm165:
        _fin165 += (f"• پس از تأیید رسید: {common.rial(_comm165)} پورسانت معرف/پشتیبان "
                    "به کیف پولشان واریز می‌شود\n")
    for aid in dict.fromkeys(admin_ids):
        try:
            common.track_sent_message(aid, await context.bot.send_message(
                chat_id=aid,
                text=f"🧾 رسید جدید برای سفارش #{order_id} ثبت شد.\n"
                     f"📦 محصول: {_prod_name}\n"
                     + _fin165
                     + f"👤 خریدار: {_buyer}\n"
                     + (f"💬 کامنت اکانت: {_acc_cmt152}\n" if _acc_cmt152 else "")
                     + f"🧾 رسید را با محصول و مبلغ بالا تطبیق دهید و از پنل مدیریت بررسی کنید.",
                reply_markup=common.result_nav(
                    "admin", is_admin=True,
                    extra_rows=[[("🧾 مشاهده رسیدها", "adm_receipts")]])))
        except Exception:  # noqa: BLE001
            continue


async def media_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """مسیر فایل/ویدئوی ارسالی مدیر: آپلود .ovpn سرور/پیش‌فرض یا ویدئوی آموزش."""
    if not update.message:
        return
    state = common.get_state(context)
    kind = (state or {}).get("kind") or ""
    # آیدی پیام ورودی مدیر ردیابی می‌شود تا اگر حذف فوری آن ناموفق بود، در
    # پاک‌سازی بعدی سابقه چت (شروع مجدد/پنل مدیریت) حذف گردد (نسخه 1.3.101).
    _flow_cid = getattr(update.effective_chat, "id", None) or (
        update.effective_user.id if update.effective_user else None)
    if _flow_cid:
        common.track_sent_message(_flow_cid, getattr(update.message, "message_id", None))
    if kind in ("adm_backup_channel", "adm_srv_ovpn", "adm_default_ovpn", "adm_tut_new"):
        try:
            if kind == "adm_backup_channel":
                await admin_handlers.handle_backup_channel_forward(update, context, state)
            elif kind == "adm_tut_new":
                await admin_handlers.handle_media(update, context, state)
            else:
                await admin_handlers.handle_document(update, context, state)
        finally:
            # پیام ورودی مدیر در فلوهای پنل (ویدئوی آموزش، فایل کانفیگ و...) هم
            # مثل پیام‌های متنی حذف شود تا سابقه چت مدیر بالا نماند.
            await common.delete_message_quietly(
                context.bot, _flow_cid,
                getattr(update.message, "message_id", None))
        return
    # فایل .ovpn بدون اینکه مدیر اول دکمه آپلود را زده باشد: به‌جای سکوت، راهنمایی کن
    if update.message.document and update.effective_user and common.is_admin(update.effective_user.id):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🖥 آپلود برای یک سرور", callback_data="adm:servers"),
            InlineKeyboardButton("⚙️ پیش‌فرض همه سرورها", callback_data="adm:settings"),
        ]])
        await update.message.reply_text(
            "📎 برای ثبت فایل خام کانفیگ، اول از یکی از دکمه‌های زیر وارد شوید و بعد فایل را ارسال کنید "
            "(فایل بدون این مرحله ثبت نمی‌شود):",
            reply_markup=kb)


async def _error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    if isinstance(err, Conflict):
        logger.warning("Telegram Conflict: فقط یک نمونه ربات با این توکن اجرا شود.")
        return
    if err is not None:
        logger.error("Unhandled error", exc_info=(type(err), err, err.__traceback__))
    try:
        msg = update.effective_message if update else None
        if msg:
            tg_id = update.effective_user.id if update.effective_user else 0
            await msg.reply_text(
                "⚠️ خطایی رخ داد. اگر مشکل ادامه داشت، با پشتیبانی در تماس باشید.",
                reply_markup=common.result_keyboard(tg_id, "main") if tg_id else None)
    except Exception:  # noqa: BLE001
        pass


async def _reminder_callback(context: ContextTypes.DEFAULT_TYPE):
    await send_expiry_reminders(context.bot)


async def _volume_reserve_callback(context: ContextTypes.DEFAULT_TYPE):
    await volume_reserve_job(context.bot)


class _TrackingExtBot(ExtBot):
    """بات PTB که همه پیام‌های ارسالی را در چت مدیران برای پاک‌سازی سابقه ردیابی می‌کند.

    با این کار حتی پیام‌های مراحل متنی هم که با reply_text فرستاده می‌شوند و
    پیام‌های فایل/عکس/ویدئو شناخته می‌شوند تا «شروع مجدد»/«پنل مدیریت»/
    «/start» مدیر واقعاً کل سابقه چتش را پاک کند.
    """

    def _track(self, args, kwargs, result) -> None:
        try:
            _cid = kwargs.get("chat_id")
            if _cid is None and args:
                _cid = args[0]
            if _cid is None:
                return
            if isinstance(result, (list, tuple)):
                for _m in result:
                    common.track_sent_message(_cid, _m)
            else:
                common.track_sent_message(_cid, result)
        except Exception:  # noqa: BLE001 — ردیابی هرگز ارسال پیام را خراب نمی‌کند
            pass

    async def send_message(self, *args, **kwargs):
        _result = await super().send_message(
            *args, **kwargs,  # reply_markup فراخواننده دست‌نخورده پاس می‌شود
        )
        self._track(args, kwargs, _result)
        return _result

    async def send_document(self, *args, **kwargs):
        _result = await super().send_document(
            *args, **kwargs,  # reply_markup فراخواننده دست‌نخورده پاس می‌شود
        )
        self._track(args, kwargs, _result)
        return _result

    async def send_photo(self, *args, **kwargs):
        _result = await super().send_photo(
            *args, **kwargs,  # reply_markup فراخواننده دست‌نخورده پاس می‌شود
        )
        self._track(args, kwargs, _result)
        return _result

    async def send_video(self, *args, **kwargs):
        _result = await super().send_video(
            *args, **kwargs,  # reply_markup فراخواننده دست‌نخورده پاس می‌شود
        )
        self._track(args, kwargs, _result)
        return _result

    async def send_animation(self, *args, **kwargs):
        _result = await super().send_animation(
            *args, **kwargs,  # reply_markup فراخواننده دست‌نخورده پاس می‌شود
        )
        self._track(args, kwargs, _result)
        return _result

    async def send_audio(self, *args, **kwargs):
        _result = await super().send_audio(
            *args, **kwargs,  # reply_markup فراخواننده دست‌نخورده پاس می‌شود
        )
        self._track(args, kwargs, _result)
        return _result

    async def send_voice(self, *args, **kwargs):
        _result = await super().send_voice(
            *args, **kwargs,  # reply_markup فراخواننده دست‌نخورده پاس می‌شود
        )
        self._track(args, kwargs, _result)
        return _result

    async def send_media_group(self, *args, **kwargs):
        _result = await super().send_media_group(
            *args, **kwargs,  # reply_markup فراخواننده دست‌نخورده پاس می‌شود
        )
        self._track(args, kwargs, _result)
        return _result


async def _track_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ردیاب سراسری پیام‌های ورودی (گروه -۱، قبل از همه هندلرها).

    شناسه هر پیام ورودی در چت مدیر ثبت می‌شود تا «شروع مجدد»/«پنل مدیریت»/
    «/start» بتواند کل سابقه چت مدیر را پاک کند (نسخه 1.3.102). خودِ
    track_sent_message فقط چت مدیران را نگه می‌دارد و بقیه را رد می‌کند.
    """
    try:
        msg = getattr(update, "message", None)
        chat = getattr(update, "effective_chat", None)
        if msg is not None and chat is not None:
            common.track_sent_message(chat.id, msg.message_id)
    except Exception:  # noqa: BLE001 — ردیابی هرگز پردازش پیام را خراب نمی‌کند
        pass


def build_application() -> Application:
    app = Application.builder().bot(
        _TrackingExtBot(token=settings.telegram_bot_token)).build()
    app.add_handler(MessageHandler(filters.ALL, _track_incoming), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", start))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(filters.PHOTO, receipt_handler))
    app.add_handler(MessageHandler(
        filters.Document.ALL | filters.VIDEO | filters.ANIMATION | filters.VIDEO_NOTE, media_router))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.add_error_handler(_error_handler)
    if app.job_queue and BACKGROUND_JOBS_ENABLED:
        app.job_queue.run_repeating(_reminder_callback, interval=6 * 3600, first=60,
                                    name="expiry_reminders")
        app.job_queue.run_repeating(_volume_reserve_callback, interval=300, first=90,
                                    name="volume_reserve")
        # بکاپ روزانه: ساعت از تنظیمات پنل (به وقت ایران)؛ ارسال فایل فقط به کانال مقصد
        schedule_daily_backup(app.job_queue)
    # دیباگ ۱.۳.۱۸۱: با BACKGROUND_JOBS_ENABLED=False هیچ جاب پس‌زمینه‌ای (یادآوری
    # انقضا، رزرو حجمی، بکاپ روزانه و جاب‌های APScheduler) ثبت نمی‌شود و تنها
    # عملیات فعال ربات، رسیدگی تعاملی به پیام‌ها — به‌ویژه تأیید رسید و ساخت
    # کاربر روی MikroTik — است.
    return app


def main():
    if not settings.telegram_bot_token:
        print("⚠️ TELEGRAM_BOT_TOKEN تنظیم نشده است. ربات اجرا نمی‌شود.")
        return
    try:
        # نام‌های مدت/حجم قدیمی (مثل «30 روز - 20 گیگ») با فرم ماهانه یکدست می‌شوند (1.3.145)
        admin_service.normalize_product_names()
    except Exception:  # noqa: BLE001 — مهاجرت نام‌ها نباید جلوی استارت ربات را بگیرد
        pass
    app = build_application()
    start_scheduler(schedule_backup=app.job_queue is None)
    print(f"🤖 ربات در حال اجراست... (نسخه {APP_VERSION})")
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
