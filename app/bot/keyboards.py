"""سازنده دکمه‌های شیشه‌ای (Inline Keyboard) راست‌چین."""
from __future__ import annotations
from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def menu(buttons: list[list[tuple[str, str]]], back: str | None = None,
         is_admin: bool = False) -> InlineKeyboardMarkup:
    """buttons: لیست ردیف‌ها؛ هر ردیف لیستی از (متن، callback_data).

    اگر back داده شود، ردیف ناوبری «🔙 بازگشت + 🏠 شروع مجدد» اضافه می‌شود؛
    برای صفحات مدیریت (back از جنس admin/adm:) دکمه «🛠 پنل مدیریت» هم می‌آید
    (مگر اینکه خودِ back همان پنل مدیریت باشد).
    """
    kb = []
    for row in buttons:
        kb.append([InlineKeyboardButton(text, callback_data=data) for text, data in row])
    if back:
        kb.append([
            InlineKeyboardButton("🔙 بازگشت", callback_data=back),
            InlineKeyboardButton("🏠 شروع مجدد", callback_data="main"),
        ])
        if is_admin or back == "admin" or back.startswith("adm:"):
            if back != "admin":
                kb.append([InlineKeyboardButton("🛠 پنل مدیریت", callback_data="admin")])
    return InlineKeyboardMarkup(kb)


def result_nav(back: str = "main", is_admin: bool = False,
               extra_rows: list[list[tuple[str, str]]] | None = None) -> InlineKeyboardMarkup:
    """کیبورد استاندارد صفحه نتیجه/گزارش: بازگشت + شروع مجدد (+ پنل مدیریت برای مدیر)."""
    rows: list[list[tuple[str, str]]] = []
    if extra_rows:
        rows.extend(extra_rows)
    rows.append([("🔙 بازگشت", back), ("🏠 شروع مجدد", "main")])
    if is_admin and back != "admin":
        rows.append([("🛠 پنل مدیریت", "admin")])
    return menu(rows)


def list_keyboard(items: list[tuple[str, str]], back: str | None = None,
                  cols: int = 1) -> InlineKeyboardMarkup:
    """لیست تخت از (متن، callback) با ستون‌بندی دلخواه."""
    rows = []
    for i in range(0, len(items), max(1, cols)):
        rows.append(items[i:i + max(1, cols)])
    return menu(rows, back)


def two_col(items: list[tuple[str, str]], back: str | None = None) -> InlineKeyboardMarkup:
    return list_keyboard(items, back, cols=2)


def dynamic_menu(buttons, is_admin: bool = False,
                 is_seller: bool = False) -> InlineKeyboardMarkup:
    """ساخت منوی اصلی پویا از جدول BotButton با فیلتر سطح دسترسی."""
    visible = []
    for b in buttons:
        scope = getattr(b, "role_scope", "all") or "all"
        if scope == "admin" and not is_admin:
            continue
        if scope == "seller" and not is_seller:
            continue
        visible.append(b)
    kb: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for b in visible:
        label = getattr(b, "label", "")
        url = getattr(b, "url", None)
        action = getattr(b, "action", "") or ""
        if url:
            btn = InlineKeyboardButton(label, url=url)
        elif action.startswith(("http://", "https://")):
            btn = InlineKeyboardButton(label, url=action)
        else:
            btn = InlineKeyboardButton(label, callback_data=action)
        row.append(btn)
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    return InlineKeyboardMarkup(kb)


def main_menu(is_admin: bool = False, is_seller: bool = False) -> InlineKeyboardMarkup:
    """منویFallback در صورت خالی بودن جدول دکمه‌ها."""
    rows = [
        [("🛒 خرید سرویس", "buy"), ("🔄 تمدید", "renew")],
        [("👤 اکانت‌های من", "accounts"), ("💳 کیف پول", "wallet")],
        [("🎁 دعوت دوستان", "referral"), ("🎁 اکانت تست", "test")],
        [("📘 آموزش اتصال", "tutorials"), ("🎫 پشتیبانی", "support")],
        [("🔑 ثبت اکانت قبلی", "claim"), ("📘 راهنما", "help")],
    ]
    if is_seller:
        rows.append([("🏪 پنل نماینده", "seller")])
    if is_admin:
        rows.append([("🛠 پنل مدیریت", "admin")])
    return menu(rows)


def product_list(products: list, back: str = "main") -> InlineKeyboardMarkup:
    from app.bot.common import fmt_duration_days, toman
    try:
        from app.services.admin_service import (
            canonical_product_name as _canon139,
            user_visible_products as _vis140,
        )
    except Exception:  # noqa: BLE001
        _canon139 = lambda *a, **k: None  # type: ignore
        _vis140 = lambda ps: list(ps or [])  # type: ignore
    rows = []
    for p in _vis140(products):
        _nm = _canon139(p.name, p.duration_days, p.volume_bytes) or p.name
        _lbl = (f"{_nm} — {toman(p.price)}"
                + ("" if any(_w in str(_nm) for _w in ("روز", "ماه", "ساعت"))
                   else f" — {fmt_duration_days(p.duration_days)}"))
        rows.append([(_lbl, f"buy:{p.id}")])
    return menu(rows, back)


def server_list(servers: list, back: str = "buy") -> InlineKeyboardMarkup:
    rows = [[(f"{s['name']} ({s['location']})", f"server:{s['id']}")] for s in servers]
    return menu(rows, back)


def confirm(amount: int = 0, ok: str = "x", back: str = "buy") -> InlineKeyboardMarkup:
    return menu([
        [("💳 پرداخت از کیف پول", "pay_wallet"), ("🏦 کارت به کارت", "pay_card")],
        [("🎟 کد تخفیف دارم", "coupon")],
    ], back)


def referral_prompt_keyboard(channel_url: str | None = None) -> InlineKeyboardMarkup:
    """سؤال «معرف داری؟» هنگام اولین ورود کاربر (نسخه 1.2) + دکمه کانال (نسخه 1.2.5)."""
    rows = [
        [InlineKeyboardButton("✅ بله، معرف دارم", callback_data="ref:yes")],
        [InlineKeyboardButton("❌ نه، معرف ندارم", callback_data="ref:no")],
        [InlineKeyboardButton("⏳ بعداً", callback_data="ref:later")],
    ]
    if channel_url:
        rows.append([InlineKeyboardButton(
            "📣 لطفاً در کانال زیر برای اطلاع‌رسانی‌های آتی عضو شوید", url=channel_url)])
    return InlineKeyboardMarkup(rows)


def back_only(back: str) -> InlineKeyboardMarkup:
    return menu([], back)
