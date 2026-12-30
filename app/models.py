"""مدل‌های جامع دیتابیس (SQLAlchemy 2.0).

اصول طراحی:
- تمام سوابق مالی و عملیات حساس Immutable هستند (ستون deleted ندارند، فقط وضعیت تغییر می‌کند).
- موجودی کیف پول هرگز عدد ثابت ویرایش نمی‌شود؛ همیشه از مجموع WalletTransaction محاسبه می‌گردد.
- پورسانت‌ها در زمان سفارش به‌صورت Snapshot (نرخ قطعی) ذخیره می‌شوند تا تغییر تنظیمات بعدی محاسبات قبلی را تغییر ندهد.
"""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    String, Integer, BigInteger, Boolean, DateTime, Float, Text, ForeignKey,
    JSON, LargeBinary, UniqueConstraint, Index, func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# تنظیمات سیستم و محتوای پویا
# ---------------------------------------------------------------------------
class SystemSetting(Base):
    __tablename__ = "system_settings"
    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    value: Mapped[Optional[str]] = mapped_column(Text)
    is_encrypted: Mapped[bool] = mapped_column(Boolean, default=False)
    description: Mapped[Optional[str]] = mapped_column(String(255))


class BotMessage(Base):
    """متن‌های نمایشی ربات (برای ویرایش بدون تغییر کد)."""
    __tablename__ = "bot_messages"
    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    text: Mapped[Optional[str]] = mapped_column(Text)
    media_file_id: Mapped[Optional[str]] = mapped_column(String(255))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


class BotButton(Base):
    """دکمه‌های شیشه‌ای پویا."""
    __tablename__ = "bot_buttons"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    parent: Mapped[str] = mapped_column(String(80), default="main")  # منوی والد
    label: Mapped[str] = mapped_column(String(120))
    action: Mapped[str] = mapped_column(String(80))  # مثلاً buy / url / callback:xyz
    url: Mapped[Optional[str]] = mapped_column(String(400))
    role_scope: Mapped[str] = mapped_column(String(20), default="all")  # all|user|admin|seller
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort: Mapped[int] = mapped_column(Integer, default=0)


# ---------------------------------------------------------------------------
# سرورها و لوکیشن‌ها
# ---------------------------------------------------------------------------
class ServerLocation(Base):
    __tablename__ = "server_locations"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80))            # مثلاً آلمان
    country_code: Mapped[Optional[str]] = mapped_column(String(8))
    flag_emoji: Mapped[Optional[str]] = mapped_column(String(8))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class MikroTikServer(Base):
    __tablename__ = "mikrotik_servers"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80))
    host: Mapped[str] = mapped_column(String(255))
    api_port: Mapped[int] = mapped_column(Integer, default=8728)      # پورت API معمولی روی میکروتیک
    api_ssl_port: Mapped[int] = mapped_column(Integer, default=8729)  # پورت API-SSL روی میکروتیک
    use_ssl: Mapped[bool] = mapped_column(Boolean, default=True)     # کدام پورت استفاده شود؟ (پیش‌فرض: SSL)
    username: Mapped[str] = mapped_column(String(80), default="admin")
    password_encrypted: Mapped[str] = mapped_column(Text)     # رمزنگاری‌شده
    # مقادیر داخلی برای ساخت خودکار کانفیگ (از پنل مدیریت قابل مشاهده/ویرایش نیستند؛
    # وقتی فایل .ovpn توسط مدیر آپلود شود، همان فایل مبنای کانفیگ کاربران است)
    ovpn_port: Mapped[int] = mapped_column(Integer, default=1194)   # پورت سرویس OpenVPN روی میکروتیک
    ovpn_proto: Mapped[str] = mapped_column(String(8), default="tcp")  # tcp|udp
    ovpn_file_name: Mapped[Optional[str]] = mapped_column(String(255))        # نام فایل .ovpn آپلودشده توسط مدیر
    ovpn_file_data: Mapped[Optional[bytes]] = mapped_column(LargeBinary)     # محتوای فایل .ovpn آپلودشده
    location_id: Mapped[Optional[int]] = mapped_column(ForeignKey("server_locations.id"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen: Mapped[Optional[datetime]] = mapped_column(DateTime)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    @property
    def effective_port(self) -> int:
        """پورت مؤثر اتصال: اگر use_ssl فعال باشد پورت API-SSL، وگرنه پورت API."""
        return self.api_ssl_port if self.use_ssl else self.api_port


class ServerSyncLog(Base):
    __tablename__ = "server_sync_logs"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    server_id: Mapped[int] = mapped_column(ForeignKey("mikrotik_servers.id"))
    ran_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    users_online: Mapped[Optional[int]] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="ok")  # ok|error
    errors: Mapped[Optional[str]] = mapped_column(Text)


# ---------------------------------------------------------------------------
# کاربران، ادمین‌ها و فروشندگان
# ---------------------------------------------------------------------------
class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    first_name: Mapped[Optional[str]] = mapped_column(String(120))
    last_name: Mapped[Optional[str]] = mapped_column(String(120))
    username: Mapped[Optional[str]] = mapped_column(String(80))
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    referrer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    phone_number: Mapped[Optional[str]] = mapped_column(String(32))    # برای یافتن معرف با شماره موبایل
    referral_prompted: Mapped[bool] = mapped_column(Boolean, default=False)  # سؤال «معرف داری؟» نمایش داده شده است
    total_purchases: Mapped[int] = mapped_column(Integer, default=0)   # مجموع خرید (ریال)
    active_accounts: Mapped[int] = mapped_column(Integer, default=0)
    extra_accounts: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active|blocked
    language: Mapped[str] = mapped_column(String(8), default="fa")
    auto_renew: Mapped[bool] = mapped_column(Boolean, default=False)  # تمدید خودکار با موجودی کیف پول
    support_admin_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admins.id"), index=True)  # مدیر فروشنده/پشتیبان اختصاصی این کاربر

    referrer = relationship("User", remote_side=[id], backref="referrals")


class Admin(Base):
    __tablename__ = "admins"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    full_name: Mapped[Optional[str]] = mapped_column(String(160))
    is_super: Mapped[bool] = mapped_column(Boolean, default=False)
    permissions: Mapped[list] = mapped_column(JSON, default=list)  # لیست دسترسی‌ها
    scope_server_id: Mapped[Optional[int]] = mapped_column(ForeignKey("mikrotik_servers.id"))
    # کارت پرداخت اختصاصی مدیر میانی (نسخه 1.3.94): اگر ثبت شده باشد، کاربرانِ
    # پشتیبانی‌شده توسط این مدیر به کارت او واریز می‌کنند و رسیدشان را خودش
    # بررسی می‌کند؛ در غیر این صورت کارت سراسری مدیر اصلی نمایش داده می‌شود.
    card_number: Mapped[Optional[str]] = mapped_column(String(32))
    card_holder: Mapped[Optional[str]] = mapped_column(String(160))
    card_note: Mapped[Optional[str]] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Seller(Base):
    """نماینده فروش / فروشنده با پنل و پورسانت اختصاصی."""
    __tablename__ = "sellers"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    full_name: Mapped[Optional[str]] = mapped_column(String(160))
    username: Mapped[Optional[str]] = mapped_column(String(80))
    commission_rate: Mapped[float] = mapped_column(Float, default=0.0)  # درصد
    status: Mapped[str] = mapped_column(String(20), default="active")
    customer_count: Mapped[int] = mapped_column(Integer, default=0)
    total_sales: Mapped[int] = mapped_column(Integer, default=0)
    wallet_balance: Mapped[int] = mapped_column(Integer, default=0)  # موجودی پورسانت
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------------------------------------------------------------------
# محصولات
# ---------------------------------------------------------------------------
class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120))
    volume_bytes: Mapped[int] = mapped_column(BigInteger, default=0)   # 0 = نامحدود
    duration_days: Mapped[int] = mapped_column(Integer, default=30)
    price: Mapped[int] = mapped_column(Integer, default=0)             # به ریال
    concurrent_connections: Mapped[int] = mapped_column(Integer, default=3)
    allowed_accounts: Mapped[int] = mapped_column(Integer, default=1)
    server_ids: Mapped[list] = mapped_column(JSON, default=list)       # لیست سرورهای مجاز
    description: Mapped[Optional[str]] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_hidden: Mapped[bool] = mapped_column(Boolean, default=False)    # فقط با لینک
    max_per_user: Mapped[int] = mapped_column(Integer, default=0)       # 0 = نامحدود
    commission_rate: Mapped[float] = mapped_column(Float, default=0.0)  # قدیمی (منسوخ از 1.2؛ پورسانت معرف سراسری است)
    um_profile_name: Mapped[Optional[str]] = mapped_column(String(120))  # نام دقیق پروفایل UM روی MikroTik
    sort: Mapped[int] = mapped_column(Integer, default=0)


# ---------------------------------------------------------------------------
# اکانت‌های کاربران (UserAccounts)
# ---------------------------------------------------------------------------
class UserAccount(Base):
    __tablename__ = "user_accounts"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # None یعنی اکانت قدیمی واردشده از MikroTik که هنوز مالکش Claim نکرده است
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    username: Mapped[str] = mapped_column(String(64), index=True)      # نام کاربری OpenVPN
    password_encrypted: Mapped[str] = mapped_column(Text)
    server_id: Mapped[int] = mapped_column(ForeignKey("mikrotik_servers.id"))
    product_id: Mapped[Optional[int]] = mapped_column(ForeignKey("products.id"))
    status: Mapped[str] = mapped_column(String(20), default="active")  # active|expired|disabled|suspended
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    volume_limit_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    volume_used_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    download_used_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    upload_used_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    is_imported: Mapped[bool] = mapped_column(Boolean, default=False)  # ایمپورت‌شده از MikroTik (بدون رمز ذخیره‌شده)
    renewals_count: Mapped[int] = mapped_column(Integer, default=0)  # تعداد تمدید موفق (تحویل کانفیگ اکانت ایمپورت‌شده بعد از ۲ تمدید)
    search_claimed: Mapped[bool] = mapped_column(Boolean, default=False)  # با جستجوی کاربر پیدا و ثبت شده: کانفیگ/رمز تا ۲ تمدید بعد از ثبت تحویل نمی‌شود
    identity_verified: Mapped[bool] = mapped_column(Boolean, default=False)  # مدیر هویت مالک را تأیید کرده: قفل کانفیگ/رمز باز است
    concurrent_limit: Mapped[int] = mapped_column(Integer, default=3)
    seller_id: Mapped[Optional[int]] = mapped_column(ForeignKey("sellers.id"))
    referrer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("orders.id"))
    last_connected_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    is_test: Mapped[bool] = mapped_column(Boolean, default=False)
    is_extra: Mapped[bool] = mapped_column(Boolean, default=False)     # اکانت اضافی
    claim_code: Mapped[Optional[str]] = mapped_column(String(32))     # کد ثبت مالکیت (Claim) اکانت قدیمی
    # بسته رزرو (نسخه 1.3.128): محصول ازپیش‌خریداری‌شده که با تمام‌شدن بسته فعلی خودکار فعال می‌شود
    reserve_product_id: Mapped[Optional[int]] = mapped_column(ForeignKey("products.id"))
    reserve_duration_days: Mapped[int] = mapped_column(Integer, default=0)
    reserve_volume_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    reserve_order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("orders.id"))
    volume_warned_90: Mapped[bool] = mapped_column(Boolean, default=False)  # هشدار ۹۰٪ حجم در دوره جاری ارسال شده است
    comment: Mapped[str] = mapped_column(Text, default="")  # کامنت مدیر روی اکانت (نسخه 1.3.151)؛ با کامنت MikroTik دوطرفه همگام می‌شود

    __table_args__ = (
        UniqueConstraint("server_id", "username", name="uq_account_server_username"),
    )


class IdentityVerificationRequest(Base):
    """درخواست تأیید هویت مالک اکانت قفل‌شده (پیداشده با جستجو/ایمپورت‌شده)."""

    __tablename__ = "identity_verification_requests"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("user_accounts.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    requested_to_admin_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admins.id"), index=True)  # پشتیبان فروش مالک هنگام ثبت درخواست
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|rejected
    reviewed_by_tg: Mapped[Optional[int]] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


# ---------------------------------------------------------------------------
# سفارش‌ها، پرداخت‌ها و کیف پول (حسابداری)
# ---------------------------------------------------------------------------
class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    product_id: Mapped[Optional[int]] = mapped_column(ForeignKey("products.id"))
    account_id: Mapped[Optional[int]] = mapped_column(ForeignKey("user_accounts.id"))
    server_id: Mapped[Optional[int]] = mapped_column(ForeignKey("mikrotik_servers.id"))  # سرور انتخاب‌شده در زمان خرید
    amount: Mapped[int] = mapped_column(Integer)                       # مبلغ نهایی (ریال)
    payment_method: Mapped[str] = mapped_column(String(20), default="wallet")  # wallet|card
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|awaiting_receipt|reviewing|paid|rejected|canceled|completed
    seller_id: Mapped[Optional[int]] = mapped_column(ForeignKey("sellers.id"))
    support_admin_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admins.id"), index=True)  # مدیری که فروش/پرداخت این سفارش را نهایی کرد
    referrer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    coupon_id: Mapped[Optional[int]] = mapped_column(ForeignKey("coupons.id"))
    commission_snapshot: Mapped[Optional[dict]] = mapped_column(JSON)  # نرخ‌های قطعی در زمان سفارش
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    method: Mapped[str] = mapped_column(String(20))
    amount: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    gateway_ref: Mapped[Optional[str]] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class PaymentReceipt(Base):
    __tablename__ = "payment_receipts"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    photo_file_id: Mapped[Optional[str]] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|rejected
    reviewed_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admins.id"))
    # نماینده‌ای (Seller) که رسید را تأیید/رد کرده است (نسخه 1.3.103)
    reviewed_by_seller_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("sellers.id"), index=True)
    note: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class WalletTransaction(Base):
    """سند مالی کیف پول - Immutable. موجودی همیشه از مجموع این جدول محاسبه می‌شود."""
    __tablename__ = "wallet_transactions"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(String(20))                      # credit|debit|adjust
    amount: Mapped[int] = mapped_column(Integer)
    balance_after: Mapped[int] = mapped_column(Integer)                # موجودی پس از تراکنش
    ref_type: Mapped[str] = mapped_column(String(30))                  # order|receipt|refund|commission|adjust|gift
    ref_id: Mapped[Optional[int]] = mapped_column(Integer)
    created_by: Mapped[Optional[int]] = mapped_column(BigInteger)      # تلگرام ادمین/سیستم
    note: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------------------------------------------------------------------
# معرفی، پورسانت، کد تخفیف
# ---------------------------------------------------------------------------
class Referral(Base):
    __tablename__ = "referrals"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    referrer_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    referred_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Commission(Base):
    """پورسانت - Snapshot شده در زمان سفارش، غیرقابل تغییر توسط تنظیمات بعدی."""
    __tablename__ = "commissions"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    beneficiary_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    beneficiary_seller_id: Mapped[Optional[int]] = mapped_column(ForeignKey("sellers.id"))
    type: Mapped[str] = mapped_column(String(20))        # referrer|seller
    rate: Mapped[float] = mapped_column(Float)           # نرخ قطعی در زمان سفارش
    amount: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|paid
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Coupon(Base):
    __tablename__ = "coupons"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    percent: Mapped[float] = mapped_column(Float, default=0.0)
    fixed: Mapped[int] = mapped_column(Integer, default=0)
    max_uses: Mapped[int] = mapped_column(Integer, default=0)
    used: Mapped[int] = mapped_column(Integer, default=0)
    min_amount: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


# ---------------------------------------------------------------------------
# پشتیبانی، آموزش، اعلان‌ها
# ---------------------------------------------------------------------------
class SupportTicket(Base):
    __tablename__ = "support_tickets"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tracking_no: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    assigned_admin_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admins.id"), index=True)  # پشتیبان فروش مسئول پاسخ‌گویی به این تیکت
    subject: Mapped[Optional[str]] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="open")  # open|answered|closed
    escalated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)  # ارجاع به مدیر اصلی پس از عدم پاسخ پشتیبان
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class TicketMessage(Base):
    __tablename__ = "ticket_messages"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("support_tickets.id"), index=True)
    sender_admin_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admins.id"), index=True)  # اگر فرستنده مدیر است، مشخص می‌کند کدام مدیر پاسخ داده
    sender: Mapped[str] = mapped_column(String(10))   # user|admin
    text: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Tutorial(Base):
    __tablename__ = "tutorials"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    os_type: Mapped[str] = mapped_column(String(20))   # android|ios|win10|win11|macos|linux
    title: Mapped[str] = mapped_column(String(160))
    media_type: Mapped[str] = mapped_column(String(20))  # video|image|text|file
    file_id: Mapped[Optional[str]] = mapped_column(String(255))
    text: Mapped[Optional[str]] = mapped_column(Text)
    download_url: Mapped[Optional[str]] = mapped_column(String(400))
    sort: Mapped[int] = mapped_column(Integer, default=0)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    audience_filter: Mapped[dict] = mapped_column(JSON)   # فیلتر مخاطبان
    message: Mapped[str] = mapped_column(Text)
    media_file_id: Mapped[Optional[str]] = mapped_column(String(255))
    buttons: Mapped[Optional[list]] = mapped_column(JSON)
    scheduled_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20), default="scheduled")  # scheduled|sending|done|canceled
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    fail_count: Mapped[int] = mapped_column(Integer, default=0)


# ---------------------------------------------------------------------------
# بکاپ، لاگ و هزینه‌ها
# ---------------------------------------------------------------------------
class Backup(Base):
    __tablename__ = "backups"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    filename: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    status: Mapped[str] = mapped_column(String(20), default="ok")
    size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger)
    is_encrypted: Mapped[bool] = mapped_column(Boolean, default=True)
    path: Mapped[Optional[str]] = mapped_column(String(400))


class AuditLog(Base):
    """تمام عملیات حساس - Immutable."""
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    actor_type: Mapped[str] = mapped_column(String(20))   # user|admin|seller|system
    actor_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(60))
    entity: Mapped[Optional[str]] = mapped_column(String(40))
    entity_id: Mapped[Optional[int]] = mapped_column(Integer)
    detail: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Expense(Base):
    """هزینه‌های عملیاتی برای محاسبه سود خالص."""
    __tablename__ = "expenses"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(60))
    amount: Mapped[int] = mapped_column(Integer)
    note: Mapped[Optional[str]] = mapped_column(Text)
    created_by: Mapped[Optional[int]] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class TestAccountConfig(Base):
    """تنظیمات اکانت تست رایگان."""
    __tablename__ = "test_account_config"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    volume_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    duration_hours: Mapped[int] = mapped_column(Integer, default=1)
    max_per_user: Mapped[int] = mapped_column(Integer, default=1)  # یک بار در کل
    server_id: Mapped[Optional[int]] = mapped_column(ForeignKey("mikrotik_servers.id"))
    um_profile_name: Mapped[Optional[str]] = mapped_column(String(120))  # پروفایل UM متصل به تست (اختیاری)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    starts_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    ends_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


# ایندکس‌های کمکی
Index("ix_user_accounts_server_status", UserAccount.server_id, UserAccount.status)
Index("ix_orders_status_created", Order.status, Order.created_at)
