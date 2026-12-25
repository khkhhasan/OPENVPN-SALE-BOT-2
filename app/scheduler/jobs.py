"""وظایف زمان‌بندی‌شده: بررسی انقضا، همگام‌سازی مصرف، بکاپ، یادآوری.

- کارهای پس‌زمینه (DB/MikroTik/Backup) با APScheduler مستقل اجرا می‌شوند.
- یادآوری تلگرام به‌صورت async و با JobQueue خودِ python-telegram-bot
  اجرا می‌شود (تابع send_expiry_reminders را bot/main ثبت می‌کند) تا
  قانون Thread/Event-Loop ربات نقض نشود.
"""
from __future__ import annotations
import os
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from app.database import SessionLocal
from app.models import UserAccount, User, AuditLog, Backup
from app.mikrotik import user_manager as um
from app.mikrotik.client import MikroTikClientError
from app.config import settings


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt):
    """SQLite دیتایم naive برمی‌گرداند (ذخیره‌شده به‌صورت UTC)."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def check_expiry_job():
    """غیرفعال‌سازی اکانت‌های منقضی‌شده روی میکروتیک."""
    now = _now()
    with SessionLocal() as db:
        actives = db.query(UserAccount).filter(
            UserAccount.status == "active",
            UserAccount.expires_at.isnot(None),
        ).all()
        # مقایسه در پایتون (سازگار با SQLite که دیتایم naive ذخیره می‌کند)
        targets = [(a.id, a.server_id, a.username) for a in actives
                   if _aware(a.expires_at) < now]
    for acc_id, server_id, username in targets:
        try:
            um.disable_user(server_id, username)
        except MikroTikClientError:
            pass
        with SessionLocal() as db:
            acc = db.get(UserAccount, acc_id)
            if acc:
                acc.status = "expired"
                db.add(AuditLog(actor_type="system", action="account_expired",
                                entity="user_account", entity_id=acc.id))
                db.commit()


def _stat_bytes(value) -> int:
    parse = getattr(um, "parse_ros_bytes", None)
    if parse is not None:
        try:
            return int(parse(value))
        except Exception:  # noqa: BLE001
            return 0
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def sync_usage_job():
    """همگام‌سازی مصرف واقعی از میکروتیک به دیتابیس؛ قطع در صورت اتمام حجم.

    همه اکانت‌های فعال (از جمله یوزرهای ساخته‌شده دستی در MikroTik که
    ایمپورت شده‌اند) گروهی بر اساس سرور خوانده می‌شوند. آمار سشن فعال PPP
    (_session_only) تجمعی نیست، پس مقدار ذخیره‌شده کمتر نمی‌شود. محدودیت حجم
    اکانت‌های ایمپورت‌شده از پروفایل UM آن‌ها خوانده و به‌روز می‌شود.
    """
    with SessionLocal() as db:
        active = [(a.id, a.server_id, a.username, a.volume_limit_bytes,
                   bool(getattr(a, "is_imported", False)))
                  for a in db.query(UserAccount).filter(
                      UserAccount.status == "active").all()]
    by_server: dict[int, list] = {}
    for row in active:
        by_server.setdefault(row[1], []).append(row)
    for server_id, items in by_server.items():
        try:
            stats_map = um.get_all_user_stats(server_id) or {}
        except Exception:  # noqa: BLE001 - سرور بعدی هم امتحان شود
            continue
        limits_map: dict[str, int] = {}
        if any(row[4] for row in items):
            try:
                limits_map = um.get_all_volume_limits(server_id) or {}
            except Exception:  # noqa: BLE001 - سینک مصرف بی‌محدودیت ادامه یابد
                limits_map = {}
        for acc_id, _sid, username, limit, is_imported in items:
            stats = stats_map.get(username)
            profile_limit = limits_map.get(username) if is_imported else None
            if not stats and profile_limit is None:
                continue
            try:
                session_only = bool(stats.get("_session_only")) if stats else False
                with SessionLocal() as db:
                    acc = db.get(UserAccount, acc_id)
                    if not acc:
                        continue
                    eff_limit = limit
                    if profile_limit is not None:
                        acc.volume_limit_bytes = int(profile_limit or 0)
                        eff_limit = acc.volume_limit_bytes
                    if not stats:
                        db.commit()
                        continue
                    dl = _stat_bytes(stats.get("total-download", 0))
                    ul = _stat_bytes(stats.get("total-upload", 0))
                    if session_only:
                        dl = max(int(acc.download_used_bytes or 0), dl)
                        ul = max(int(acc.upload_used_bytes or 0), ul)
                    used = dl + ul
                    acc.volume_used_bytes = used
                    acc.download_used_bytes = dl
                    acc.upload_used_bytes = ul
                    limit = eff_limit
                    if limit and used >= limit:
                        try:
                            um.disable_user(server_id, username)
                        except MikroTikClientError:
                            pass
                        acc.status = "suspended"
                        db.add(AuditLog(actor_type="system", action="account_volume_exhausted",
                                        entity="user_account", entity_id=acc.id,
                                        detail={"used": used, "limit": limit}))
                    db.commit()
            except Exception:  # noqa: BLE001 - یک اکانت خراب کل سینک را نخواباند
                continue


def backup_job():
    """بکاپ روزانه رمزنگاری‌شده دیتابیس (Fernet با ENCRYPTION_KEY).

    بازیابی: اسکریپت scripts/restore_backup.py فایل .enc را رمزگشایی می‌کند.
    """
    from app.security.crypto import encrypt_bytes

    backup_dir = settings.data_dir / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = _now().strftime("%Y%m%d_%H%M%S")
    url = settings.database_url
    status, size, filename = "ok", 0, f"backup_{ts}"
    try:
        if url.startswith("sqlite"):
            src = Path(url.replace("sqlite:///", ""))
            raw = src.read_bytes()
            suffix = ".db.enc"
        else:
            raw = subprocess.run(["pg_dump", url], capture_output=True,
                                 check=True, env={**os.environ}).stdout
            suffix = ".sql.enc"
        enc = encrypt_bytes(raw)
        dst = backup_dir / f"backup_{ts}{suffix}"
        dst.write_bytes(enc)
        filename = dst.name
        size = len(enc)
    except Exception as e:  # noqa: BLE001
        status = f"error: {e}"
    with SessionLocal() as db:
        db.add(Backup(filename=filename, created_at=_now(),
                      status=status, size_bytes=size,
                      is_encrypted=(status == "ok"), path=str(backup_dir)))
        db.commit()
    try:
        files = sorted(backup_dir.glob("backup_*"), key=lambda x: x.stat().st_mtime)
        for old in files[: max(0, len(files) - settings.backup_retention)]:
            old.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


async def send_expiry_reminders(bot):
    """یادآوری نزدیک‌شدن به انقضا (async؛ توسط JobQueue ربات فراخوانی می‌شود)."""
    now = _now()
    soon = now + timedelta(days=3)
    with SessionLocal() as db:
        rows = db.execute(
            select(UserAccount, User.telegram_id)
            .join(User, User.id == UserAccount.user_id)
            .where(UserAccount.status == "active",
                   UserAccount.expires_at.isnot(None))
        ).all()
        targets = [(tg, a.username, _aware(a.expires_at)) for a, tg in rows
                   if now <= _aware(a.expires_at) <= soon]
    from app.bot.common import fmt_dt as _fmt_dt_jalali, result_keyboard as _result_keyboard
    for tg, username, expires_at in targets:
        try:
            await bot.send_message(
                chat_id=tg,
                text=(f"⏰ سرویس {username} تا تاریخ "
                      f"{_fmt_dt_jalali(expires_at)} منقضی می‌شود.\n"
                      "برای تمدید از منوی «تمدید سرویس» استفاده کنید."),
                reply_markup=_result_keyboard(tg, "main"),
            )
        except Exception:  # noqa: BLE001 - کاربر ربات را بلاک کرده و... 
            continue


def auto_renew_job():
    """تمدید خودکار اکانت‌های نزدیک انقضا برای کاربران دارای auto_renew (با موجودی کافی)."""
    from app.models import Product, SystemSetting
    from app.services import orders as orders_svc, provisioning as prov
    from app.services.wallet import debit, get_balance

    with SessionLocal() as db:
        enabled = db.scalar(select(SystemSetting.value).where(
            SystemSetting.key == "auto_renew"))
        if enabled != "true":
            return
        now = _now()
        horizon = now + timedelta(days=1)
        floor = now - timedelta(days=7)
        rows = db.query(UserAccount).filter(
            UserAccount.user_id.isnot(None), UserAccount.status == "active",
            UserAccount.expires_at.isnot(None),
            UserAccount.product_id.isnot(None)).all()
        targets = []
        for a in rows:
            exp = _aware(a.expires_at)
            if not (floor <= exp <= horizon):
                continue
            u = db.get(User, a.user_id)
            if u and u.auto_renew:
                targets.append((a.id, a.user_id, a.product_id, a.server_id, exp))
    for acc_id, user_id, product_id, server_id, exp in targets:
        try:
            with SessionLocal() as db:
                product = db.get(Product, product_id)
                price = product.price if product else 0
            if not price or get_balance(user_id) < price:
                continue
            key = f"autorenew-{acc_id}-{int(exp.timestamp())}"
            order = orders_svc.create_order(
                user_id, product_id, "wallet", fingerprint=f"autorenew:{acc_id}",
                idempotency_key=key, server_id=server_id, account_id=acc_id)
            if order.status != "paid":
                debit(user_id, order.amount, "order", order.id)
                orders_svc.mark_paid(order.id)
            prov.provision_order(order.id)
        except Exception:  # noqa: BLE001
            continue


def repair_concurrent_job():
    """اصلاح shared-users اکانت‌های قبلیِ ربات‌ساز روی MikroTik (تست/ایمپورت مستثنا)."""
    try:
        from app.services.provisioning import repair_concurrent_limits
        repair_concurrent_limits()
    except Exception:  # noqa: BLE001 - اجرای دوره‌ای بعدی دوباره امتحان می‌شود
        pass


def start_scheduler():
    """زمان‌بند پس‌زمینه (بدون وابستگی به ایونت‌لوپ ربات)."""
    sched = BackgroundScheduler()
    sched.add_job(check_expiry_job, IntervalTrigger(minutes=10), id="expiry")
    # سینک مصرف: اجرای فوری هنگام استارت (پر شدن مصرف یوزرهای ایمپورت‌شده) + هر ۱۵ دقیقه
    sched.add_job(sync_usage_job, IntervalTrigger(minutes=15), id="sync", next_run_time=_now())
    sched.add_job(auto_renew_job, IntervalTrigger(hours=1), id="autorenew")
    # اصلاح اکانت‌های قبلی: اجرای فوری هنگام استارت ربات + تکرار هر ۱۲ ساعت
    sched.add_job(repair_concurrent_job, IntervalTrigger(hours=12),
                  id="repair_concurrent", next_run_time=_now())
    h, m = (settings.backup_time.split(":") + ["0", "0"])[:2]
    sched.add_job(backup_job, CronTrigger(hour=int(h), minute=int(m)), id="backup")
    sched.start()
    return sched
