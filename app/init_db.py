"""مقداردهی اولیه: ساخت جداول، ادمین اصلی، لوکیشن‌ها، دکمه‌های منو، محصول نمونه."""
from __future__ import annotations
from sqlalchemy import select, func

from app.database import _ensure_indexes, engine, SessionLocal, Base
from app.models import (
    Admin, BotMessage, ServerLocation, MikroTikServer, SystemSetting,
    TestAccountConfig, Product, BotButton,
)
from app.config import settings
from app.security.crypto import encrypt
from app.bot.i18n import HELP_TEXT, HELP_TITLE, WELCOME


def init():
    print("🔧 ساخت جداول دیتابیس...")
    Base.metadata.create_all(bind=engine)
    _ensure_indexes()  # ایندکس‌های مرکب مسیرهای داغ روی دیتابیس تازه (نسخه 1.3.107)

    with SessionLocal() as db:
        # ---------- لوکیشن‌های پیش‌فرض ----------
        for loc_id, name, code, flag in [
            (1, "آلمان", "DE", "🇩🇪"),
            (2, "هلند", "NL", "🇳🇱"),
        ]:
            if not db.scalar(select(ServerLocation).where(ServerLocation.id == loc_id)):
                db.add(ServerLocation(id=loc_id, name=name, country_code=code,
                                      flag_emoji=flag, is_active=True))

        # ---------- ادمین‌های اصلی ----------
        for tg_id in settings.super_admin_ids:
            if not db.scalar(select(Admin).where(Admin.telegram_id == tg_id)):
                db.add(Admin(telegram_id=tg_id, is_super=True, full_name="مدیر اصلی",
                             permissions=["*"], is_active=True))
                print(f"👑 ادمین اصلی ثبت شد: {tg_id}")

        # ---------- تنظیمات پایه ----------
        for key, val, desc in [
            ("card_number", settings.card_number, "شماره کارت پرداخت"),
            ("card_holder", settings.card_holder, "صاحب حساب"),
            ("card_note", settings.card_note, "یادداشت پرداخت"),
            ("maintenance_mode", "false", "حالت تعمیرات"),
            ("referral_enabled", "true", "فعال بودن سیستم معرفی"),
            ("auto_renew", "false", "تمدید خودکار سراسری"),
        ]:
            if not db.scalar(select(SystemSetting).where(SystemSetting.key == key)):
                db.add(SystemSetting(key=key, value=val, description=desc))

        # ---------- تنظیمات اکانت تست (پیش‌فرض غیرفعال تا سرور تست مشخص شود) ----------
        if not db.scalar(select(func.count(TestAccountConfig.id))):
            db.add(TestAccountConfig(
                volume_bytes=500 * 1024 * 1024, duration_hours=1,
                max_per_user=1, is_active=False))

        # ---------- دکمه‌های منوی اصلی (پویا، قابل ویرایش از دیتابیس) ----------
        if not db.scalar(select(func.count(BotButton.id))):
            buttons = [
                ("main", "🛒 خرید سرویس", "buy", None, "all", 1),
                ("main", "🔄 تمدید سرویس", "renew", None, "all", 2),
                ("main", "👤 اکانت‌های من", "accounts", None, "all", 3),
                ("main", "💳 کیف پول", "wallet", None, "all", 4),
                ("main", "🎁 دعوت دوستان", "referral", None, "all", 5),
                ("main", "🎁 اکانت تست", "test", None, "all", 6),
                ("main", "📞 پشتیبانی", "support", None, "all", 7),
                ("main", "📘 آموزش اتصال", "tutorials", None, "all", 9),
                ("main", "🔑 ثبت اکانت قبلی", "claim", None, "all", 10),
                ("main", "📘 راهنما و قوانین", "help", None, "all", 11),
                ("main", "🏪 پنل نماینده", "seller", None, "seller", 12),
                ("main", "🛠 پنل مدیریت", "admin", None, "admin", 13),
            ]
            for parent, label, action, url, role, sort in buttons:
                db.add(BotButton(parent=parent, label=label, action=action,
                                 url=url, role_scope=role, sort=sort))

        # ---------- متن‌های نمایشی پویا (قابل ویرایش از پنل مدیریت) ----------
        for key, val in [
            ("welcome", WELCOME),
            ("help", HELP_TITLE + "\n\n" + HELP_TEXT),
            ("maintenance", "🔧 سامانه در حال تعمیرات است و خرید/تمدید موقتاً غیرفعال می‌باشد.\nلطفاً کمی بعد دوباره تلاش کنید."),
        ]:
            if not db.scalar(select(BotMessage).where(BotMessage.key == key)):
                db.add(BotMessage(key=key, text=val))

        # ---------- محصول نمونه (قابل ویرایش از پنل مدیریت) ----------
        if not db.scalar(select(func.count(Product.id))):
            db.add(Product(
                name="بسته ۳۰ روزه ۳۰ گیگ", volume_bytes=30 * 1024**3,
                duration_days=30, price=300000, concurrent_connections=3,
                allowed_accounts=1, server_ids=[],
                description="۳۰ روز اعتبار، ۳۰ گیگابایت، ۳ اتصال همزمان",
                is_active=True, commission_rate=5.0, sort=1))

        # ---------- سرور میکروتیک پیش‌فرض از متغیرهای محیطی ----------
        if settings.mt_default_host:
            if not db.scalar(select(MikroTikServer).where(
                    MikroTikServer.host == settings.mt_default_host)):
                db.add(MikroTikServer(
                    name="default", host=settings.mt_default_host,
                    api_port=settings.mt_api_port, api_ssl_port=settings.mt_api_ssl_port,
                    use_ssl=settings.mt_default_use_ssl,
                    username=settings.mt_default_user,
                    password_encrypted=encrypt(settings.mt_default_pass),
                    location_id=1))
                print("✅ سرور میکروتیک پیش‌فرض از .env ثبت شد.")

        db.commit()
    print("✅ مقداردهی اولیه انجام شد.")


# نام جایگزین برای سازگاری با ارجاعات دیگر
init_db = init


if __name__ == "__main__":
    init()
