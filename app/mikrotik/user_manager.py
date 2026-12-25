"""مدیریت کاربران OpenVPN از طریق User Manager (RADIUS) روی MikroTik.

نکات حیاتی (بر اساس مستندات رسمی MikroTik RouterOS 7):
- OpenVPN در میکروتیک مبتنی بر PPP است و User Manager سرور RADIUS آن است،
  لذا محدودیت‌ها روی کاربرهای UM اعمال می‌شود.
- محدودیت حجم: transfer-limit (بایت). وقتی به سقف رسید، UM سشن را قطع و
  ورود بعدی را رد می‌کند.
- انقضا: validity با starts-when=assigned (شروع از زمان فعال‌سازی = پرداخت)
  یا first-auth (اولین اتصال).
- اتصال همزمان: shared-users روی کاربر UM (پیش‌فرض ۱). only-one روی پروفایل
  PPP برای کاربرهای RADIUS کار نمی‌کند.
- اعمال آنی نیازمند RADIUS Accounting + /radius incoming accept=yes روی NAS است.

فرض: روی میکروتیک `/ppp aaa set use-radius=yes` و User Manager به‌عنوان
RADIUS تنظیم شده (طبق گفته کاربر قبلاً راه‌اندازی شده).
"""
from __future__ import annotations
from datetime import timedelta
from typing import Optional

from app.mikrotik.client import get_api, MikroTikClientError


def _human_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.0f}PB"


def ensure_profile_and_limitation(
    server_id: int,
    product_name: str,
    volume_bytes: int,
    validity: str = "30d",
    rate_limit_mb: int = 0,
) -> str:
    """یک پروفایل و محدودیت UM ایجاد/بازیابی می‌کند و نام پروفایل را برمی‌گرداند.

    validity: رشته مدت اعتبار به فرمت RouterOS، مثلاً '30d' یا '1h'.
    """
    profile_name = f"vpn-{product_name}".replace(" ", "_")[:50]
    with get_api(server_id) as api:
        # بررسی وجود پروفایل
        existing = list(api("/user-manager/profile/print", where=("name", "==", profile_name)))
        if not existing:
            api("/user-manager/profile/add", **{
                "name": profile_name,
                "validity": validity,
            })
        # محدودیت
        lim_name = f"{profile_name}-lim"
        if not list(api("/user-manager/limitation/print", where=("name", "==", lim_name))):
            lim_args = {
                "name": lim_name,
                "transfer-limit": int(volume_bytes),
            }
            if rate_limit_mb:
                lim_args["rate-limit-rx"] = f"{rate_limit_mb}M"
                lim_args["rate-limit-tx"] = f"{rate_limit_mb}M"
            api("/user-manager/limitation/add", **lim_args)
        # اتصال پروفایل به محدودیت (همیشه فعال)
        if not list(api("/user-manager/profile-limitation/print",
                        where=("profile", "==", profile_name))):
            api("/user-manager/profile-limitation/add", **{
                "profile": profile_name,
                "limitation": lim_name,
                "from-time": "0s",
                "till-time": "23h59m59s",
            })
    return profile_name


def create_user(
    server_id: int,
    username: str,
    password: str,
    profile_name: str,
    concurrent_connections: int = 3,
    customer: str = "admin",
) -> str:
    """کاربر UM را می‌سازد، تعداد اتصال همزمان را ست می‌کند و پروفایل را فعال می‌کند."""
    with get_api(server_id) as api:
        found = list(api("/user-manager/user/print", where=("username", "==", username)))
        if found:
            raise MikroTikClientError(f"نام کاربری {username} روی سرور تکراری است")
        api("/user-manager/user/add", **{
            "username": username,
            "password": password,
            "customer": customer,
            "shared-users": int(concurrent_connections),
        })
        api("/user-manager/user/create-and-activate-profile",
            **{"username": username, "profile": profile_name})
    return username


def set_concurrent_limit(server_id: int, username: str, concurrent: int) -> None:
    with get_api(server_id) as api:
        users = list(api("/user-manager/user/print", where=("username", "==", username)))
        if not users:
            raise MikroTikClientError("کاربر یافت نشد")
        api("/user-manager/user/set", **{
            ".id": users[0][".id"],
            "shared-users": int(concurrent),
        })


def enable_user(server_id: int, username: str) -> None:
    with get_api(server_id) as api:
        users = list(api("/user-manager/user/print", where=("username", "==", username)))
        if users:
            api("/user-manager/user/set", **{".id": users[0][".id"], "disabled": "no"})


def disable_user(server_id: int, username: str) -> None:
    """غیرفعال‌سازی (قطع سشن فعال نیازمند RADIUS incoming accept=yes)."""
    with get_api(server_id) as api:
        users = list(api("/user-manager/user/print", where=("username", "==", username)))
        if users:
            api("/user-manager/user/set", **{".id": users[0][".id"], "disabled": "yes"})


def renew_user(
    server_id: int,
    username: str,
    profile_name: str,
    concurrent_connections: int = 3,
) -> None:
    """تمدید کاربر موجود: پروفایل‌های فعال قبلی UM حذف و پروفایل جدید فعال می‌شود.

    با فعال‌سازی پروفایل جدید، اعتبار (validity) و شمارنده‌های مصرف دوره جدید
    از نو محاسبه می‌شوند. کاربر از حالت disabled خارج می‌شود.
    توجه: اگر سشن فعال باشد، کاربر باید یک‌بار قطع/وصل شود تا پروفایل جدید اعمال شود
    (با RADIUS incoming accept=yes معمولاً خودکار اعمال می‌شود).
    """
    with get_api(server_id) as api:
        users = list(api("/user-manager/user/print", where=("username", "==", username)))
        if not users:
            raise MikroTikClientError("کاربر یافت نشد")
        uid = users[0][".id"]
        # حذف انتساب‌های پروفایل فعلی
        for up in list(api("/user-manager/user-profile/print", where=("user", "==", username))):
            api("/user-manager/user-profile/remove", **{".id": up[".id"]})
        # فعال‌سازی پروفایل جدید و تنظیم اتصال همزمان
        api("/user-manager/user/create-and-activate-profile",
            **{"username": username, "profile": profile_name})
        api("/user-manager/user/set", **{
            ".id": uid,
            "shared-users": int(concurrent_connections),
            "disabled": "no",
        })


def delete_user(server_id: int, username: str) -> None:
    with get_api(server_id) as api:
        users = list(api("/user-manager/user/print", where=("username", "==", username)))
        if users:
            api("/user-manager/user/remove", **{".id": users[0][".id"]})


def get_user_stats(server_id: int, username: str) -> Optional[dict]:
    """آمار مصرف از UM monitor (مجموع آپلود/دانلود/سشن فعال/پروفایل فعلی)."""
    try:
        with get_api(server_id) as api:
            res = list(api("/user-manager/user/monitor", **{"username": username}))
            if res:
                return res[0]
    except MikroTikClientError:
        return None
    return None


def import_existing_users(server_id: int) -> list[dict]:
    """کاربران موجود روی میکروتیک را می‌خواند (برای اولین بوت‌استرپ / مهاجرت)."""
    imported: list[dict] = []
    try:
        with get_api(server_id) as api:
            # کاربرهای UM
            for u in api("/user-manager/user/print"):
                imported.append({
                    "source": "user-manager",
                    "username": u.get("username"),
                    "disabled": u.get("disabled", "no") == "yes",
                    "shared_users": u.get("shared-users", "1"),
                })
            # یا سکرت‌های PPP محلی (اگر RADIUS غیرفعال باشد)
            for s in api("/ppp/secret/print"):
                if s.get("service") in ("ovpn", "any", "ppp"):
                    imported.append({
                        "source": "ppp-secret",
                        "username": s.get("name"),
                        "disabled": s.get("disabled", "no") == "yes",
                    })
    except MikroTikClientError as e:
        raise MikroTikClientError(f"خطا در خواندن کاربران: {e}")
    return imported
