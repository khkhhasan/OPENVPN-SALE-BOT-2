"""مدیریت سفارش‌ها: جلوگیری از فروش مضاعف، ثبت مالکیت، اسنپ‌شات پورسانت."""
from __future__ import annotations
import hashlib
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, func
from app.database import SessionLocal
from app.models import (
    Admin, Order, Product, User, Seller, Commission, AuditLog, UserAccount,
    Coupon, SystemSetting, WalletTransaction,
)


def _idempotency(user_id: int, product_id: int, fingerprint: str) -> str:
    raw = f"{user_id}:{product_id}:{fingerprint}:{int(time.time() // 30)}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _aware_dt(dt):
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def create_order(
    user_id: int,
    product_id: int,
    payment_method: str = "wallet",
    fingerprint: str = "",
    coupon_id: Optional[int] = None,
    seller_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
    server_id: Optional[int] = None,
    account_id: Optional[int] = None,
    coupon_code: Optional[str] = None,
) -> Order:
    """ایجاد سفارش با جلوگیری از ثبت تکراری (فروش مضاعف).

    - idempotency_key یکتا است؛ تلاش مجدد با کلید یکسان سفارش قبلی را برمی‌گرداند.
    - اطلاعات فروشنده و معرف در زمان سفارش ثبت می‌شود (پایدار در تمدیدها).
    - نرخ پورسانت به‌صورت Snapshot ذخیره می‌شود.
    """
    key = idempotency_key or _idempotency(user_id, product_id, fingerprint)

    with SessionLocal() as db:
        existing = db.scalar(select(Order).where(Order.idempotency_key == key))
        if existing:
            return existing  # جلوگیری از سفارش تکراری

        product = db.get(Product, product_id)
        if not product or not product.is_active:
            raise ValueError("محصول نامعتبر یا غیرفعال است")

        amount = product.price
        discount = 0
        resolved_coupon_id = coupon_id
        if coupon_code:
            cp = db.scalar(select(Coupon).where(
                Coupon.code == coupon_code.strip().upper()))
            if not cp or not cp.active:
                raise ValueError("کد تخفیف نامعتبر است")
            if cp.expires_at and _aware_dt(cp.expires_at) <= datetime.now(timezone.utc):
                raise ValueError("کد تخفیف منقضی شده است")
            if cp.max_uses and (cp.used or 0) >= cp.max_uses:
                raise ValueError("ظرفیت کد تخفیف تکمیل شده است")
            if amount < (cp.min_amount or 0):
                raise ValueError("حداقل مبلغ استفاده از کد تخفیف رعایت نشده است")
            discount = int(amount * cp.percent / 100) if cp.percent else int(cp.fixed or 0)
            discount = min(discount, amount)
            amount -= discount
            resolved_coupon_id = cp.id

        # تعیین فروشنده (اولویت: پارامتر صریح، سپس معرف)
        referrer_id = db.scalar(select(User.referrer_id).where(User.id == user_id))
        support_admin_id = db.scalar(select(User.support_admin_id).where(User.id == user_id))
        is_renewal = account_id is not None

        # بازگشت معرف خریدار به کیف پول (سراسری — نسخه 1.3.94؛ تصریح در 1.3.165):
        # «تخفیف مستقیم» نیست و از مبلغ همین خرید کم نمی‌شود؛
        # پس از پرداخت موفق، معادل آن به کیف پول خریدار واریز می‌گردد تا در خرید
        # بعدی (به اختیار خودش) از مبلغ کل کسر شود. مبلغ اینجا فقط برای اسنپ‌شات است.
        # تخفیف علاوه بر خریدارِ دارای معرف، به خریدارِ دارای پشتیبان فروش
        # (مدیر میانی) هم تعلق می‌گیرد — در تمدید از 1.3.95 و از 1.3.111 در خرید اول هم.
        from app.services import referral as referral_svc
        _discount_eligible = bool(referrer_id) or bool(support_admin_id)
        ref_discount_pct = referral_svc.discount_percent() if _discount_eligible else 0.0
        ref_discount = int(amount * ref_discount_pct / 100) if ref_discount_pct else 0
        ref_discount = min(ref_discount, amount)

        # پاداش مدیر میانی (پشتیبان فروش) و تقسیم آن با معرف (نسخه 1.3.97):
        # - خرید اول: اگر معرف غیر از مدیر میانی باشد، پاداش بین معرف و مدیر
        #   میانی نصف‌نصف تقسیم می‌شود. مدیر میانیِ خرید اول ممکن است هنگام
        #   ساخت سفارش معلوم نباشد (با تأیید پرداخت کارت مشخص می‌شود)، پس
        #   تقسیم خرید اول در زمان تسویه (settle_commissions) انجام می‌گردد و
        #   اینجا پورسانت معرف کامل ثبت می‌شود.
        # - همه تمدیدها: اگر مدیر میانی باشد و معرف کس دیگری باشد، معرف دیگر
        #   پاداشی نمی‌گیرد و کل درصد پاداش به مدیر میانی می‌رسد.
        # - اگر مدیر میانی نباشد، معرف روی تمدیدها هم کل درصد را می‌گیرد؛ اگر
        #   معرف نباشد ولی مدیر میانی باشد، کل درصد روی تمدید به مدیر میانی می‌رسد.
        # - اگر معرفِ کاربر همان مدیر میانی باشد، فقط یک پاداش کامل پرداخت می‌شود.
        _reward_pct = referral_svc.reward_percent()
        referrer_reward_pct = _reward_pct if referrer_id else 0.0
        support_reward_pct = 0.0
        support_reward_user_id = None
        prior_paid_renewals = 0
        if is_renewal:
            prior_paid_renewals = db.scalar(select(func.count(Order.id)).where(
                Order.account_id == account_id,
                Order.status.in_(["paid", "completed"]))) or 0
            if support_admin_id:
                _sa_tg = db.scalar(select(Admin.telegram_id).where(
                    Admin.id == support_admin_id, Admin.is_active.is_(True)))
                _sa_user_id = db.scalar(select(User.id).where(
                    User.telegram_id == _sa_tg)) if _sa_tg else None
                if (_sa_user_id and _sa_user_id != user_id
                        and _sa_user_id != referrer_id):
                    support_reward_user_id = _sa_user_id
                    support_reward_pct = _reward_pct
                    if referrer_id:
                        referrer_reward_pct = 0.0
        if seller_id is None and referrer_id:
            seller = db.scalar(select(Seller).where(
                Seller.telegram_id == db.scalar(
                    select(User.telegram_id).where(User.id == referrer_id)
                )
            ))
            seller_id = seller.id if seller else None

        # بازگشت درصدی مبلغ تمدید به کیف پول خریدارِ بدون معرف (نسخه 1.3.156):
        # درصد از تنظیم سراسری مدیر (renewal_cashback_percent) خوانده و در
        # اسنپ‌شات سفارش ثبت می‌شود؛ پس از پرداخت موفق در settle_commissions
        # به کیف پول خریدار واریز می‌گردد تا در خرید بعدی از مبلغ کسر شود.
        renewal_cashback_pct = 0.0
        renewal_cashback_amount = 0
        if is_renewal and not referrer_id:
            _cb_raw156 = db.scalar(select(SystemSetting.value).where(
                SystemSetting.key == "renewal_cashback_percent"))
            try:
                renewal_cashback_pct = float(_cb_raw156 or 0)
            except (TypeError, ValueError):
                renewal_cashback_pct = 0.0
            if not (0 < renewal_cashback_pct <= 100):
                renewal_cashback_pct = 0.0
            if renewal_cashback_pct:
                renewal_cashback_amount = min(
                    int(amount * renewal_cashback_pct / 100), amount)

        # اسنپ‌شات پورسانت (پورسانت معرف سراسری است، نه روی محصول — نسخه 1.2)
        snapshot = {
            "product_commission_rate": product.commission_rate,  # قدیمی، فقط برای سازگاری تاریخچه
            "seller_id": seller_id,
            "referrer_id": referrer_id,
            "referral_reward_percent": referrer_reward_pct,
            "full_reward_percent": _reward_pct,
            "referral_discount_percent": ref_discount_pct,
            "referral_discount_amount": ref_discount,
            "is_renewal": is_renewal,
            "prior_paid_renewals": prior_paid_renewals,
            "support_admin_id": support_admin_id,
            "support_renewal_reward_percent": support_reward_pct,
            "support_reward_user_id": support_reward_user_id,
            "renewal_cashback_percent": renewal_cashback_pct,
            "renewal_cashback_amount": renewal_cashback_amount,
            "original_price": product.price,
            "discount": discount,
            "coupon_code": coupon_code,
        }

        order = Order(
            user_id=user_id,
            product_id=product_id,
            account_id=account_id,
            server_id=server_id,
            amount=amount,
            payment_method=payment_method,
            status="pending" if payment_method == "wallet" else "awaiting_receipt",
            seller_id=seller_id,
            referrer_id=referrer_id,
            coupon_id=resolved_coupon_id,
            commission_snapshot=snapshot,
            idempotency_key=key,
        )
        db.add(order)
        db.flush()

        # ثبت پورسانت (Snapshot - غیرقابل تغییر بعدی)
        _record_commissions(db, order, product)

        db.add(AuditLog(
            actor_type="user", actor_id=user_id, action="order_create",
            entity="order", entity_id=order.id,
            detail={"product": product.name, "amount": amount, "method": payment_method},
        ))
        db.commit()
        db.refresh(order)
        return order


def create_wallet_charge_order(user_id: int, amount: int) -> Order:
    """سفارش شارژ کیف پول با کارت‌به‌کارت (بدون محصول؛ فقط برای رسید و تأیید مدیر)."""
    if amount <= 0:
        raise ValueError("مبلغ نامعتبر است")
    with SessionLocal() as db:
        order = Order(
            user_id=user_id, product_id=None, amount=amount,
            payment_method="card", status="awaiting_receipt",
            commission_snapshot={},
        )
        db.add(order)
        db.flush()
        db.add(AuditLog(
            actor_type="user", actor_id=user_id, action="wallet_charge_request",
            entity="order", entity_id=order.id, detail={"amount": amount},
        ))
        db.commit()
        db.refresh(order)
        return order


def _record_commissions(db, order: Order, product: Product) -> None:
    snap = order.commission_snapshot or {}
    # پورسانت فروشنده
    if snap.get("seller_id"):
        seller = db.get(Seller, snap["seller_id"])
        rate = seller.commission_rate if seller else 0.0
        if rate > 0:
            db.add(Commission(
                order_id=order.id, beneficiary_seller_id=seller.id,
                type="seller", rate=rate,
                amount=int(order.amount * rate / 100),
                status="pending",
            ))
    # پورسانت معرف (کاربر) — نرخ سراسری اسنپ‌شات‌شده در زمان سفارش (نسخه 1.2)
    referral_on = db.scalar(select(SystemSetting.value).where(
        SystemSetting.key == "referral_enabled"))
    rate = float(snap.get("referral_reward_percent") or 0.0)
    if referral_on != "false" and snap.get("referrer_id") and rate > 0:
        db.add(Commission(
            order_id=order.id, beneficiary_user_id=snap["referrer_id"],
            type="referrer", rate=rate,
            amount=int(order.amount * rate / 100),
            status="pending",
        ))
    # پاداش مدیر میانی (پشتیبان فروش) به ازای تمدید — نسخه 1.3.95
    _srate = float(snap.get("support_renewal_reward_percent") or 0.0)
    if (referral_on != "false" and snap.get("is_renewal")
            and snap.get("support_reward_user_id") and _srate > 0):
        db.add(Commission(
            order_id=order.id, beneficiary_user_id=snap["support_reward_user_id"],
            type="support_renewal", rate=_srate,
            amount=int(order.amount * _srate / 100),
            status="pending",
        ))


def mark_paid(order_id: int, paid_by: Optional[int] = None) -> Order:
    """ثبت پرداخت قطعی + افزایش مصرف کوپن + بروزرسانی آمار + تسویه پورسانت.

    اگر پرداخت توسط یک مدیر نهایی شده باشد (paid_by = آیدی تلگرام مدیر)،
    همان مدیر به‌عنوان پشتیبان فروش روی سفارش و کاربر ثبت می‌شود؛ بنابراین
    کاربر در بخش پشتیبانی مستقیم به مدیر فروشنده خودش وصل می‌شود و مدیران
    دیگر او را در فهرست کاربران خود نمی‌بینند.
    """
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if not order:
            raise ValueError("سفارش یافت نشد")

        support_admin = None
        if paid_by:
            support_admin = db.scalar(select(Admin).where(
                Admin.telegram_id == paid_by, Admin.is_active.is_(True)))
            if support_admin is None:  # سازگاری با فراخوانی‌هایی که شناسه داخلی مدیر را می‌دهند
                support_admin = db.scalar(select(Admin).where(
                    Admin.id == paid_by, Admin.is_active.is_(True)))

        if order.status == "paid":
            # بازیابی امن انتساب پشتیبان در فراخوانی تکراری/race؛ انتساب قبلی هرگز عوض نمی‌شود.
            if support_admin and not order.support_admin_id:
                order.support_admin_id = support_admin.id
                buyer = db.get(User, order.user_id)
                if buyer:
                    buyer.support_admin_id = support_admin.id
                db.commit()
            db.expunge(order)
            db.close()
            # اگر تسویهٔ بار اول خطا داده باشد، فراخوانی تکراری آن را کامل می‌کند (نسخه 1.3.173)
            settle_commissions(order_id)
            return order

        order.status = "paid"
        order.paid_at = datetime.now(timezone.utc)
        if support_admin:
            order.support_admin_id = support_admin.id
        if order.coupon_id:
            cp = db.get(Coupon, order.coupon_id)
            if cp:
                cp.used = (cp.used or 0) + 1
        user = db.get(User, order.user_id)
        if user:
            user.total_purchases += order.amount
            if support_admin:
                user.support_admin_id = support_admin.id
        if order.seller_id:
            seller = db.get(Seller, order.seller_id)
            if seller:
                seller.total_sales += order.amount
                seller.customer_count = db.scalar(
                    select(func.count(User.id)).where(User.referrer_id.in_(
                        select(User.id).where(User.telegram_id == seller.telegram_id)
                    ))
                ) or seller.customer_count
        db.add(AuditLog(
            actor_type="admin" if support_admin else "system",
            actor_id=paid_by, action="order_paid",
            entity="order", entity_id=order.id,
            detail={
                "method": order.payment_method,
                "support_admin_id": support_admin.id if support_admin else None,
                "support_admin_tg": support_admin.telegram_id if support_admin else None,
            },
        ))
        db.commit()
        db.refresh(order)
        db.expunge(order)
    settle_commissions(order_id)
    return order


def _split_first_purchase_reward(order_id: int) -> None:
    """تقسیم نصف‌نصف پاداش خرید اول بین معرف و مدیر میانی (نسخه 1.3.97).

    مدیر میانیِ خرید اول ممکن است هنگام ساخت سفارش معلوم نباشد (در پرداخت
    کارت‌به‌کارت با تأیید مدیر مشخص می‌شود)، پس اینجا در زمان تسویه، اگر
    پشتیبان فروش نهاییِ سفارش غیر از معرف و غیر از خریدار باشد، پورسانت
    معرفِ در انتظار نصف می‌شود و نصف دیگر به‌عنوان پورسانت مدیر میانی ثبت
    می‌گردد. یک‌بار انجام می‌شود (وجود رکورد support_reward یعنی انجام شده).
    """
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if not order or order.product_id is None or order.account_id is not None:
            return  # فقط خرید اولِ محصول
        snap = order.commission_snapshot or {}
        referrer_id = snap.get("referrer_id") or order.referrer_id
        if not referrer_id:
            return
        already = db.scalar(select(Commission.id).where(
            Commission.order_id == order_id, Commission.type == "support_reward"))
        if already:
            return
        ref_comm = db.scalar(select(Commission).where(
            Commission.order_id == order_id, Commission.type == "referrer",
            Commission.status == "pending"))
        if not ref_comm:
            return
        support_admin_id = order.support_admin_id or snap.get("support_admin_id")
        if not support_admin_id:
            return
        sa_tg = db.scalar(select(Admin.telegram_id).where(
            Admin.id == support_admin_id, Admin.is_active.is_(True)))
        sa_user_id = db.scalar(select(User.id).where(
            User.telegram_id == sa_tg)) if sa_tg else None
        if not sa_user_id or sa_user_id == referrer_id or sa_user_id == order.user_id:
            return
        full = int(ref_comm.amount)
        half = full // 2
        if half <= 0:
            return
        _full_rate = float(snap.get("full_reward_percent")
                           or snap.get("referral_reward_percent") or 0.0)
        ref_comm.amount = half
        ref_comm.rate = float(ref_comm.rate or 0.0) / 2
        db.add(Commission(
            order_id=order_id, beneficiary_user_id=sa_user_id,
            type="support_reward", rate=_full_rate / 2,
            amount=full - half, status="pending"))
        db.add(AuditLog(
            actor_type="system", action="first_buy_reward_split",
            entity="order", entity_id=order_id,
            detail={"referrer_user_id": referrer_id, "support_user_id": sa_user_id,
                    "full_amount": full, "referrer_amount": half,
                    "support_amount": full - half}))
        db.commit()


def _send_telegram_text157(tg_id, text: str) -> None:
    """ارسال پیام تلگرام از لایه سرویس، فقط برای اعلان هدیه دعوت (نسخه 1.3.157)."""
    try:
        from app.config import settings as _settings157
        import httpx as _httpx157
        _token = _settings157.telegram_bot_token
        if not _token or not tg_id:
            return
        _httpx157.post(f"https://api.telegram.org/bot{_token}/sendMessage",
                       json={"chat_id": int(tg_id), "text": text}, timeout=5)
    except Exception:  # noqa: BLE001
        pass


def _check_invite_gifts157(referrer_id) -> None:
    """اعطای هدیه‌های دعوت عقب‌افتادهٔ معرف (نسخه 1.3.157).

    دو milestone: هر ۵ دعوت‌شدهٔ خریدکننده یک هدیه، و هر
    renewal_gift_every() تمدید مجموع دعوت‌شده‌ها یک هدیهٔ دوباره. هدیه =
    یک ماه پلن ۳۰ گیگ رایگان در رزرو اکانت معرف + اعلان تلگرامی «هدیه
    دعوت‌های شما». تعداد هدیه‌های داده‌شده از AuditLog شمرده می‌شود.
    """
    if not referrer_id:
        return
    from app.services.provisioning import grant_invite_gift_reserve
    from app.services import referral as _referral157
    with SessionLocal() as db:
        _purchasers = db.scalar(select(func.count(func.distinct(Order.user_id))).where(
            Order.referrer_id == referrer_id, Order.status.in_(["paid", "completed"]),
            Order.product_id.is_not(None))) or 0
        _renewals = db.scalar(select(func.count(Order.id)).where(
            Order.referrer_id == referrer_id, Order.status.in_(["paid", "completed"]),
            Order.account_id.is_not(None))) or 0
        _gifts_all = db.scalars(select(AuditLog).where(
            AuditLog.action == "invite_gift_granted")).all()
    _gifts = [g for g in _gifts_all
              if (g.detail or {}).get("referrer_user_id") == referrer_id]
    _exp_p = int(_purchasers) // 5
    _thr = _referral157.renewal_gift_every()
    _exp_r = int(_renewals) // _thr if _thr > 0 else 0
    _granted157: list = []
    _done_p = sum(1 for g in _gifts if (g.detail or {}).get("kind") == "purchases")
    for _ms in range(_done_p + 1, _exp_p + 1):
        _res = grant_invite_gift_reserve(referrer_id, "purchases", _ms * 5)
        if not _res:
            break
        _granted157.append(_res)
    _done_r = sum(1 for g in _gifts if (g.detail or {}).get("kind") == "renewals")
    for _ms in range(_done_r + 1, _exp_r + 1):
        _res = grant_invite_gift_reserve(referrer_id, "renewals", _ms * _thr)
        if not _res:
            break
        _granted157.append(_res)
    if _granted157:
        _last157 = _granted157[-1]
        _send_telegram_text157(_last157.get("telegram_id"),
            "🎁 هدیه دعوت‌های شما\n"
            f"یک ماه پلن ۳۰ گیگ (۳۰ روزه) رایگان به رزرو اکانت «{_last157.get('username')}» اضافه شد.\n"
            "با تمام‌شدن بسته فعلی خودکار فعال می‌شود یا می‌توانید از «اکانت‌های من» دستی فعالش کنید.")


def settle_commissions(order_id: int) -> None:
    """تسویه پورسانت‌های pending سفارش پرداخت‌شده (Idempotent).

    معرف (کاربر): واریز به کیف پول دفترکل با ref_type=commission.
    فروشنده: افزایش موجودی پورسانت در همان تراکنشی که رکورد paid می‌شود.
    """
    from app.services.wallet import credit as wallet_credit

    # تخفیف معرف خریدار (نسخه 1.3.94): پس از پرداخت موفق به کیف پول خود خریدار
    # واریز می‌شود (قابل کسر در خرید بعدی) — یک‌بار و Idempotent.
    with SessionLocal() as db:
        _ord = db.get(Order, order_id)
        _snap0 = (_ord.commission_snapshot or {}) if _ord else {}
        _buyer_id = _ord.user_id if _ord else None
        _buyer_discount = int(_snap0.get("referral_discount_amount") or 0)
    if _buyer_id and _buyer_discount > 0:
        with SessionLocal() as db:
            _already_disc = db.scalar(select(WalletTransaction.id).where(
                WalletTransaction.user_id == _buyer_id,
                WalletTransaction.type == "credit",
                WalletTransaction.ref_type == "referral_discount",
                WalletTransaction.ref_id == order_id))
        if not _already_disc:
            wallet_credit(_buyer_id, _buyer_discount, "referral_discount", order_id,
                          note="تخفیف معرف — واریز به کیف پول برای خرید بعدی")

    # بازگشت درصدی مبلغ تمدید کاربرِ بدون معرف به کیف پول خودش (نسخه 1.3.156):
    # پس از پرداخت موفق تمدید، مبلغ اسنپ‌شات‌شده یک‌بار به کیف پول خریدار
    # واریز می‌شود تا در خرید بعدی از مبلغ سفارش کسر و با آن پرداخت کند.
    _cb_amount156 = int(_snap0.get("renewal_cashback_amount") or 0)
    if (_buyer_id and _cb_amount156 > 0 and _snap0.get("is_renewal")
            and not _snap0.get("referrer_id")):
        with SessionLocal() as db:
            _already_cb156 = db.scalar(select(WalletTransaction.id).where(
                WalletTransaction.user_id == _buyer_id,
                WalletTransaction.type == "credit",
                WalletTransaction.ref_type == "renewal_cashback",
                WalletTransaction.ref_id == order_id))
        if not _already_cb156:
            wallet_credit(_buyer_id, _cb_amount156, "renewal_cashback", order_id,
                          note="بازگشت درصدی مبلغ تمدید به کیف پول (کاربر بدون معرف)")

    # هدیه‌های دعوت معرف: هر ۵ خریدکننده و هر آستانه مجموع تمدیدها (نسخه 1.3.157)
    try:
        _check_invite_gifts157(_snap0.get("referrer_id"))
    except Exception:  # noqa: BLE001 — نباید تسویه را متوقف کند
        pass

    # تقسیم پاداش خرید اول بین معرف و مدیر میانی (نسخه 1.3.97) — قبل از خواندن پورسانت‌های در انتظار
    _split_first_purchase_reward(order_id)

    with SessionLocal() as db:
        pending = db.scalars(select(Commission).where(
            Commission.order_id == order_id, Commission.status == "pending")).all()
        items = [(c.id, c.beneficiary_user_id, c.beneficiary_seller_id,
                  int(c.amount), c.type) for c in pending]
    if not items:
        return
    for _cid, uid, _sid, amount, _ctype in items:
        if uid and amount > 0:
            with SessionLocal() as db:
                already = db.scalar(select(WalletTransaction.id).where(
                    WalletTransaction.user_id == uid,
                    WalletTransaction.type == "credit",
                    WalletTransaction.ref_type == "commission",
                    WalletTransaction.ref_id == order_id))
            if not already:
                if _ctype == "support_renewal":
                    _note = "پاداش تمدید مشتری (پشتیبان فروش)"
                elif _ctype == "support_reward":
                    _note = "پاداش خرید اول مشتری (پشتیبان فروش)"
                else:
                    _note = "پورسانت معرفی دوست"
                wallet_credit(uid, amount, "commission", order_id, note=_note)
    with SessionLocal() as db:
        for cid, uid, sid, amount, _ctype in items:
            c = db.get(Commission, cid)
            if not c or c.status != "pending":
                continue
            if sid and amount > 0:
                seller = db.get(Seller, sid)
                if seller:
                    seller.wallet_balance = (seller.wallet_balance or 0) + amount
            c.status = "paid"
            db.add(AuditLog(
                actor_type="system", action="commission_settled",
                entity="order", entity_id=order_id,
                detail={"commission_id": cid, "user_id": uid,
                        "seller_id": sid, "amount": amount}))
        db.commit()


def apply_wallet_deduction(order_id: int, amount: int) -> dict:
    """کسر اختیاری مبلغی از کیف پول خریدار برای سفارش کارت‌به‌کارت (نسخه 1.3.94).

    مبلغ از کیف پول برداشت و روی اسنپ‌شات سفارش ثبت می‌شود تا باقی‌مانده با کارت
    پرداخت شود؛ در صورت رد رسید، مبلغ با refund_wallet_deduction بازگردانده می‌شود.
    """
    from app.services.wallet import debit as wallet_debit
    from app.services.wallet import get_balance as _wallet_balance

    amount = int(amount or 0)
    if amount <= 0:
        raise ValueError("مبلغ کسر از کیف پول نامعتبر است")
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if not order:
            raise ValueError("سفارش یافت نشد")
        snap = dict(order.commission_snapshot or {})
        if int(snap.get("wallet_used_amount") or 0) > 0:
            raise ValueError("کسر از کیف پول برای این سفارش قبلاً ثبت شده است")
        if amount > int(order.amount):
            raise ValueError("مبلغ کسر از کیف پول از مبلغ سفارش بیشتر است")
        user_id, order_amount = order.user_id, int(order.amount)
    if _wallet_balance(user_id) < amount:
        raise ValueError("موجودی کیف پول ناکافی است")
    wallet_debit(user_id, amount, "order", order_id,
                 note="کسر اختیاری از کیف پول در خرید (پرداخت باقی‌مانده با کارت)")
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        snap = dict(order.commission_snapshot or {})
        snap["wallet_used_amount"] = amount
        order.commission_snapshot = snap
        db.add(AuditLog(
            actor_type="user", actor_id=user_id, action="order_wallet_deduction",
            entity="order", entity_id=order_id, detail={"amount": amount}))
        db.commit()
    return {"wallet_used_amount": amount, "card_amount": order_amount - amount}


def refund_wallet_deduction(order_id: int) -> int:
    """بازگرداندن مبلغ کسرشده از کیف پول در صورت رد رسید (Idempotent)؛ مبلغ برگشتی را برمی‌گرداند."""
    from app.services.wallet import credit as wallet_credit

    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if not order:
            return 0
        snap = order.commission_snapshot or {}
        amount = int(snap.get("wallet_used_amount") or 0)
        user_id = order.user_id
    if amount <= 0:
        return 0
    with SessionLocal() as db:
        already = db.scalar(select(WalletTransaction.id).where(
            WalletTransaction.user_id == user_id,
            WalletTransaction.type == "credit",
            WalletTransaction.ref_type == "refund",
            WalletTransaction.ref_id == order_id))
    if already:
        return 0
    wallet_credit(user_id, amount, "refund", order_id,
                  note="بازگشت کسر از کیف پول (رسید پرداخت تأیید نشد)")
    return amount


def archive_old_orders(days_old: int = 90) -> int:
    """آرشیو سفارش‌های قدیمی نهایی (حذف نمی‌شوند؛ سوابق مالی حفظ می‌شود)."""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days_old)
    with SessionLocal() as db:
        rows = db.scalars(select(Order).where(
            Order.archived.is_(False),
            Order.created_at < cutoff,
            Order.status.in_(["paid", "rejected", "canceled", "completed"]),
        )).all()
        for o in rows:
            o.archived = True
        db.commit()
        return len(rows)
