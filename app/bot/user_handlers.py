"""هندلرهای سمت کاربر ربات: خرید، تمدید، کیف پول، اکانت‌ها، تست، آموزش، تیکت، Claim."""
from __future__ import annotations
import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.config import settings
from app.database import SessionLocal
from app.models import (
    Commission, Coupon, MikroTikServer, Order, PaymentReceipt, Product, ServerLocation,
    TestAccountConfig, User, UserAccount, Admin, WalletTransaction,
)
from app.services import wallet as wallet_svc
from app.services import admin_service
from app.services.orders import (
    apply_wallet_deduction, create_order, create_wallet_charge_order, mark_paid,
    refund_wallet_deduction,
)
from app.services.provisioning import (
    activate_reserve_package, account_config_result, add_extra_account,
    create_identity_request,
    delete_extra_account, gen_account_username, get_pending_identity_request,
    provision_order, claim_account, claim_unclaimed_account,
)
from app.mikrotik import user_manager as um
from app.mikrotik.client import MikroTikClientError
from app.security.crypto import encrypt
from app.bot import common
from app.bot.common import (
    card_payment_lines, clear_state, config_text, ovpn_document_bytes, fmt_bytes, fmt_dt, gen_password,
    get_seller_row, get_setting_value, is_admin, is_maintenance,
    maintenance_text, result_keyboard, rial, safe_edit, set_state, stmt_user, toman,
    status_fa, user_id_by_tg,
)
from app.bot.i18n import (
    ACCOUNT_READY, BUY_TITLE, INSUFFICIENT_BALANCE, MY_ACCOUNTS_TITLE,
    PAYMENT_APPROVED, PAYMENT_RECEIPT_SENT, REFERRAL_TITLE, WALLET_TITLE,
)
from app.bot.keyboards import (back_only, list_keyboard, main_menu, menu,
                                 product_list, referral_prompt_keyboard, two_col)
from app.services import referral as referral_svc

TX_FA = {"credit": "واریز", "debit": "برداشت", "adjust": "اصلاح موجودی"}


def _pv_tg(context, tg_id):
    """هویت مؤثر در «حالت نما» (نسخه 1.3.166): اگر مدیر اصلی در نمای کاربر/
    مدیر میانی باشد، شناسه شخصِ تحت نما برمی‌گردد؛ وگرنه همان tg_id واقعی."""
    try:
        _pv = ((context.user_data or {}).get("pv") or {}) if context is not None else {}
    except Exception:  # noqa: BLE001
        _pv = {}
    return int(_pv["tg"]) if _pv.get("tg") else tg_id


async def _show_pv_user_home(update: Update, context, tg_id: int):
    """خانه «نمای کاربر» (نسخه 1.3.166): منوی کاربریِ شخصِ تحت نما + دکمه خروج.

    نمای کلی (با حساب خود مدیر): منوی ساده کاربر بدون دکمه‌های مدیریت/نمایندگی.
    نمای کاربر مشخص: همان منوی واقعی همان کاربر.
    """
    _pv = ((context.user_data or {}).get("pv") or {}) if context is not None else {}
    _banner = (_pv.get("banner")
               or "👁 حالت نما فعال است — اقدامات در این نما واقعی‌اند.")
    if _pv.get("generic"):
        _rows = [list(r) for r in main_menu(is_admin=False, is_seller=False).inline_keyboard]
        _rows.append([InlineKeyboardButton("🏠 شروع مجدد", callback_data="main")])
    else:
        _rows = [list(r) for r in common.build_main_keyboard(tg_id).inline_keyboard]
    _rows.append([InlineKeyboardButton(
        "⏹ خروج از حالت نما و بازگشت به پنل مدیریت", callback_data="pv:exit")])
    _kb = InlineKeyboardMarkup(_rows)
    if is_maintenance() and not is_admin(tg_id):
        text = f"{_banner}\n\n" + maintenance_text()
    else:
        with SessionLocal() as db:
            first = db.scalar(select(User.first_name).where(User.telegram_id == tg_id))
        text = f"{_banner}\n\n" + common.welcome_text(first)
        _summary = common.user_accounts_summary(tg_id)
        if _summary:
            text += f"\n\n{_summary}"
        text += f"\n\n📅 تاریخ امروز: {common.jalali_today_text()}"
    await safe_edit(update.callback_query, text, reply_markup=_kb)


# ---------------------------------------------------------------------------
# نمایش‌های پایه
# ---------------------------------------------------------------------------
async def show_main(update: Update, tg_id: int):
    kb = common.build_main_keyboard(tg_id)
    if is_maintenance() and not is_admin(tg_id):
        text = maintenance_text()
    else:
        with SessionLocal() as db:
            first = db.scalar(select(User.first_name).where(User.telegram_id == tg_id))
        text = common.welcome_text(first)
        _summary = common.user_accounts_summary(tg_id)
        if _summary:
            text = f"{text}\n\n{_summary}"
        text += f"\n\n📅 تاریخ امروز: {common.jalali_today_text()}"
    if update.callback_query:
        await safe_edit(update.callback_query, text, reply_markup=kb)
    elif update.message:
        common.track_sent_message(
            tg_id, await update.message.reply_text(text, reply_markup=kb))


async def show_referral_prompt(update: Update, tg_id: int):
    """پرسش «معرف داری؟» هنگام اولین ورود کاربر (بدون معرف ثبت‌شده)."""
    text = ("👋 خوش آمدید!\n\n"
            "🎁 آیا کسی شما را به این ربات معرفی کرده است؟\n"
            "اگر بله، دکمه «بله» را بزنید تا نام کاربری تلگرام یا شماره موبایل معرفتان را وارد کنید؛ "
            "معرف شما از هر خریدتان پاداش می‌گیرد و شما هم تخفیف می‌گیرید.")
    kb = referral_prompt_keyboard(referral_svc.channel_url() or None)
    if update.callback_query:
        await safe_edit(update.callback_query, text, reply_markup=kb)
    elif update.message:
        common.track_sent_message(
            tg_id, await update.message.reply_text(text, reply_markup=kb))


def _maint_blocked(update: Update, tg_id: int) -> bool:
    return is_maintenance() and not is_admin(tg_id)


async def _show_maintenance(update: Update):
    await safe_edit(update.callback_query, maintenance_text(), reply_markup=back_only("main"))


async def _notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    with SessionLocal() as db:
        ids = list(settings.super_admin_ids)
        ids += list(db.scalars(select(Admin.telegram_id).where(
            Admin.is_active.is_(True))).all())
    for tg in dict.fromkeys(ids):
        try:
            common.track_sent_message(tg, await context.bot.send_message(
                chat_id=tg, text=text, reply_markup=result_keyboard(tg, "admin")))
        except Exception:  # noqa: BLE001
            continue


async def _notify_ticket_recipients(context: ContextTypes.DEFAULT_TYPE,
                                    ticket_id: int, text: str) -> None:
    """اعلان تیکت فقط به مسئول آن: پشتیبان فروش، یا مدیر اصلی پس از ارجاع."""
    for tg in admin_service.ticket_recipient_tg_ids(ticket_id):
        try:
            common.track_sent_message(tg, await context.bot.send_message(
                chat_id=tg, text=text, reply_markup=result_keyboard(tg, "admin")))
        except Exception:  # noqa: BLE001
            continue


def _admin_scope_id(tg_id: int) -> Optional[int]:
    """None برای مدیر اصلی (دسترسی همه)؛ شناسه داخلی مدیر عادی برای محدودسازی."""
    if tg_id in (settings.super_admin_ids or []):
        return None
    with SessionLocal() as db:
        a = db.scalar(select(Admin).where(
            Admin.telegram_id == tg_id, Admin.is_active.is_(True)))
        if a and a.is_super:
            return None
        return a.id if a else -1


# ---------------------------------------------------------------------------
# خرید سرویس
# ---------------------------------------------------------------------------
async def _show_products(update: Update):
    with SessionLocal() as db:
        products = db.query(Product).filter(
            Product.is_active.is_(True), Product.is_hidden.is_(False)
        ).order_by(Product.sort).all()
        db.expunge_all()
    products = admin_service.user_visible_products(products)
    if not products:
        await safe_edit(update.callback_query, "⚠️ در حال حاضر بسته‌ای برای فروش فعال نیست.",
                        reply_markup=back_only("main"))
        return
    await safe_edit(update.callback_query, BUY_TITLE, reply_markup=product_list(products))


async def _show_servers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pid = context.user_data.get("buy_pid")
    with SessionLocal() as db:
        loc_names = dict(db.execute(select(ServerLocation.id, ServerLocation.name)).all())
        product = db.get(Product, pid) if pid else None
        q = select(MikroTikServer).where(MikroTikServer.is_active.is_(True))
        allowed = getattr(product, "server_ids", None) if product else None
        if allowed:
            q = q.where(MikroTikServer.id.in_([int(x) for x in allowed]))
        servers = db.scalars(q).all()
        rows = [[(f"{s.name} ({loc_names.get(s.location_id, '—')})", f"server:{s.id}")]
                for s in servers]
    if not rows:
        await safe_edit(update.callback_query,
                        "⚠️ در حال حاضر سرور فعالی برای فروش تنظیم نشده است.",
                        reply_markup=back_only("main"))
        return
    await safe_edit(update.callback_query, "📡 لوکیشن / سرور مورد نظر را انتخاب کنید:",
                    reply_markup=menu(rows, "buy"))


async def _show_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE, tg_id=None):
    pid = context.user_data.get("buy_pid")
    coupon = context.user_data.get("coupon_code")
    lines = "💳 روش پرداخت را انتخاب کنید:"
    _uid, _est_due = None, 0
    with SessionLocal() as db:
        p = db.get(Product, pid) if pid else None
        if p:
            _est_due = int(p.price)
            lines = (f"📦 {common.product_display_name(p)}\n💰 مبلغ: {rial(p.price)}\n"
                     f"⏱ مدت: {common.fmt_duration_days(p.duration_days)} | حجم: {fmt_bytes(p.volume_bytes)}\n")
            if coupon:
                lines += f"🎟 کد تخفیف {coupon} در پرداخت نهایی اعمال می‌شود.\n"
                _cp = db.scalar(select(Coupon).where(Coupon.code == str(coupon).strip().upper()))
                if _cp and _cp.active:
                    _cd = int(_est_due * _cp.percent / 100) if _cp.percent else int(_cp.fixed or 0)
                    _est_due -= min(_cd, _est_due)
            _u = db.scalar(stmt_user(
                tg_id or _pv_tg(context, update.callback_query.from_user.id)))
            _uid = _u.id if _u else None
            _dp = referral_svc.discount_percent() if (
                _u and (_u.referrer_id or _u.support_admin_id)) else 0.0
            if _dp:
                lines += (f"🎁 بازگشت معرف شما ({_dp:g}٪) تخفیف مستقیم نیست و از مبلغ خرید کم نمی‌شود؛ "
                          "پس از پرداخت موفق، به کیف پول‌تان واریز می‌گردد و در خرید بعدی "
                          "فقط اگر خودتان تأیید کنید از مبلغ کسر می‌شود.\n")
            if context.user_data.get("mode") == "renew":
                lines += "🔄 با این تمدید، مصرف اکانت شما صفر می‌شود.\n"
            if context.user_data.get("mode") == "reserve":
                lines += "📦 این خرید «بسته رزرو» است: وقتی بسته فعلی تمام شود خودکار فعال می‌شود.\n"
            lines += "\n💳 روش پرداخت را انتخاب کنید:"
    # سؤال صریح «موجودی کیف پول را از مبلغ خرید کم کنم؟» (نسخه 1.3.165؛
    # کسر اختیاری از 1.3.94) — پیش‌فرض «نه» است و از کاربر بله/نه پرسیده می‌شود:
    # بله + موجودی کافی ← خرید کامل با کیف پول؛ بله + موجودی ناکافی ← کسر
    # موجودی و پرداخت باقی‌مانده با کارت؛ نه ← بدون کیف پول، کل مبلغ پرداخت می‌شود.
    _balance = wallet_svc.get_balance(_uid) if _uid else 0
    _use_wallet = bool(context.user_data.get("use_wallet_balance"))
    if _balance > 0:
        lines += f"\n💳 موجودی کیف پول شما: {rial(_balance)}"
        lines += "\n❓ موجودی کیف پول را از مبلغ خرید کم کنم؟"
        if _use_wallet:
            _deduct = min(_balance, _est_due)
            if _deduct >= _est_due:
                lines += ("\n✅ پاسخ شما «بله» است: کل مبلغ از کیف پول پرداخت می‌شود "
                          "و خرید کامل می‌گردد.")
            else:
                lines += (f"\n✅ پاسخ شما «بله» است: {rial(_deduct)} از کیف پول کسر می‌شود "
                          f"و باقی‌مانده ({rial(_est_due - _deduct)}) را با روش پرداختی "
                          "انتخابی (کارت‌به‌کارت) پرداخت می‌کنید.")
        else:
            lines += (f"\n⭕ پاسخ شما «نه» است: از کیف پول استفاده نمی‌شود و کل مبلغ "
                      f"({rial(_est_due)}) با روش پرداختی انتخابی پرداخت می‌گردد.")
    _rows = [[("💳 پرداخت از کیف پول", "pay_wallet"), ("🏦 کارت به کارت", "pay_card")]]
    if _balance > 0:
        _rows.append([
            (f"{'✅' if _use_wallet else '⭕'} بله — از کیف پول کم کن", "usewallet:yes"),
            (f"{'✅' if not _use_wallet else '⭕'} نه — بدون استفاده از کیف پول",
             "usewallet:no"),
        ])
    _rows.append([("🎟 وارد کردن کد تخفیف", "coupon")])
    kb = menu(_rows, "main")
    await safe_edit(update.callback_query, lines, reply_markup=kb)


async def _finalize_purchase(update: Update, context: ContextTypes.DEFAULT_TYPE, method: str,
                             tg_id=None):
    q = update.callback_query
    tg_id = tg_id or _pv_tg(context, q.from_user.id)
    if _maint_blocked(update, tg_id):
        await _show_maintenance(update)
        return
    mode = context.user_data.get("mode", "buy")
    pid = context.user_data.get("buy_pid")
    sid = context.user_data.get("buy_sid")
    renew_acc_id = context.user_data.get("renew_acc_id")
    reserve_acc_id = context.user_data.get("reserve_acc_id")

    with SessionLocal() as db:
        user = db.scalar(stmt_user(tg_id))
        product = db.get(Product, pid) if pid else None
        if not user or not product:
            await safe_edit(q, "⚠️ خطا در انتخاب. دوباره تلاش کنید.",
                            reply_markup=back_only("main"))
            return
        user_id = user.id
        account_id = None
        if mode in ("renew", "reserve"):
            _target_acc_id = reserve_acc_id if mode == "reserve" else renew_acc_id
            acc = db.get(UserAccount, _target_acc_id) if _target_acc_id else None
            if not acc or acc.user_id != user_id:
                await safe_edit(q, "⛔ این اکانت متعلق به شما نیست.",
                                reply_markup=back_only("main"))
                return
            account_id, sid = acc.id, acc.server_id

    coupon_code = context.user_data.get("coupon_code")
    use_wallet = bool(context.user_data.get("use_wallet_balance"))
    fingerprint = f"{mode}:{account_id or sid}:{tg_id}"
    try:
        order = create_order(user_id, product.id, method, fingerprint=fingerprint,
                             server_id=sid, account_id=account_id,
                             coupon_code=coupon_code)
    except ValueError as e:
        await safe_edit(q, f"⚠️ {e}", reply_markup=back_only("main"))
        return
    order_id, order_amount = order.id, order.amount
    if mode == "reserve" and account_id:
        # علامت «بسته رزرو» روی سفارش تا پروویژنینگ (فوری یا پس از تأیید رسید) رزرو ثبت کند (نسخه 1.3.128)
        with SessionLocal() as db:
            _ord_r = db.get(Order, order_id)
            _snap_r = dict(_ord_r.commission_snapshot or {})
            _snap_r["reserve_account_id"] = account_id
            _ord_r.commission_snapshot = _snap_r
            db.commit()
    _ref_credit = int((order.commission_snapshot or {}).get("referral_discount_amount") or 0)

    if order.status == "paid":
        context.user_data.pop("use_wallet_balance", None)
        await safe_edit(q, "✅ این سفارش قبلاً پرداخت و فعال شده است.",
                        reply_markup=back_only("main"))
        return

    # کسر اختیاری از موجودی کیف پول (نسخه 1.3.94): فقط اگر کاربر در صفحه تأیید روشن کرده باشد.
    wallet_used = 0
    if use_wallet and order_amount > 0:
        wallet_used = min(wallet_svc.get_balance(user_id), order_amount)

    if method == "card":
        if 0 < wallet_used < order_amount:
            try:
                apply_wallet_deduction(order_id, wallet_used)
            except ValueError as e:
                await safe_edit(q, f"⚠️ {e}", reply_markup=back_only("main"))
                return
            context.user_data.pop("coupon_code", None)
            context.user_data.pop("use_wallet_balance", None)
            await safe_edit(
                q, card_payment_lines(order_amount - wallet_used, tg_id)
                + f"\n\n💳 چون پاسخ شما «بله» بود، مبلغ {rial(wallet_used)} از کیف پول شما کسر شد "
                  f"(مانده کیف پول شما پس از کسر: {rial(wallet_svc.get_balance(user_id))}) و "
                  f"باقی‌مانده ({rial(order_amount - wallet_used)}) را کارت‌به‌کارت پرداخت کنید."
                  f"\nشماره سفارش: {order_id}\n"
                  "پس از تأیید رسید، سفارش فعال می‌شود؛ در صورت رد رسید، مبلغ کیف پول بازگردانده می‌شود.",
                reply_markup=common.card_copy_keyboard("main", tg_id),
                parse_mode="HTML")
            return
        if wallet_used >= order_amount and order_amount > 0:
            method = "wallet"  # تمام مبلغ با کسر از کیف پول پوشش داده شد
        else:
            context.user_data.pop("coupon_code", None)
            context.user_data.pop("use_wallet_balance", None)
            _nowallet165 = ""
            if not use_wallet and wallet_svc.get_balance(user_id) > 0:
                _nowallet165 = ("\n⭕ چون پاسخ شما «نه» بود، از کیف پول استفاده نشد و "
                                f"کل مبلغ ({rial(order_amount)}) را با کارت پرداخت کنید.")
            await safe_edit(q, card_payment_lines(order_amount, tg_id)
                            + _nowallet165
                            + f"\n\nشماره سفارش: {order_id}",
                            reply_markup=common.card_copy_keyboard("main", tg_id),
                            parse_mode="HTML")
            return

    if use_wallet and wallet_used < order_amount:
        await safe_edit(
            q, "💳 موجودی کیف پول برای پرداخت کامل کافی نیست.\n"
               "برای پرداخت باقی‌مانده، «🏦 کارت به کارت» را انتخاب کنید تا موجودی از "
               "مبلغ کل کسر و مابقی با کارت پرداخت شود.",
            reply_markup=back_only("main"))
        return

    if wallet_svc.get_balance(user_id) < order_amount:
        await safe_edit(q, INSUFFICIENT_BALANCE, reply_markup=back_only("wallet"))
        return
    # ابتدا پروویژنینگ روی MikroTik؛ برداشت وجه و پورسانت فقط پس از موفقیت سرور
    try:
        result = await asyncio.to_thread(provision_order, order_id)
    except MikroTikClientError as e:
        with SessionLocal() as db:
            o = db.get(Order, order_id)
            if o:
                o.status = "canceled"
                db.commit()
        await safe_edit(q, f"⚠️ خطا در ایجاد اکانت روی سرور: {e}\nمبلغی از کیف پول شما برداشت نشد.",
                        reply_markup=back_only("main"))
        return
    try:
        wallet_svc.debit(user_id, order_amount, "order", order_id)
    except ValueError:
        await safe_edit(q, INSUFFICIENT_BALANCE +
                        "\n(سفارش در انتظار پرداخت باقی ماند؛ پس از شارژ دوباره تلاش کنید.)",
                        reply_markup=back_only("wallet"))
        return
    context.user_data.pop("coupon_code", None)
    context.user_data.pop("use_wallet_balance", None)
    mark_paid(order_id)

    _credit_note = ""
    if method == "wallet":
        _credit_note += ("\n💳 کل مبلغ از کیف پول شما پرداخت شد. مانده کیف پول: "
                         f"{rial(wallet_svc.get_balance(user_id))}")
    if _ref_credit > 0:
        _credit_note += (f"\n🎁 بازگشت خرید با معرف ({rial(_ref_credit)}) — تخفیف مستقیم از مبلغ کم نشد؛ "
                         "پس از خرید موفق به کیف پول شما واریز شد و در خرید بعدی "
                         "فقط با تأیید شما از مبلغ کسر می‌شود.")
    if mode != "renew":
        _renew_note = ""
    elif result.get("usage_zeroed"):
        _renew_note = "\n📊 مصرف شما صفر شد و با حجم و مدت محصول جدید از نو شروع می‌شود."
    else:
        _renew_note = ("\n🔑 رمز شما تغییر نکرد؛ چون رمز فعلی در ربات ثبت نبود و از سرور هم خوانده نشد، "
                       "مصرف روی سرور در این تمدید صفر نشد (کانفیگ فعلی‌تان همچنان معتبر است).")
    expiry = fmt_dt(result["expires_at"])
    if mode == "reserve":
        await safe_edit(q, f"✅ بسته رزرو ثبت شد!\n"
                        f"📦 محصول رزرو: {product.name}\n"
                        f"👤 اکانت: {result['username']}\n"
                        f"📅 انقضای بسته فعلی: {fmt_dt(result['expires_at'])}\n"
                        "وقتی بسته فعلی تمام شود (حجم یا زمان)، بسته رزرو خودکار فعال می‌شود "
                        "و مصرف صفر می‌گردد. تا آن موقع اکانت فعلی‌تان بدون هیچ تغییری کار می‌کند."
                        + _credit_note,
                        reply_markup=back_only("accounts"))
        if not common.credentials_locked(result):
            await common.deliver_account(context.bot, tg_id, result, back="accounts")
        return
    if common.credentials_locked(result):
        # تمدید اکانت ایمپورت‌شده (قبل از تمدید دوم): کانفیگ/رمز تحویل نمی‌شود، فقط تمدید انجام شده است.
        _lock_note = ("📊 مصرف شما صفر شد و رمزتان تغییر نکرد؛ کانفیگ و رمز عبور پس از تمدید دوم تحویل داده می‌شود و فعلاً فقط امکان تمدید فعال است."
                      if result.get("usage_zeroed") else
                      "رمز شما تغییر نکرده و کانفیگ فعلی‌تان همچنان معتبر است (فقط کافی است یک‌بار وصل مجدد کنید)؛ چون رمز فعلی در ربات ثبت نشده بود، مصرف روی سرور در این تمدید صفر نشد. کانفیگ و رمز عبور پس از تمدید دوم یا ثبت رمز فعلی تحویل داده می‌شود و فعلاً فقط امکان تمدید فعال است.")
        await safe_edit(q, f"✅ تمدید انجام شد!\n👤 {result['username']}\n"
                           f"سرور: {result['server_name']}\nانقضا: {expiry}\n"
                           "🔒 " + _lock_note + _credit_note,
                        reply_markup=back_only("main"))
        await common.deliver_account(context.bot, tg_id, result, with_credentials=False)
        return
    await safe_edit(q, ACCOUNT_READY.format(username=result["username"],
                                            server=result["server_name"], expiry=expiry)
                    + _renew_note + _credit_note,
                    reply_markup=back_only("main"))
    await common.deliver_account(context.bot, tg_id, result)


# ---------------------------------------------------------------------------
# تمدید
# ---------------------------------------------------------------------------
async def _show_renew_accounts(update: Update, tg_id: int):
    with SessionLocal() as db:
        uid = db.scalar(select(User.id).where(User.telegram_id == tg_id))
        accounts = db.query(UserAccount).filter(UserAccount.user_id == uid).all()
        rows = [[(f"🔄 {a.username} — {status_fa(a.status)}", f"renewacc:{a.id}")]
                for a in accounts]
    if not rows:
        await safe_edit(update.callback_query,
                        "شما هنوز اکانتی ندارید. ابتدا سرویس خریداری کنید.",
                        reply_markup=back_only("main"))
        return
    await safe_edit(update.callback_query,
                    "🔄 اکانتی که می‌خواهید تمدید کنید را انتخاب کنید:",
                    reply_markup=menu(rows, "main"))


async def _show_renew_products(update: Update, context, acc_id: int, tg_id: int):
    with SessionLocal() as db:
        uid = db.scalar(select(User.id).where(User.telegram_id == tg_id))
        acc = db.get(UserAccount, acc_id)
        if not acc or acc.user_id != uid:
            await safe_edit(update.callback_query, "⛔ این اکانت متعلق به شما نیست.",
                            reply_markup=back_only("main"))
            return
        products = db.query(Product).filter(
            Product.is_active.is_(True), Product.is_hidden.is_(False)
        ).order_by(Product.sort).all()
        db.expunge_all()
    products = admin_service.user_visible_products(products)
    context.user_data["mode"] = "renew"
    context.user_data["renew_acc_id"] = acc_id
    rows = [[(f"{common.product_display_name(p)} — {rial(p.price)}", f"renewprod:{p.id}")] for p in products]
    await safe_edit(update.callback_query,
                    "بسته تمدید را انتخاب کنید؛ می‌توانید محصول دیگری هم انتخاب کنید.\n"
                    "با تمدید، مصرف اکانت شما صفر می‌شود و حجم و مدت محصول جدید اعمال می‌گردد:",
                    reply_markup=menu(rows, "renew"))


# ---------------------------------------------------------------------------
# کیف پول
# ---------------------------------------------------------------------------
async def _show_wallet(update: Update, tg_id: int):
    with SessionLocal() as db:
        u = db.scalar(stmt_user(tg_id))
        bal = wallet_svc.get_balance(u.id)
        total, auto = u.total_purchases, bool(u.auto_renew)
    text = (f"{WALLET_TITLE}\n\n💰 موجودی: {toman(bal)}\n"
            f"📈 مجموع خرید: {toman(total)}\n"
            f"🔄 تمدید خودکار: {'روشن' if auto else 'خاموش'}")
    kb = menu([
        [("💳 شارژ کیف پول (کارت‌به‌کارت)", "charge_card")],
        [("🧾 تاریخچه تراکنش‌ها", "wallet_tx")],
        [("🔄 تمدید خودکار: " + ("روشن ✅" if auto else "خاموش"), "autorenew_toggle")],
    ], "main")
    await safe_edit(update.callback_query, text, reply_markup=kb)


async def _show_wallet_tx(update: Update, tg_id: int):
    uid = user_id_by_tg(tg_id)
    txs = wallet_svc.list_transactions(uid, 15)
    if not txs:
        await safe_edit(update.callback_query, "🧾 هنوز تراکنشی ثبت نشده است.",
                        reply_markup=back_only("wallet"))
        return
    lines = []
    for tx in txs:
        sign = "+" if tx["type"] in ("credit",) else ("-" if tx["type"] == "debit" else "±")
        lines.append(f"• {TX_FA.get(tx['type'], tx['type'])} {sign}{toman(tx['amount'])} | "
                     f"موجودی: {toman(tx['balance_after'])} | {fmt_dt(tx['created_at'], False)}"
                     + (f"\n  {tx['note']}" if tx["note"] else ""))
    await safe_edit(update.callback_query,
                    "🧾 آخرین تراکنش‌های کیف پول:\n\n" + "\n".join(lines),
                    reply_markup=result_keyboard(tg_id, "wallet"))


# ---------------------------------------------------------------------------
# اکانت‌های من و جزئیات اکانت
# ---------------------------------------------------------------------------
async def _show_accounts(update: Update, tg_id: int):
    with SessionLocal() as db:
        uid = db.scalar(select(User.id).where(User.telegram_id == tg_id))
        accounts = db.query(UserAccount).filter(UserAccount.user_id == uid).all()
        items = [(f"👤 {a.username} — {status_fa(a.status)}"
                  + (" 📦رزرو" if a.reserve_product_id else ""), f"acc:{a.id}")
                 for a in accounts]
    if not items:
        await safe_edit(update.callback_query, "شما هنوز اکانتی ندارید.",
                        reply_markup=back_only("main"))
        return
    await safe_edit(update.callback_query, MY_ACCOUNTS_TITLE + "\n\nیک اکانت را انتخاب کنید:",
                    reply_markup=list_keyboard(items, "main", cols=1))


async def _show_reserve_products(update: Update, context, acc_id: int, tg_id: int):
    """انتخاب محصول برای «بسته رزرو» اکانت فعلی (نسخه 1.3.128)."""
    with SessionLocal() as db:
        uid = db.scalar(select(User.id).where(User.telegram_id == tg_id))
        acc = db.get(UserAccount, acc_id)
        if not acc or acc.user_id != uid:
            await safe_edit(update.callback_query, "⛔ این اکانت متعلق به شما نیست.",
                            reply_markup=back_only("main"))
            return
        if acc.reserve_product_id:
            await safe_edit(update.callback_query,
                            "📦 شما همین حالا روی این اکانت «بسته رزرو» دارید؛ "
                            "با تمام‌شدن بسته فعلی خودکار فعال می‌شود.",
                            reply_markup=back_only("accounts"))
            return
        products = db.query(Product).filter(
            Product.is_active.is_(True), Product.is_hidden.is_(False)
        ).order_by(Product.sort).all()
        db.expunge_all()
    products = admin_service.user_visible_products(products)
    context.user_data["mode"] = "reserve"
    context.user_data["reserve_acc_id"] = acc_id
    context.user_data.pop("renew_acc_id", None)
    rows = [[(f"{common.product_display_name(p)} — {rial(p.price)}", f"reserveprod:{p.id}")] for p in products]
    await safe_edit(update.callback_query,
                    "📦 محصول «بسته رزرو» را انتخاب کنید:\n"
                    "این بسته الان روی اکانت‌تان اعمال نمی‌شود؛ وقتی بسته فعلی تمام شود "
                    "(حجم یا زمان)، خودکار فعال می‌شود و مصرف صفر می‌گردد:",
                    reply_markup=menu(rows, "accounts"))


async def _show_reserve_activate_confirm(update: Update, tg_id: int, acc_id: int):
    """صفحه تأیید فعال‌سازی دستی بسته رزرو (نسخه 1.3.128)."""
    uid = user_id_by_tg(tg_id)
    card = admin_service.get_account_card(acc_id)
    if not card or card["user_id"] != uid:
        await safe_edit(update.callback_query, "⛔ این اکانت متعلق به شما نیست.",
                        reply_markup=back_only("accounts"))
        return
    if not card.get("reserve_product_id"):
        await safe_edit(update.callback_query, "⚠️ برای این اکانت بسته رزروی ثبت نشده است.",
                        reply_markup=back_only(f"acc:{acc_id}"))
        return
    await safe_edit(
        update.callback_query,
        f"🔄 بسته رزرو «{card.get('reserve_product_name') or ''}» همین حالا روی اکانت "
        f"«{card['username']}» فعال شود؟\n\n"
        "با تأیید، باقی‌مانده حجم و مدت بسته فعلی می‌سوزد و بسته رزرو از همین لحظه "
        "شروع می‌شود (مصرف صفر و رمزتان بدون تغییر).",
        reply_markup=menu([[("✅ بله، فعال کن", f"resactok:{acc_id}")]], f"acc:{acc_id}"))


async def _show_account_detail(update: Update, tg_id: int, acc_id: int):
    uid = user_id_by_tg(tg_id)
    card = admin_service.get_account_card(acc_id)
    if not card or card["user_id"] != uid:
        await safe_edit(update.callback_query, "⛔ این اکانت متعلق به شما نیست.",
                        reply_markup=back_only("accounts"))
        return
    _dl = int(card.get("download_used_bytes") or 0)
    _ul = int(card.get("upload_used_bytes") or 0)
    _total = _dl + _ul or int(card.get("volume_used_bytes") or 0)
    _limit = int(card.get("volume_limit_bytes") or 0)
    text = (f"👤 اکانت: {card['username']}\n"
            f"وضعیت: {status_fa(card['status'])}\n"
            f"سرور: {card['server_name']}\n"
            f"📅 شروع: {fmt_dt(card.get('created_at'))}\n"
            f"📅 انقضا: {fmt_dt(card['expires_at'])}\n"
            f"⬇️ دانلود: {fmt_bytes(_dl, '0 B')}\n"
            f"⬆️ آپلود: {fmt_bytes(_ul, '0 B')}\n"
            f"📊 مجموع (دانلود+آپلود): {fmt_bytes(_total, '0 B')}"
            + (f" از {fmt_bytes(_limit)}" if _limit else " (حجم نامحدود)") + "\n"
            f"📦 حجم باقی‌مانده: {fmt_bytes(max(_limit - _total, 0), '0 B') if _limit else 'نامحدود'}\n"
            f"⏳ مدت باقی‌مانده: {common._remaining_time_label(card['expires_at'])}\n"
            f"اتصال همزمان مجاز: {card['concurrent_limit']}\n"
            + ("نوع: اکانت اضافی\n" if card["is_extra"] else "")
            + ("نوع: اکانت تست\n" if card["is_test"] else "")
            + (f"📦 بسته رزرو: {card.get('reserve_product_name') or 'ثبت شده'}"
               f" ({common.fmt_duration_days_e(card.get('reserve_duration_days') or 0)}"
               + (f"، حجم {fmt_bytes(card.get('reserve_volume_bytes') or 0)}" if card.get("reserve_volume_bytes") else "")
               + f") — با تمام‌شدن بسته فعلی (حجم یا زمان) خودکار فعال می‌شود\n"
               if card.get("reserve_product_id") else "")
            + (f"🔒 کانفیگ و رمز عبور پس از تمدید دوم فعال می‌شود "
               f"(تمدید انجام‌شده: {card.get('renewals_count', 0)} از ۲)\n"
               if common.credentials_locked(card) else ""))
    rows: list[list[tuple[str, str]]] = []
    if card["has_password"] and not common.credentials_locked(card):
        rows.append([("📄 دریافت کانفیگ", f"accfg:{acc_id}")])
    if common.credentials_locked(card):
        _pending_idv = get_pending_identity_request(acc_id)
        rows.append([("⏳ درخواست تأیید هویت ارسال شد" if _pending_idv
                      else "🪪 درخواست تأیید هویت از مدیر", f"idvreq:{acc_id}")])
    rows.append([("🔄 تمدید", f"renewacc:{acc_id}")])
    if card.get("reserve_product_id"):
        rows.append([("🔄 فعال‌سازی بسته رزرو", f"resact:{acc_id}")])
    else:
        rows.append([("📦 خرید بسته رزرو", f"resacc:{acc_id}")])
    if card["is_extra"]:
        rows.append([("🗑 حذف اکانت اضافی", f"accextradel:{acc_id}")])
    elif not card["is_test"]:
        rows.append([("➕ افزودن اکانت اضافی", f"accextra:{acc_id}")])
    await safe_edit(update.callback_query, text, reply_markup=menu(rows, "accounts"))


async def _account_action_done(update, context, tg_id, acc_id, ok_text, doc_result=None):
    if doc_result:
        await safe_edit(update.callback_query, ok_text, reply_markup=result_keyboard(tg_id, "accounts"))
        await common.deliver_account(context.bot, tg_id, doc_result, back="accounts",
                                     caption="📄 فایل کانفیگ به‌روزشده")
    else:
        await _show_account_detail(update, tg_id, acc_id)


# ---------------------------------------------------------------------------
# تست رایگان
# ---------------------------------------------------------------------------
def _create_test_account_sync(user_id: int, tg_id: int | None = None) -> dict:
    with SessionLocal() as db:
        if tg_id is None:
            _u = db.get(User, user_id) if user_id else None
            tg_id = _u.telegram_id if _u else None
        # مدیر اصلی از محدودیت تست معاف است: نه سقف دفعات استفاده دارد و نه
        # غیرفعال بودن تست برای کاربران عادی جلوی ساخت تستِ خودش را می‌گیرد.
        _main_admin = common.is_main_admin(tg_id)
        cfg = db.query(TestAccountConfig).order_by(TestAccountConfig.id).first()
        if not cfg or (not cfg.is_active and not _main_admin):
            raise ValueError("اکانت تست در حال حاضر غیرفعال است.")
        if not _main_admin:
            already = db.query(UserAccount).filter(
                UserAccount.user_id == user_id, UserAccount.is_test.is_(True)).count()
            if already >= cfg.max_per_user:
                raise ValueError("قبلاً از اکانت تست استفاده کرده‌اید.")
        server = db.get(MikroTikServer, cfg.server_id) if cfg.server_id else None
        if not server:
            raise ValueError("سرور تست تنظیم نشده است.")
        username = gen_account_username(db, db.get(User, user_id), server.id)
        password = gen_password()
        _bound = (getattr(cfg, "um_profile_name", None) or "").strip() or None
        if _bound:
            # تست به پروفایل مشخص مدیر روی MikroTik وصل است (مثل محصولات پروفایل‌دار)
            _profiles = um.list_um_profiles(server.id)
            if _profiles and _bound not in _profiles:
                raise ValueError(
                    f"پروفایل تست «{_bound}» روی این سرور یافت نشد؛ "
                    "از پنل مدیریت ← اکانت تست رایگان آن را اصلاح کنید.")
            um.create_user(server.id, username, password, _bound, 1)
        else:
            _mb = int((cfg.volume_bytes or 0) / (1024 * 1024))
            profile = um.ensure_profile_and_limitation(
                server.id, f"test-{cfg.duration_hours}h-{_mb}mb",
                cfg.volume_bytes, f"{cfg.duration_hours}h")
            um.create_user(server.id, username, password, profile, 1)
        expiry = datetime.now(timezone.utc) + timedelta(hours=cfg.duration_hours)
        acc = UserAccount(
            user_id=user_id, username=username,
            password_encrypted=encrypt(password), server_id=server.id,
            status="active", expires_at=expiry,
            volume_limit_bytes=cfg.volume_bytes, concurrent_limit=1, is_test=True)
        db.add(acc)
        db.commit()
        return {"username": username, "password": password, "host": server.host,
                "ovpn_port": server.ovpn_port, "ovpn_proto": server.ovpn_proto,
                "server_id": server.id, "expires_at": expiry}


async def _give_test(update: Update, context, tg_id: int):
    if _maint_blocked(update, tg_id):
        await _show_maintenance(update)
        return
    uid = user_id_by_tg(tg_id)
    try:
        result = await asyncio.to_thread(_create_test_account_sync, uid, tg_id)
    except (ValueError, MikroTikClientError) as e:
        await safe_edit(update.callback_query,
                        f"🚫 {e}\n🎁 اکانت تست رایگان است و نیازی به پرداخت نیست.",
                        reply_markup=back_only("main"))
        return
    await safe_edit(update.callback_query,
                    f"🎁 اکانت تست رایگان فعال شد (بدون پرداخت)!\nنام کاربری: {result['username']}\n"
                    f"انقضا: {fmt_dt(result['expires_at'], False)}",
                    reply_markup=result_keyboard(tg_id, "main"))
    # یوزر/پسورد جدا + فایل کانفیگ تست از context.bot (سازگار با PTB 22):
    # خطای ارسال یکی مانع دیگری نمی‌شود و در صورت خطای فایل، متن کانفیگ فرستاده می‌شود.
    await common.deliver_account(context.bot, tg_id, result, caption="📄 فایل کانفیگ تست")


# ---------------------------------------------------------------------------
# معرفی دوستان / آموزش‌ها / تیکت‌ها / Claim / نماینده
# ---------------------------------------------------------------------------
async def _show_referral(update: Update, context, tg_id: int):
    if not common.referral_enabled():
        await safe_edit(update.callback_query, "🎁 سیستم معرفی دوستان در حال حاضر غیرفعال است.",
                        reply_markup=back_only("main"))
        return
    uid = user_id_by_tg(tg_id)
    with SessionLocal() as db:
        invited = db.scalar(select(func.count(User.id)).where(
            User.referrer_id == uid)) or 0
        earned = db.scalar(select(func.coalesce(func.sum(Commission.amount), 0)).where(
            Commission.beneficiary_user_id == uid, Commission.status == "paid")) or 0
        _purchasers157 = db.scalar(select(func.count(func.distinct(Order.user_id))).where(
            Order.referrer_id == uid, Order.status.in_(["paid", "completed"]),
            Order.product_id.is_not(None))) or 0
        _myref162 = db.scalar(select(User.referrer_id).where(User.id == uid)) if uid else None
    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{tg_id}"
    _rw = referral_svc.reward_percent()
    _dc = referral_svc.discount_percent()
    _rules165 = ""
    if _rw:
        _rules165 += (f"\n🎁 پاداش شما از هر خریدِ دعوت‌شده‌ها: {_rw:g}٪ مبلغ پرداختی — "
                      "پس از خرید موفق به کیف پول شما واریز می‌شود\n")
    if _dc:
        _rules165 += (f"🎁 بازگشت به کیف پول دعوت‌شده: {_dc:g}٪ مبلغ پرداختی — تخفیف مستقیم "
                      "از مبلغ خرید کم نمی‌شود؛ پس از خرید موفق به کیف پول دعوت‌شده واریز "
                      "می‌گردد تا در خرید بعدی فقط اگر خودش تأیید کند از مبلغ کسر شود\n")
    _rules = _rules165
    _gift157 = (f"\n🎁 هدیه دعوت: به‌ازای هر ۵ دعوت‌شده‌ای که خرید کند، یک ماه پلن ۳۰ گیگ رایگان در رزرو اکانت شما فعال می‌شود\n"
                f"🔄 به‌ازای مجموع هر {referral_svc.renewal_gift_every()} تمدیدِ دعوت‌شده‌های شما هم همان هدیه دوباره داده می‌شود\n")
    # لینک دعوت قابل کپی: داخل <code> (با ضربه کپی می‌شود) + دکمه کپی اختصاصی (نسخه 1.3.158، مثل پنل نماینده)
    _copy_rows158 = []
    try:
        from telegram import CopyTextButton
        _copy_rows158.append([InlineKeyboardButton(
            "📋 کپی لینک دعوت", copy_text=CopyTextButton(text=link))])
    except Exception:  # noqa: BLE001 — PTB قدیمی بدون copy_text؛ لینک <code> با ضربه کپی می‌شود
        pass
    _kb_rows158 = list(_copy_rows158)
    if uid and not _myref162:
        # کاربر بدون معرف (مثلاً با لینک اصلی آمده و رد کرده) می‌تواند بعداً از همین‌جا معرفش را انتخاب کند (نسخه 1.3.162)
        _kb_rows158.append([InlineKeyboardButton("🎁 ثبت معرف من", callback_data="setref")])
    _kb_rows158.append([InlineKeyboardButton("📱 ثبت/ویرایش شماره موبایل من",
                                             callback_data="setphone")])
    _kb_rows158.append([InlineKeyboardButton("🔙 بازگشت", callback_data="main"),
                        InlineKeyboardButton("🏠 شروع مجدد", callback_data="main")])
    await safe_edit(update.callback_query,
                    REFERRAL_TITLE + f"\n\n👥 دعوت‌شده‌ها: {invited} — خریدکرده‌ها: {_purchasers157}\n"
                    f"🎁 پورسانت دریافتی: {rial(earned)}\n{_rules}{_gift157}\nلینک دعوت شما:\n<code>{link}</code>",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(_kb_rows158))


async def _show_tutorials_os(update: Update):
    oss = admin_service.os_types_with_tutorials()
    if not oss:
        await safe_edit(update.callback_query, "📘 در حال حاضر آموزشی ثبت نشده است.",
                        reply_markup=back_only("main"))
        return
    items = [(f"📱 {admin_service.TUTORIAL_OS_FA.get(o, o)}", f"tut:{o}") for o in oss]
    await safe_edit(update.callback_query, "📘 آموزش اتصال بر اساس سیستم‌عامل:",
                    reply_markup=list_keyboard(items, "main"))


async def _show_tutorials_list(update: Update, context, os_type: str):
    tuts = [t for t in admin_service.list_tutorials(os_type)]
    if not tuts:
        await safe_edit(update.callback_query, "📘 آموزشی برای این سیستم‌عامل ثبت نشده است.",
                        reply_markup=back_only("tutorials"))
        return
    if len(tuts) == 1:
        # مرحله واسط «مشاهده آموزش» حذف شده است: با انتخاب سیستم‌عامل، آموزش
        # مرتبط (ویدئو + توضیح) مستقیم نمایش داده می‌شود.
        await _show_tutorial(update, context, tuts[0]["id"])
        return
    # متن دکمه هیچ‌وقت «توضیح» آموزش نیست؛ فقط برچسب کوتاه «مشاهده آموزش» است و
    # متن کامل آموزش بعد از لمس دکمه زیر ویدئو نمایش داده می‌شود. این فهرست فقط
    # وقتی می‌آید که برای این سیستم‌عامل چند آموزش ثبت شده باشد.
    items = [(f"🎬 مشاهده آموزش {_i + 1}", f"tutshow:{t['id']}")
             for _i, t in enumerate(tuts)]
    # عنوانِ مرحله ورودِ آموزش (مثل «آموزش‌های اندروید») نمایش داده نمی‌شود؛
    # بعد از انتخاب سیستم‌عامل مستقیم فهرست آموزش‌ها می‌آید.
    await safe_edit(update.callback_query, "📘",
                    reply_markup=list_keyboard(items, "tutorials"))


async def _show_tutorial(update: Update, context, tut_id: int):
    tut = next((t for t in admin_service.list_tutorials() if t["id"] == tut_id), None)
    q = update.callback_query
    if not tut:
        await safe_edit(q, "⚠️ آموزش یافت نشد.",
                        reply_markup=back_only("tutorials"))
        return
    # بازگشت از آموزش: اگر برای این سیستم‌عامل چند آموزش هست به فهرست همان
    # سیستم‌عامل، وگرنه به انتخاب سیستم‌عامل برمی‌گردد.
    _back_tut = (f"tut:{tut['os_type']}"
                 if len(admin_service.list_tutorials(tut["os_type"])) > 1
                 else "tutorials")
    kb_rows = []
    if tut.get("download_url"):
        kb_rows.append([InlineKeyboardButton("⬇️ لینک دانلود نرم‌افزار",
                                             url=tut["download_url"])])
    kb_rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data=_back_tut),
                    InlineKeyboardButton("🏠 شروع مجدد", callback_data="main")])
    if is_admin(q.from_user.id):
        kb_rows.append([InlineKeyboardButton("🛠 پنل مدیریت", callback_data="admin")])
    kb = InlineKeyboardMarkup(kb_rows)
    text = tut["text"] or ""
    if tut.get("file_id") and tut.get("media_type") in ("video", "animation"):
        await safe_edit(q, "🎬 ویدئوی آموزشی در پیام بعدی ارسال می‌شود…",
                        reply_markup=back_only(_back_tut))
        caption = text[:1024]
        try:
            if tut["media_type"] == "animation":
                await context.bot.send_animation(
                    chat_id=update.effective_chat.id, animation=tut["file_id"],
                    caption=caption, reply_markup=kb)
            else:
                await context.bot.send_video(
                    chat_id=update.effective_chat.id, video=tut["file_id"],
                    caption=caption, reply_markup=kb)
            if len(text) > 1024:
                await context.bot.send_message(chat_id=update.effective_chat.id, text=text,
                                               reply_markup=kb)
            return
        except Exception:  # noqa: BLE001 — فایل نامعتبر است؛ به نمایش متنی برگرد
            pass
    await safe_edit(q, text, reply_markup=kb)


async def _show_my_tickets(update: Update, tg_id: int):
    uid = user_id_by_tg(tg_id)
    tickets = admin_service.list_user_tickets(uid)
    support = admin_service.get_support_contact(uid) if uid else None
    owners = [] if support else admin_service.get_owner_contacts()

    lines = ["📞 پشتیبانی", ""]
    rows: list[list[InlineKeyboardButton]] = []
    if support:
        contact_label = f"@{support['username']}" if support.get("username") else f"#{support['telegram_id']}"
        lines += [
            f"👤 پشتیبان فروش شما: {support['display_name']}",
            f"آیدی: {contact_label}",
            "",
            "برای موضوع‌های مربوط به سرویس‌تان مستقیم با پشتیبان فروش‌تان در تماس باشید. "
            "اگر پاسخ نداد، از داخل تیکت گزینه ارجاع به مدیر اصلی را بزنید.",
        ]
        rows.append([InlineKeyboardButton(
            "💬 پیام مستقیم به پشتیبان من", url=support["url"])])
    elif owners:
        owner = owners[0]
        contact_label = f"@{owner['username']}" if owner.get("username") else f"#{owner['telegram_id']}"
        lines += [
            f"👤 پشتیبان فروش اختصاصی برای شما ثبت نشده است.",
            f"تیکت جدید مستقیم به مدیر اصلی ({owner['display_name']}) می‌رسد.",
            f"آیدی مدیر اصلی: {contact_label}",
        ]
        rows.append([InlineKeyboardButton(
            "💬 پیام مستقیم به مدیر اصلی", url=owner["url"])])
    else:
        lines.append("تیکت جدید شما برای تیم پشتیبانی ثبت می‌شود.")

    lines += ["", "🎫 تیکت‌های پشتیبانی من:"]
    for t in tickets:
        if t.get("escalated"):
            route = "مدیریت با مدیر اصلی"
        elif t.get("assigned_admin"):
            route = f"پشتیبان: {t['assigned_admin']['display_name']}"
        else:
            route = "مدیر اصلی"
        rows.append([InlineKeyboardButton(
            f"🎫 {t['tracking_no']} — {t['subject'][:30]} ({status_fa(t['status'])} — {route})",
            callback_data=f"myticket:{t['id']}")])
    rows.append([InlineKeyboardButton("➕ تیکت جدید", callback_data="ticket_new")])
    rows.append([
        InlineKeyboardButton("🔙 بازگشت", callback_data="main"),
        InlineKeyboardButton("🏠 شروع مجدد", callback_data="main"),
    ])
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=InlineKeyboardMarkup(rows))


async def _show_ticket(update: Update, tg_id: int, ticket_id: int):
    uid = user_id_by_tg(tg_id)
    # صاحب تیکت همیشه می‌بیند؛ مدیر، فقط اگر مسئول این تیکت باشد (مدیر اصلی: همه).
    _t = admin_service.get_ticket(ticket_id)
    if _t and _t["user_id"] != uid and is_admin(tg_id):
        _scope = _admin_scope_id(tg_id)
        t = admin_service.get_ticket(ticket_id, _scope) if _scope != -1 else None
    else:
        t = _t
    if not t or (t["user_id"] != uid and not is_admin(tg_id)):
        await safe_edit(update.callback_query, "⛔ تیکت یافت نشد.",
                        reply_markup=back_only("tickets"))
        return
    if t.get("escalated"):
        responsible = "مدیر اصلی"
    elif t.get("assigned_admin"):
        responsible = t["assigned_admin"]["display_name"]
    else:
        responsible = "مدیر اصلی"
    lines = [f"🎫 {t['tracking_no']} — {t['subject']}",
             f"وضعیت: {status_fa(t['status'])}",
             f"مسئول پاسخ‌گویی: {responsible}", ""]
    for m in t["messages"]:
        if m["sender"] == "user":
            who = "شما"
        elif m.get("sender_admin"):
            who = m["sender_admin"]["display_name"]
        else:
            who = "پشتیبانی"
        lines.append(f"{who}: {m['text']}")
    rows = [[("✉️ پاسخ به تیکت", f"ticket_reply:{ticket_id}")]]
    if (t["user_id"] == uid and t.get("assigned_admin_id") and not t.get("escalated")
            and t["status"] != "closed"):
        rows.append([("🚨 پشتیبانم جواب نداد؛ ارجاع به مدیر اصلی",
                      f"ticket_escalate:{ticket_id}")])
    kb = menu(rows, "tickets")
    await safe_edit(update.callback_query, "\n".join(lines), reply_markup=kb)


async def _show_seller_panel(update: Update, tg_id: int):
    seller = get_seller_row(tg_id)
    if not seller:
        await safe_edit(update.callback_query, "⛔ شما نماینده فروش نیستید.",
                        reply_markup=back_only("main"))
        return
    st = admin_service.seller_stats(seller.id) or {}
    lines = [f"🏪 پنل نماینده — {st.get('full_name') or ''}", "",
             f"👥 تعداد مشتری: {st.get('customer_count', 0)}",
             f"💰 مجموع فروش: {rial(st.get('total_sales', 0))}",
             f"🎁 موجودی پورسانت: {rial(st.get('wallet_balance', 0))}",
             f"📊 نرخ پورسانت: {st.get('commission_rate', 0)}٪", "",
             "🧾 آخرین سفارش‌های فروش شما:"]
    for o in st.get("recent_orders", []):
        lines.append(f"• سفارش #{o['id']} — {rial(o['amount'])} — {status_fa(o['status'])}")
    await safe_edit(update.callback_query, "\n".join(lines),
                    reply_markup=menu(
                        [[("🧾 رسیدهای در انتظار مشتریان من", "seller_receipts")],
                         [("🔗 لینک دعوت من", "seller_link")]], "main"))


async def _show_seller_link(update: Update, context, tg_id: int):
    """لینک دعوت اختصاصی نماینده (نسخه 1.3.104).

    هر کاربری که با این لینک وارد ربات شود، معرفش همین نماینده ثبت می‌شود
    تا مشخص باشد کدام کاربر توسط کدام نماینده به ربات اضافه شده است.
    """
    seller = get_seller_row(tg_id)
    if not seller:
        await safe_edit(update.callback_query, "⛔ شما نماینده فروش نیستید.",
                        reply_markup=back_only("main"))
        return
    with SessionLocal() as db:
        seller_user_id = db.scalar(select(User.id).where(
            User.telegram_id == seller.telegram_id))
        if not seller_user_id:
            _u = User(telegram_id=seller.telegram_id,
                      first_name=seller.full_name or None)
            db.add(_u)
            db.flush()
            seller_user_id = _u.id
            db.commit()
        invited = db.scalar(select(func.count(User.id)).where(
            User.referrer_id == seller_user_id)) or 0
    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{seller.telegram_id}"
    _rows = []
    try:
        from telegram import CopyTextButton
        _rows.append([InlineKeyboardButton(
            "📋 کپی لینک دعوت", copy_text=CopyTextButton(text=link))])
    except Exception:  # noqa: BLE001 — PTB قدیمی بدون copy_text؛ لینک <code> با ضربه کپی می‌شود
        pass
    _rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data="seller"),
                  InlineKeyboardButton("🏠 شروع مجدد", callback_data="main")])
    await safe_edit(
        update.callback_query,
        "🔗 لینک دعوت اختصاصی شما (برای کپی، روی لینک ضربه بزنید):\n"
        f"<code>{link}</code>\n\n"
        f"👥 کاربرانی که با لینک شما به ربات آمده‌اند: {invited}\n\n"
        "هر کاربری که با این لینک وارد ربات شود به‌عنوان مشتری شما ثبت می‌شود؛ "
        "خریدها و رسیدهای او در پنل نمایندگی شما نمایش داده می‌شود و می‌توانید "
        "رسیدهایش را خودتان تأیید کنید.",
        reply_markup=InlineKeyboardMarkup(_rows),
        parse_mode="HTML")


async def _show_seller_receipts(update: Update, tg_id: int, notice: str | None = None):
    """رسیدهای در انتظار خریدارانِ این نماینده (نسخه 1.3.103).

    نماینده می‌تواند رسید مشتریان خودش را از پنل نماینده تأیید/رد کند،
    درست مثل مدیر میانی در پنل مدیریت.
    """
    seller = get_seller_row(tg_id)
    if not seller:
        await safe_edit(update.callback_query, "⛔ شما نماینده فروش نیستید.",
                        reply_markup=back_only("main"))
        return
    with SessionLocal() as db:
        seller_user_id = db.scalar(select(User.id).where(
            User.telegram_id == seller.telegram_id))
        receipts = (db.query(PaymentReceipt)
                    .join(Order, PaymentReceipt.order_id == Order.id)
                    .join(User, PaymentReceipt.user_id == User.id)
                    .filter(PaymentReceipt.status == "pending")
                    .filter((Order.seller_id == seller.id)
                            | (User.referrer_id == seller_user_id))
                    .order_by(PaymentReceipt.id.desc()).limit(50).all())
        rows, lines = [], []
        for r in receipts:
            o = db.get(Order, r.order_id)
            u = db.get(User, r.user_id)
            _prod_name = "شارژ کیف پول"
            if o and o.product_id:
                _pr = db.get(Product, o.product_id)
                _prod_name = _pr.name if _pr else "محصول"
            _buyer = (u.username if u else "") or (u.first_name if u else "") or ""
            _wu = int((o.commission_snapshot or {}).get("wallet_used_amount") or 0) if o else 0
            _card_part = f" — 💳 با کارت: {rial(int(o.amount or 0) - _wu)}" if _wu else ""
            lines.append(f"رسید #{r.id} — سفارش #{r.order_id} — {_prod_name} — "
                         f"{rial(o.amount if o else 0)}{_card_part} — {_buyer}")
            rows.append([(f"✅ تأیید #{r.id}", f"sellerrec:{r.id}:a"),
                         (f"❌ رد #{r.id}", f"sellerrec:{r.id}:r")])
            if len(rows) >= 20:
                break
    _prefix = f"{notice}\n\n" if notice else ""
    if not rows:
        await safe_edit(update.callback_query,
                        _prefix + "✅ رسید در انتظار بررسی از مشتریان شما وجود ندارد.",
                        reply_markup=back_only("seller"))
        return
    await safe_edit(update.callback_query,
                    _prefix + "🧾 رسیدهای در انتظار مشتریان شما:\n\n" + "\n".join(lines),
                    reply_markup=menu(rows, "seller"))


_RECEIPT_PROVISION_TIMEOUT_SEC = 240


async def _review_seller_receipt(update: Update, context, receipt_id: int,
                                 act: str, tg_id: int):
    """تأیید/رد رسید مشتری نماینده از پنل نماینده (نسخه 1.3.103)."""
    q = update.callback_query
    seller = get_seller_row(tg_id)
    if not seller:
        await safe_edit(q, "⛔ شما نماینده فروش نیستید.", reply_markup=back_only("main"))
        return
    # نسخه 1.3.182: تأیید نماینده مستقیم وارد ساخت سرویس مشتری می‌شود؛ همان
    # لحظه فقط وضعیت «در حال ساخت» نشان داده می‌شود (بدون مرحله بررسی میانی).
    if act == "a":
        try:
            await safe_edit(q, f"🔨 در حال ساخت سرویس مشتری رسید #{receipt_id} روی MikroTik؛ لطفاً صبر کنید...",
                            reply_markup=back_only("seller"))
        except Exception:  # noqa: BLE001 — پیام وضعیت نباید ساخت سرویس را متوقف کند
            pass
    with SessionLocal() as db:
        pr = db.get(PaymentReceipt, receipt_id)
        if not pr or pr.status != "pending":
            await _show_seller_receipts(update, tg_id, notice="این رسید قبلاً بررسی شده است.")
            return
        order = db.get(Order, pr.order_id)
        user = db.get(User, pr.user_id)
        if not order or not user:
            await _show_seller_receipts(
                update, tg_id,
                notice="⛔ سفارش یا کاربر این رسید در دیتابیس یافت نشد.")
            return
        seller_user_id = db.scalar(select(User.id).where(
            User.telegram_id == seller.telegram_id))
        _mine = bool(order and (order.seller_id == seller.id
                                or (seller_user_id and user
                                    and user.referrer_id == seller_user_id)))
        if not _mine:
            await _show_seller_receipts(
                update, tg_id, notice="⛔ این رسید مربوط به مشتریان شما نیست.")
            return
        user_tg, user_id, order_id, amount = (
            user.telegram_id, user.id, order.id, order.amount)
        is_charge = order.product_id is None
        already_credited = db.scalar(select(WalletTransaction.id).where(
            WalletTransaction.ref_type == "receipt",
            WalletTransaction.ref_id == receipt_id,
            WalletTransaction.user_id == user_id)) is not None

        if act == "r":
            pr.status = "rejected"
            pr.reviewed_by_seller_id = seller.id
            pr.note = "رسید توسط نماینده رد شد."
            order.status = "rejected"
            db.commit()
            try:
                refund_wallet_deduction(order_id)
            except Exception:  # noqa: BLE001
                pass
            try:
                await context.bot.send_message(
                    chat_id=user_tg,
                    text="❌ رسید شما تأیید نشد. در صورت واریز، با پشتیبانی در تماس باشید.",
                    reply_markup=common.result_keyboard(user_tg, "main"))
            except Exception:  # noqa: BLE001
                pass
            await _show_seller_receipts(update, tg_id, notice=f"❌ رسید #{receipt_id} رد شد.")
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
                    pr.reviewed_by_seller_id = seller.id
                    db.commit()
        except Exception as e:  # noqa: BLE001 — علت دقیق خطا به نماینده نمایش داده شود (نسخه 1.3.173)
            await _show_seller_receipts(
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
            await _show_seller_receipts(update, tg_id, notice=_ok_notice173)
        except Exception:  # noqa: BLE001 — خطای نمایش فهرست نباید تأیید انجام‌شده را خطادار نشان دهد
            await safe_edit(q, _ok_notice173, reply_markup=back_only("seller"))
        return

    result = None
    for _prov_attempt176 in range(2):
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(provision_order, order_id),
                timeout=_RECEIPT_PROVISION_TIMEOUT_SEC)
            break
        except TimeoutError:
            await _show_seller_receipts(
                update, tg_id,
                notice=f"⏳ فعال‌سازی رسید #{receipt_id} روی MikroTik طول کشید و کامل نشد؛ رسید همچنان در انتظار است. اتصال سرور را بررسی کنید و دوباره تأیید بزنید.")
            return
        except Exception as e:  # noqa: BLE001 — MikroTikClientError و هر خطای دیگر پروویژنینگ (نسخه 1.3.173)
            # تایم‌اوت اتصال روی لینک پرتردد گذرا است؛ کل پروویژنینگ یک بار دیگر تلاش شود (نسخه 1.3.176)
            _is_timeout176 = ("timed out" in str(e).lower() or "timeout" in str(e).lower())
            if _prov_attempt176 == 0 and _is_timeout176:
                await asyncio.sleep(5)
                continue
            await _show_seller_receipts(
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
                pr.reviewed_by_seller_id = seller.id
                db.commit()
    except Exception as e:  # noqa: BLE001 — سرویس فعال شده؛ ثبت نهایی با تأیید دوباره کامل می‌شود
        await _show_seller_receipts(
            update, tg_id,
            notice=f"⚠️ سرویس فعال شد ولی ثبت نهایی رسید #{receipt_id} خطا داد؛ رسید در انتظار ماند و با تأیید دوباره کامل می‌شود:\n{e}")
        return
    expiry = fmt_dt(result.get("expires_at"))
    _uname173 = str(result.get("username") or "")
    _pass173 = str(result.get("password") or "")
    try:
        await common.deliver_account(
            context.bot, user_tg, result,
            intro_text=PAYMENT_APPROVED.format(username=_uname173, expiry=expiry),
            with_credentials=not common.credentials_locked(result))
    except Exception:  # noqa: BLE001 — تحویل کاربر نباید تأیید ثبت‌شده را خراب کند
        pass
    _ok_notice173 = (f"✅ رسید #{receipt_id} تأیید و سرویس مشتری فعال شد.\n"
                     f"نام کاربری: {_uname173}\n🔑 رمز عبور: {_pass173}\nانقضا: {expiry}")
    try:
        await _show_seller_receipts(update, tg_id, notice=_ok_notice173)
    except Exception:  # noqa: BLE001 — خطای نمایش فهرست نباید تأیید انجام‌شده را خطادار نشان دهد
        await safe_edit(q, _ok_notice173, reply_markup=back_only("seller"))


# ---------------------------------------------------------------------------
# روتر Callback سمت کاربر
# ---------------------------------------------------------------------------
async def _notify_identity_request(context, req: dict) -> None:
    """اعلان درخواست تأیید هویت جدید برای پشتیبان فروش و مدیرهای اصلی (نسخه 1.3.155).

    از مسیر «درخواست تأیید هویت از مدیر» در صفحه اکانت و از دکمهٔ «درخواست
    تأیید مدیریت» در نتیجهٔ جستجوی اکانت قبلی (claimidv) مشترکاً استفاده می‌شود.
    """
    _recipients = set()
    if req.get("support_admin_telegram_id"):
        _recipients.add(int(req["support_admin_telegram_id"]))
    _recipients.update(int(x) for x in settings.super_admin_ids)
    with SessionLocal() as db:
        _recipients.update(int(t) for t in db.scalars(select(Admin.telegram_id).where(
            Admin.is_super.is_(True), Admin.is_active.is_(True))).all())
    _kb_idv = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ تأیید هویت و تحویل کانفیگ",
                             callback_data=f"adm:idvok:{req['id']}"),
        InlineKeyboardButton("❌ رد درخواست",
                             callback_data=f"adm:idvno:{req['id']}"),
    ]])
    _idv_text = (
        "🪪 درخواست تأیید هویت جدید\n"
        f"👤 اکانت: {req['username']}\n"
        "این اکانت با جستجو در ربات ثبت شده و کانفیگ/یوزر/پسورد آن قفل است.\n"
        "✅ با تأیید شما، کانفیگ و یوزر/پسورد برای کاربر ارسال می‌شود.")
    for _rtg in _recipients:
        try:
            common.track_sent_message(_rtg, await context.bot.send_message(
                chat_id=_rtg, text=_idv_text, reply_markup=_kb_idv))
        except Exception:  # noqa: BLE001
            continue


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE,
                          data: str, tg_id: int) -> bool:
    q = update.callback_query
    if data == "pv:exit":
        # پشتیبان خروج از حالت نما (مسیر اصلی در روتر main.py است؛ نسخه 1.3.166)
        _pvx = ((context.user_data or {}).get("pv") or {})
        (context.user_data or {}).pop("pv", None)
        clear_state(context)
        from app.bot import admin_handlers as _ah_pvx
        await _ah_pvx.handle_callback(update, context, "admin",
                                      int(_pvx.get("real_tg") or tg_id))
    elif data == "main":
        if (context.user_data or {}).get("pv"):
            await _show_pv_user_home(update, context, tg_id)
        else:
            await show_main(update, tg_id)
    elif data == "buy":
        if _maint_blocked(update, tg_id):
            await _show_maintenance(update)
            return True
        context.user_data["mode"] = "buy"
        context.user_data.pop("renew_acc_id", None)
        context.user_data.pop("use_wallet_balance", None)
        await _show_products(update)
    elif data.startswith("buy:"):
        if _maint_blocked(update, tg_id):
            await _show_maintenance(update)
            return True
        context.user_data["mode"] = "buy"
        context.user_data["buy_pid"] = int(data.split(":")[1])
        await _show_servers(update, context)
    elif data.startswith("renewprod:"):
        context.user_data["buy_pid"] = int(data.split(":")[1])
        await _show_confirm(update, context, tg_id)
    elif data.startswith("reserveprod:"):
        context.user_data["buy_pid"] = int(data.split(":")[1])
        await _show_confirm(update, context, tg_id)
    elif data.startswith("server:"):
        context.user_data["buy_sid"] = int(data.split(":")[1])
        await _show_confirm(update, context, tg_id)
    elif data == "coupon":
        set_state(context, "coupon_code")
        await safe_edit(q, "🎟 کد تخفیف را ارسال کنید:", reply_markup=back_only("main"))
    elif data.startswith("usewallet:"):
        # پاسخ صریح به سؤال «موجودی کیف پول را از مبلغ خرید کم کنم؟» (نسخه 1.3.165)
        context.user_data["use_wallet_balance"] = data.split(":", 1)[1] == "yes"
        await _show_confirm(update, context, tg_id)
    elif data == "usewallet":
        context.user_data["use_wallet_balance"] = not bool(
            context.user_data.get("use_wallet_balance"))
        await _show_confirm(update, context, tg_id)
    elif data in ("pay_wallet", "pay_card"):
        await _finalize_purchase(
            update, context, method="wallet" if data == "pay_wallet" else "card",
            tg_id=tg_id)
    elif data == "renew":
        if _maint_blocked(update, tg_id):
            await _show_maintenance(update)
            return True
        await _show_renew_accounts(update, tg_id)
    elif data.startswith("renewacc:"):
        await _show_renew_products(update, context, int(data.split(":")[1]), tg_id)
    elif data.startswith("resacc:"):
        await _show_reserve_products(update, context, int(data.split(":")[1]), tg_id)
    elif data.startswith("resactok:"):
        _acc_id_r = int(data.split(":")[1])
        try:
            _res_r = await asyncio.to_thread(activate_reserve_package, _acc_id_r, "user", tg_id)
        except (ValueError, MikroTikClientError) as _e_r:
            await safe_edit(q, f"⚠️ فعال‌سازی بسته رزرو انجام نشد: {_e_r}",
                            reply_markup=back_only(f"acc:{_acc_id_r}"))
        else:
            await safe_edit(q, f"✅ بسته رزرو فعال شد!\n"
                            f"📦 محصول جدید: {_res_r.get('activated_product')}\n"
                            f"📅 انقضا: {fmt_dt(_res_r['expires_at'])}\n"
                            "📊 مصرف شما صفر شد و رمزتان تغییر نکرد؛ کافی است یک‌بار وصل مجدد کنید.",
                            reply_markup=back_only(f"acc:{_acc_id_r}"))
    elif data.startswith("resact:"):
        await _show_reserve_activate_confirm(update, tg_id, int(data.split(":")[1]))
    elif data == "wallet":
        await _show_wallet(update, tg_id)
    elif data == "wallet_tx":
        await _show_wallet_tx(update, tg_id)
    elif data == "autorenew_toggle":
        uid = user_id_by_tg(tg_id)
        with SessionLocal() as db:
            u = db.get(User, uid)
            if u:
                u.auto_renew = not bool(u.auto_renew)
                db.commit()
        await _show_wallet(update, tg_id)
    elif data == "charge_card":
        set_state(context, "charge_amount")
        await safe_edit(q,
                        "💳 مبلغ شارژ کیف پول (به تومان) را ارسال کنید:\n"
                        f"حداقل: {toman(settings.wallet_min_charge)} — حداکثر: {toman(settings.wallet_max_charge)}",
                        reply_markup=back_only("wallet"))
    elif data == "copycard":
        # fallback نسخه‌های قدیمی کتابخانه تلگرام بدون دکمه copy_text:
        # شماره کارت در پیام <code> جدا ارسال می‌شود تا با یک ضربه کپی شود.
        try:
            await q.answer("شماره کارت در پیام زیر آماده کپی است")
        except Exception:  # noqa: BLE001 — ممکن است main قبلاً پاسخ داده باشد
            pass
        await context.bot.send_message(
            chat_id=tg_id, text=common.card_copy_text(tg_id), parse_mode="HTML",
            reply_markup=result_keyboard(tg_id, "main"))
    elif data == "accounts":
        await _show_accounts(update, tg_id)
    elif data.startswith("idvreq:"):
        if _maint_blocked(update, tg_id):
            await _show_maintenance(update)
            return True
        acc_id = int(data.split(":")[1])
        try:
            _req, _created = await asyncio.to_thread(
                create_identity_request, acc_id, user_id_by_tg(tg_id))
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"acc:{acc_id}"))
            return True
        if not _created:
            await safe_edit(
                q, "⏳ درخواست تأیید هویت شما قبلاً ارسال شده و منتظر بررسی مدیر است.\n"
                   "پس از تأیید، کانفیگ و یوزر/پسورد همین‌جا تحویل داده می‌شود.",
                reply_markup=back_only(f"acc:{acc_id}"))
            return True
        await _notify_identity_request(context, _req)
        await safe_edit(
            q, "✅ درخواست تأیید هویت شما برای مدیر ارسال شد.\n"
               "پس از تأیید مدیر، کانفیگ و یوزر/پسورد همین‌جا تحویل داده می‌شود؛ "
               "در غیر این صورت پس از ۲ تمدید فعال خواهد شد.",
            reply_markup=result_keyboard(tg_id, f"acc:{acc_id}"))
        return True
    elif data.startswith("accfg:"):
        acc_id = int(data.split(":")[1])
        _acc_card = admin_service.get_account_card(acc_id)
        if _acc_card and common.credentials_locked(_acc_card):
            await safe_edit(q, "🔒 کانفیگ و رمز عبور این اکانت پس از تمدید دوم یا تأیید هویت توسط مدیر تحویل داده می‌شود؛ "
                               "فعلاً فقط امکان تمدید آن فعال است.",
                            reply_markup=back_only(f"acc:{acc_id}"))
            return True
        try:
            result = await asyncio.to_thread(account_config_result, acc_id, user_id_by_tg(tg_id))
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"acc:{acc_id}"))
            return True
        await q.answer("📄 کانفیگ ارسال شد")
        await context.bot.send_document(
            chat_id=tg_id, document=ovpn_document_bytes(result),
            filename=f"{result['username']}.ovpn", caption="📄 فایل کانفیگ OpenVPN شما",
            reply_markup=result_keyboard(tg_id, f"acc:{acc_id}"))
    elif data.startswith("accextra:"):
        acc_id = int(data.split(":")[1])
        try:
            result = await asyncio.to_thread(
                add_extra_account, acc_id, user_id_by_tg(tg_id))
        except (ValueError, MikroTikClientError) as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"acc:{acc_id}"))
            return True
        await _account_action_done(update, context, tg_id, acc_id,
                                   f"✅ اکانت اضافی ساخته شد!\nنام کاربری: {result['username']}",
                                   doc_result=result)
    elif data.startswith("accextradel:"):
        acc_id = int(data.split(":")[1])
        try:
            await asyncio.to_thread(delete_extra_account, acc_id, user_id_by_tg(tg_id))
        except (ValueError, MikroTikClientError) as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only(f"acc:{acc_id}"))
            return True
        await safe_edit(q, "✅ اکانت اضافی حذف شد.", reply_markup=back_only("accounts"))
    elif data.startswith("acc:"):
        await _show_account_detail(update, tg_id, int(data.split(":")[1]))
    elif data == "referral":
        await _show_referral(update, context, tg_id)
    elif data.startswith("refpickmt:"):
        # انتخاب معرف از کاربران زنده میکروتیک توسط کاربر (نسخه 1.3.164)
        _uid164 = user_id_by_tg(tg_id)
        _pp164 = data.split(":", 2)
        _ok164, _msg164 = referral_svc.user_set_referrer_to_mikrotik_user(
            _uid164, int(_pp164[1]), _pp164[2] if len(_pp164) > 2 else "")
        clear_state(context)
        if _ok164:
            await safe_edit(q, "✅ معرف شما ثبت شد.",
                            reply_markup=result_keyboard(tg_id, "referral"))
        else:
            await safe_edit(q, f"⚠️ {_msg164}"
                            + ("" if "مدیریت" in _msg164 else
                               "؛ اگر معرف شما قبلاً ثبت شده، تغییر آن فقط توسط مدیریت انجام می‌شود."),
                            reply_markup=result_keyboard(tg_id, "referral"))
        return True
    elif data.startswith("refpick:"):
        # انتخاب معرف از لیست نتایج جستجوی کاربر (نسخه 1.3.162)؛ تغییر بعدی فقط با مدیریت
        _uid162 = user_id_by_tg(tg_id)
        _ok162 = referral_svc.set_referrer_by_telegram_id(
            _uid162, int(data.split(":")[1]))
        clear_state(context)
        if _ok162:
            await safe_edit(q, "✅ معرف شما ثبت شد.",
                            reply_markup=result_keyboard(tg_id, "referral"))
        else:
            await safe_edit(q, "⚠️ ثبت معرف انجام نشد؛ اگر معرف شما قبلاً ثبت شده باشد، "
                            "تغییر آن فقط توسط مدیریت انجام می‌شود.",
                            reply_markup=result_keyboard(tg_id, "referral"))
        return True
    elif data == "setref":
        # ثبت معرف (فقط وقتی هنوز معرف ندارد) از پنل معرفی — بعداً فقط مدیریت عوض می‌کند (نسخه 1.3.162)
        _uid162 = user_id_by_tg(tg_id)
        with SessionLocal() as _db162:
            _me162 = _db162.get(User, _uid162) if _uid162 else None
            _has_ref162 = bool(_me162 and _me162.referrer_id)
        if _has_ref162:
            await safe_edit(q, "🎁 معرف شما قبلاً ثبت شده است و فقط توسط مدیریت قابل تغییر است.",
                            reply_markup=back_only("referral"))
            return True
        set_state(context, "ref_ask")
        await safe_edit(q, "👤 نام کاربری تلگرام (مثلاً @username)، شماره موبایل یا بخشی از نام معرفتان را ارسال کنید:\n"
                        "اگر چند کاربر پیدا شود، از لیست انتخاب می‌کنید.",
                        reply_markup=back_only("referral"))
        return True
    elif data.startswith("ref:"):
        _uid = user_id_by_tg(tg_id)
        if data == "ref:yes":
            set_state(context, "ref_ask")
            await safe_edit(q, "👤 نام کاربری تلگرام (مثلاً @username) یا شماره موبایل معرفتان را ارسال کنید:\n"
                            "بخشی از نام را هم بفرستید تا از لیست انتخاب کنید.",
                            reply_markup=back_only("main"))
        else:  # ref:no / ref:later
            if _uid:
                referral_svc.mark_prompted(_uid)
            clear_state(context)
            await show_main(update, tg_id)
    elif data == "setphone":
        set_state(context, "set_phone")
        await safe_edit(q, "📱 شماره موبایل خود را ارسال کنید (مثلاً 09123456789):",
                        reply_markup=back_only("referral"))
    elif data == "test":
        await _give_test(update, context, tg_id)
    elif data == "tutorials":
        await _show_tutorials_os(update)
    elif data.startswith("tutshow:"):
        await _show_tutorial(update, context, int(data.split(":")[1]))
    elif data.startswith("tut:"):
        await _show_tutorials_list(update, context, data.split(":", 1)[1])
    elif data in ("support", "tickets"):
        await _show_my_tickets(update, tg_id)
    elif data == "ticket_new":
        set_state(context, "ticket_subject")
        await safe_edit(q, "🎫 موضوع تیکت را ارسال کنید:", reply_markup=back_only("tickets"))
    elif data.startswith("ticket_reply:"):
        set_state(context, "ticket_reply", ticket_id=int(data.split(":")[1]))
        await safe_edit(q, "✉️ متن پاسخ خود را ارسال کنید:", reply_markup=back_only("tickets"))
    elif data.startswith("ticket_escalate:"):
        _tid = int(data.split(":")[1])
        _uid = user_id_by_tg(tg_id)
        try:
            _tk = admin_service.escalate_ticket(_tid, _uid)
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only("tickets"))
            return True
        _assigned = (_tk["assigned_admin"]["display_name"]
                     if _tk.get("assigned_admin") else "ندارد")
        await _notify_ticket_recipients(
            context, _tid,
            f"🚨 تیکت { _tk['tracking_no']} توسط کاربر به مدیر اصلی ارجاع شد.\n"
            f"پشتیبان فروش: {_assigned}\nموضوع: {_tk['subject']}")
        await safe_edit(q, "🚨 تیکت شما به مدیر اصلی ارجاع شد و ایشان در جریان قرار گرفت.",
                        reply_markup=result_keyboard(tg_id, f"myticket:{_tid}"))
    elif data.startswith("myticket:"):
        await _show_ticket(update, tg_id, int(data.split(":")[1]))
    elif data.startswith("claimpick:"):
        _uid = user_id_by_tg(tg_id)
        try:
            _r = claim_unclaimed_account(_uid, int(data.split(":")[1]))
        except ValueError as e:
            await safe_edit(q, f"⚠️ {e}", reply_markup=back_only("main"))
            return True
        await safe_edit(q, f"✅ اکانت {_r['username']} به حساب شما ثبت شد.\n"
                           "🔒 تا انجام ۲ تمدید یا تأیید هویت توسط مدیر، کانفیگ و رمز عبور نمایش داده نمی‌شود و فقط امکان تمدید فعال است.\n"
                           "از بخش «اکانت‌های من» می‌توانید اکانت را تمدید کنید یا «درخواست تأیید هویت» بفرستید.",
                        reply_markup=result_keyboard(tg_id, "accounts"))
    elif data.startswith("claimidv:"):
        # ثبت اکانت پیدا‌شده + ارسال درخواست تأیید مدیریت در یک ضربه، از همان نتیجهٔ جستجو (نسخه 1.3.155)
        if _maint_blocked(update, tg_id):
            await _show_maintenance(update)
            return True
        _uid155 = user_id_by_tg(tg_id)
        _acc155_id = int(data.split(":")[1])
        try:
            _r155 = claim_unclaimed_account(_uid155, _acc155_id)
        except ValueError as e:
            # اگر اکانت قبلاً توسط همین کاربر ثبت شده باشد، فقط درخواست تأیید هویت فرستاده می‌شود
            with SessionLocal() as _db155:
                _acc155 = _db155.get(UserAccount, _acc155_id)
                _mine155 = bool(_acc155 and _acc155.user_id == _uid155)
                _uname155 = _acc155.username if _acc155 else ""
            if not _mine155:
                await safe_edit(q, f"⚠️ {e}", reply_markup=back_only("main"))
                return True
            _r155 = {"username": _uname155}
        try:
            _req155, _created155 = await asyncio.to_thread(
                create_identity_request, _acc155_id, _uid155)
        except ValueError as e:
            await safe_edit(q, f"✅ اکانت {_r155['username']} به حساب شما ثبت شد.\n⚠️ {e}",
                            reply_markup=result_keyboard(tg_id, "accounts"))
            return True
        if _created155:
            await _notify_identity_request(context, _req155)
            _msg155 = ("✅ اکانت به حساب شما ثبت شد و درخواست تأیید مدیریت برای مدیر ارسال گردید.\n"
                       "پس از تأیید مدیر، کانفیگ و یوزر/پسورد همین‌جا تحویل داده می‌شود؛ "
                       "در غیر این صورت پس از ۲ تمدید فعال خواهد شد.")
        else:
            _msg155 = ("✅ اکانت به حساب شما ثبت شد.\n"
                       "⏳ درخواست تأیید هویت شما قبلاً ارسال شده و منتظر بررسی مدیر است.\n"
                       "پس از تأیید، کانفیگ و یوزر/پسورد همین‌جا تحویل داده می‌شود.")
        await safe_edit(q, _msg155,
                        reply_markup=result_keyboard(tg_id, f"acc:{_acc155_id}"))
        return True
    elif data == "claim":
        set_state(context, "claim_username")
        await safe_edit(q,
                        "🔑 ثبت اکانت قبلی\n\nبخشی از نام کاربری OpenVPN قبلی خود را ارسال کنید تا اکانتتان جستجو شود:\n"
                        "(کانفیگ و رمز عبور تا بعد از ۲ بار تمدید یا تأیید هویت توسط مدیر تحویل داده نمی‌شود؛ فقط امکان تمدید فعال است.)",
                        reply_markup=back_only("main"))
    elif data == "help":
        await safe_edit(q, common.help_text(), reply_markup=back_only("main"))
    elif data == "seller":
        await _show_seller_panel(update, tg_id)
    elif data == "seller_receipts":
        await _show_seller_receipts(update, tg_id)
    elif data == "seller_link":
        await _show_seller_link(update, context, tg_id)
    elif data.startswith("sellerrec:"):
        _parts = data.split(":")
        await _review_seller_receipt(update, context, int(_parts[1]), _parts[2], tg_id)
    else:
        return False
    return True


# ---------------------------------------------------------------------------
# روتر پیام متنی سمت کاربر
# ---------------------------------------------------------------------------
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE,
                      state: dict, text: str) -> bool:
    kind = state.get("kind")
    tg_id = _pv_tg(context, update.effective_user.id)
    uid = user_id_by_tg(tg_id)

    if kind == "ref_ask":
        ok, msg = referral_svc.set_referrer_by_identifier(uid, common.en_digits(text))
        if ok:
            clear_state(context)
            await update.message.reply_text(f"✅ {msg}", reply_markup=result_keyboard(tg_id, "main"))
            return True
        if "قبلاً ثبت شده" in msg:
            # تغییر معرف فقط با مدیریت است (نسخه 1.3.162)
            clear_state(context)
            await update.message.reply_text(
                f"⚠️ {msg}\nتغییر معرف فقط توسط مدیریت انجام می‌شود.",
                reply_markup=result_keyboard(tg_id, "referral"))
            return True
        # جستجو بین همه کاربران یکجا: ربات + میکروتیک (نسخه 1.3.164)
        _res162 = referral_svc.search_all_users_for_ref(text, exclude_user_id=uid)
        _rows162 = [[(f"👤 {c['first_name']} {c['last_name']} "
                      f"(@{c['username'] or '—'} — #{c['telegram_id']})",
                      f"refpick:{c['telegram_id']}")]
                    for c in _res162.get("bot_users") or []]
        _rows162 += [[(f"🛰 {m['username']} — {m['server_name']}",
                       f"refpickmt:{m['server_id']}:{m['username']}")]
                     for m in _res162.get("mikrotik_users") or []]
        if _rows162:
            await update.message.reply_text(
                "🔍 معرف را از لیست زیر انتخاب کنید:",
                reply_markup=menu(_rows162, "main"))
            return True
        await update.message.reply_text(f"⚠️ {msg}\nدوباره تلاش کنید یا یکی از دکمه‌های زیر را بزنید:",
                                        reply_markup=referral_prompt_keyboard())
        return True

    if kind == "set_phone":
        clear_state(context)
        ok, msg = referral_svc.set_own_phone(uid, common.en_digits(text))
        await update.message.reply_text(("✅ " if ok else "⚠️ ") + msg,
                                        reply_markup=result_keyboard(tg_id, "referral"))
        return True

    if kind == "charge_amount":
        clear_state(context)
        raw = common.en_digits(text).replace(",", "").replace("٬", "").strip()
        try:
            amount = int(raw) * 10
        except ValueError:
            await update.message.reply_text("⚠️ مبلغ باید عدد باشد.",
                                            reply_markup=result_keyboard(tg_id, "wallet"))
            return True
        if not (settings.wallet_min_charge <= amount <= settings.wallet_max_charge):
            await update.message.reply_text(
                f"⚠️ مبلغ باید بین {toman(settings.wallet_min_charge)} و "
                f"{toman(settings.wallet_max_charge)} باشد.",
                reply_markup=result_keyboard(tg_id, "wallet"))
            return True
        order = create_wallet_charge_order(uid, amount)
        await update.message.reply_text(
            card_payment_lines(amount, tg_id) + f"\n\nشماره سفارش: {order.id}\n"
            "پس از تأیید مدیر، کیف پول شارژ می‌شود.",
            reply_markup=common.card_copy_keyboard("wallet", tg_id), parse_mode="HTML")
        return True

    if kind == "coupon_code":
        clear_state(context)
        context.user_data["coupon_code"] = text.strip().upper()
        await update.message.reply_text(
            "🎟 کد تخفیف ثبت شد. برای تکمیل خرید، روش پرداخت را انتخاب کنید:",
            reply_markup=menu([
                [("💳 پرداخت از کیف پول", "pay_wallet"), ("🏦 کارت به کارت", "pay_card")],
            ], "main"))
        return True

    if kind == "ticket_subject":
        set_state(context, "ticket_text", subject=text.strip()[:200])
        await update.message.reply_text("🎫 متن پیام تیکت را ارسال کنید:",
                                        reply_markup=result_keyboard(tg_id, "tickets"))
        return True

    if kind == "ticket_text":
        subject = state.get("subject", "تیکت پشتیبانی")
        clear_state(context)
        t = admin_service.create_ticket(uid, subject, text)
        _tk = admin_service.get_ticket(t["id"]) or {}
        _assigned = (_tk.get("assigned_admin") or {}).get("display_name")
        await _notify_ticket_recipients(
            context, t["id"],
            f"🎫 تیکت جدید {t['tracking_no']}\nموضوع: {subject}"
            + (f"\nمسئول پاسخ‌گویی: {_assigned}" if _assigned else ""))
        _dest = f"پشتیبان فروش شما ({_assigned})" if _assigned else "مدیر اصلی"
        await update.message.reply_text(
            f"✅ تیکت شما ثبت شد.\nشماره پیگیری: {t['tracking_no']}\n"
            f"گیرنده: {_dest}",
            reply_markup=result_keyboard(tg_id, "tickets"))
        return True

    if kind == "ticket_reply":
        ticket_id = int(state.get("ticket_id") or 0)
        clear_state(context)
        tk = admin_service.get_ticket(ticket_id)
        if tk and tk["user_id"] == uid:
            admin_service.add_ticket_message(ticket_id, "user", text)
            await _notify_ticket_recipients(
                context, ticket_id, f"🎫 پاسخ جدید روی تیکت {tk['tracking_no']}")
            await update.message.reply_text("✅ پاسخ شما ارسال شد.",
                    reply_markup=result_keyboard(tg_id, f"myticket:{ticket_id}"))
        else:
            await update.message.reply_text("⚠️ تیکت یافت نشد.",
                                            reply_markup=result_keyboard(tg_id, "tickets"))
        return True

    if kind == "claim_username":
        # کاربر تازه‌وارد اکانت قبلی‌اش را با بخشی از نام کاربری جستجو می‌کند؛
        # اکانت‌های پیدا‌شده (به‌جز اکانت‌های خود کاربر) برای انتخاب نشان داده می‌شوند و
        # تحویل کانفیگ/رمز آن‌ها تا ۲ تمدید موفق بعد از ثبت قفل می‌ماند.
        clear_state(context)
        _found = admin_service.search_accounts_for_claim(text.strip(), tg_id)
        if not _found:
            await update.message.reply_text(
                "⚠️ اکانتی با این نام کاربری پیدا نشد. "
                "بخش دیگری از نام کاربری را امتحان کنید یا دوباره از «ثبت اکانت قبلی» شروع کنید.",
                reply_markup=result_keyboard(tg_id, "main"))
            return True
        # کنار هر اکانت دو دکمه: ثبت اکانت، یا ثبت + درخواست تأیید مدیریت در یک ضربه (نسخه 1.3.155)
        _rows155 = [[(f"👤 {a['username']} — {a['server_name']}", f"claimpick:{a['account_id']}"),
                     ("🪪 درخواست تأیید مدیریت", f"claimidv:{a['account_id']}")]
                    for a in _found]
        await update.message.reply_text(
            "🔍 اکانت خود را از لیست زیر انتخاب کنید:\n"
            "👤 = فقط ثبت اکانت به حساب شما. 🪪 = ثبت + ارسال درخواست تأیید مدیریت (بازشدن قفل کانفیگ با تأیید مدیر).\n"
            "🔒 بدون تأیید مدیر، تا انجام ۲ تمدید کانفیگ و رمز عبور تحویل داده نمی‌شود و فقط امکان تمدید فعال است.",
            reply_markup=menu(_rows155, "main"))
        return True

    if kind == "claim_code":
        username = state.get("username", "")
        clear_state(context)
        try:
            r = claim_account(uid, username, text.strip())
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}",
                                            reply_markup=result_keyboard(tg_id, "main"))
            return True
        await update.message.reply_text(
            f"✅ اکانت {r['username']} با موفقیت به حساب شما ثبت شد.\n"
            "از بخش «اکانت‌های من» قابل مشاهده است.", reply_markup=result_keyboard(tg_id, "accounts"))
        return True

    return False
