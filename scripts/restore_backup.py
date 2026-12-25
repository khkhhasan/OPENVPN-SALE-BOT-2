"""بازیابی بکاپ رمزنگاری‌شده (Fernet) به فایل خام دیتابیس.

کاربرد:
    1) ابتدا ربات را متوقف کنید (مثلاً: docker compose stop bot)
    2) python -m scripts.restore_backup <backup_file.enc> [output_path]
    3) برای SQLite خروجی را جای فایل DB بگذارید؛ برای PostgreSQL:
       psql "$DATABASE_URL" < output.sql
    4) ربات را دوباره اجرا کنید.

کلید رمزگشایی همان ENCRYPTION_KEY در .env است؛ بدون آن بازیابی ممکن نیست.
"""
from __future__ import annotations
import sys
from pathlib import Path

from app.security.crypto import decrypt_bytes


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    src = Path(sys.argv[1])
    if not src.exists():
        print(f"❌ فایل یافت نشد: {src}")
        return 1
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    if dst is None:
        name = src.name[:-4] if src.name.endswith(".enc") else src.name + ".restored"
        dst = src.with_name(name)
    try:
        raw = decrypt_bytes(src.read_bytes())
    except Exception as e:  # noqa: BLE001
        print(f"❌ رمزگشایی ناموفق بود (کلید ENCRYPTION_KEY اشتباه است؟): {e}")
        return 1
    dst.write_bytes(raw)
    print(f"✅ بازیابی شد: {dst} ({len(raw):,} بایت)")
    print("اکنون ربات را متوقف کرده، این فایل را جای دیتابیس بگذارید و ربات را اجرا کنید.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
