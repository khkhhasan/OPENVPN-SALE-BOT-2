"""گزارش خشک (Dry-Run) کاربران موجود روی میکروتیک — هیچ تغییری روی سرور/DB اعمال نمی‌شود.

کاربرد:
    python -m scripts.list_mikrotik_users <server_id>

خروجی برای برنامه‌ریزی مهاجرت کاربران قدیمی استفاده می‌شود. تخصیص مالکیت
اکانت‌های قدیمی به کاربران تلگرام در فلو «Claim» (مرحله بعد) انجام خواهد شد؛
چون نیازمند اثبات مالکیت (مثلاً تأیید رمز UM روی CHR شما) است.
"""
from __future__ import annotations
import sys

from app.mikrotik.user_manager import import_existing_users
from app.mikrotik.client import MikroTikClientError


def main() -> int:
    if len(sys.argv) < 2:
        print("کاربرد: python -m scripts.list_mikrotik_users <server_id>")
        return 2
    server_id = int(sys.argv[1])
    try:
        users = import_existing_users(server_id)
    except MikroTikClientError as e:
        print(f"❌ {e}")
        return 1
    seen = set()
    for u in users:
        name = u.get("username")
        if not name or name in seen:
            continue
        seen.add(name)
        state = "غیرفعال" if u.get("disabled") else "فعال"
        print(f"- {name} | منبع: {u.get('source')} | وضعیت: {state} | "
              f"اتصال همزمان: {u.get('shared_users', '؟')}")
    print(f"\nمجموع کاربران یکتا: {len(seen)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
