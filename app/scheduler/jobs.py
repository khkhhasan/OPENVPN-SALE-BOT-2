"""وظایف زمان‌بندی‌شده: بررسی انقضا، همگام‌سازی مصرف، بکاپ، یادآوری.

- کارهای پس‌زمینه (DB/MikroTik/Backup) با APScheduler مستقل اجرا می‌شوند.
- یادآوری تلگرام به‌صورت async و با JobQueue خودِ python-telegram-bot
  اجرا می‌شود (تابع send_expiry_reminders را bot/main ثبت می‌کند) تا
  قانون Thread/Event-Loop ربات نقض نشود.
"""
from __future__ import annotations
import asyncio
import logging
import os
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta
from datetime import time as _dtime

try:
    from zoneinfo import ZoneInfo
    _BACKUP_TZ = ZoneInfo("Asia/Tehran")
except Exception:  # noqa: BLE001
    _BACKUP_TZ = timezone(timedelta(hours=3, minutes=30), name="Asia/Tehran")

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select, update

from app.database import SessionLocal
from app.models import MikroTikServer, UserAccount, User, AuditLog, Backup
from app.mikrotik import user_manager as um
from app.mikrotik.client import MikroTikClientError
from app.config import settings
from app.security.crypto import decrypt_bytes, encrypt_bytes
from app.services.admin_service import (_is_owner_tg_id, ensure_backup_defaults,
                                        get_backup_auto_send, get_backup_channel_id,
                                        get_backup_time)

logger = logging.getLogger(__name__)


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
        # فقط ستون‌های لازم (نسخه 1.3.107)
        rows = db.execute(
            select(UserAccount.id, UserAccount.server_id, UserAccount.username,
                   UserAccount.expires_at)
            .where(UserAccount.status == "active",
                   UserAccount.expires_at.isnot(None))).all()
        # مقایسه در پایتون (سازگار با SQLite که دیتایم naive ذخیره می‌کند)
        targets = [(r.id, r.server_id, r.username) for r in rows
                   if _aware(r.expires_at) < now]
    if not targets:
        return
    with SessionLocal() as db:
        for acc_id, server_id, username in targets:
            try:
                um.disable_user(server_id, username)
            except MikroTikClientError:
                pass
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
        # فقط ستون‌های لازم خوانده می‌شود (سبک‌تر از لود کل Entityها — نسخه 1.3.107)
        active = [tuple(r) for r in db.execute(
            select(UserAccount.id, UserAccount.server_id, UserAccount.username,
                   UserAccount.volume_limit_bytes, UserAccount.is_imported,
                   UserAccount.download_used_bytes, UserAccount.upload_used_bytes,
                   UserAccount.comment)
            .where(UserAccount.status == "active")).all()]
    by_server: dict[int, list] = {}
    for row in active:
        by_server.setdefault(row[1], []).append(row)
    for server_id, items in by_server.items():
        try:
            stats_map = um.get_all_user_stats(server_id) or {}
        except Exception:  # noqa: BLE001 - سرور بعدی هم امتحان شود
            continue
        # کامنت‌ها در همان سینک دوره‌ای دوطرفه می‌شوند (نسخه 1.3.151): کامنت
        # MikroTik در ربات ذخیره، و کامنت رباتِ بدون معادل روی سرور اضافه می‌شود.
        try:
            comments_map = um.get_all_user_comments(server_id) or {}
        except Exception:  # noqa: BLE001 - سینک مصرف بی‌کامنت ادامه یابد
            comments_map = {}
        limits_map: dict[str, int] = {}
        expiries_map: dict[str, object] = {}
        starts_map: dict[str, object] = {}
        if any(row[4] for row in items):
            try:
                limits_map = um.get_all_volume_limits(server_id) or {}
            except Exception:  # noqa: BLE001 - سینک مصرف بی‌محدودیت ادامه یابد
                limits_map = {}
            try:
                expiries_map = um.get_all_expiries(server_id) or {}
            except Exception:  # noqa: BLE001 - سینک انقضا بی‌تاریخ ادامه یابد
                expiries_map = {}
            try:
                starts_map = um.get_all_starts(server_id) or {}
            except Exception:  # noqa: BLE001 - سینک شروع بی‌تاریخ ادامه یابد
                starts_map = {}
        # محاسبه تغییرات در حافظه، اعمال گروهی با یک نشست برای هر سرور (نسخه 1.3.107)
        _updates: list[tuple[int, dict, object]] = []
        _comment_pushes151: list[tuple[str, str]] = []
        for acc_id, _sid, username, limit, is_imported, _cur_dl, _cur_ul, _cur_cmt in items:
            stats = stats_map.get(username)
            profile_limit = limits_map.get(username) if is_imported else None
            profile_expiry = expiries_map.get(username) if is_imported else None
            profile_start = starts_map.get(username) if is_imported else None
            _mt_cmt151 = comments_map.get(username)
            _db_cmt151 = str(_cur_cmt or "")
            _cmt_change151 = _mt_cmt151 if (_mt_cmt151 and _mt_cmt151 != _db_cmt151) else None
            _cmt_push151 = _db_cmt151 if (_mt_cmt151 == "" and _db_cmt151) else None
            if not stats and profile_limit is None and profile_expiry is None \
                    and profile_start is None and _cmt_change151 is None \
                    and _cmt_push151 is None:
                continue
            if _cmt_push151:
                _comment_pushes151.append((username, _cmt_push151))
            try:
                changes: dict = {}
                if _cmt_change151 is not None:
                    changes["comment"] = _cmt_change151
                eff_limit = limit
                if profile_limit is not None:
                    eff_limit = int(profile_limit or 0)
                    changes["volume_limit_bytes"] = eff_limit
                if profile_expiry is not None:
                    changes["expires_at"] = profile_expiry
                if profile_start is not None:
                    changes["created_at"] = profile_start
                if not stats:
                    _updates.append((acc_id, changes, None))
                    continue
                session_only = bool(stats.get("_session_only"))
                dl = _stat_bytes(stats.get("total-download", 0))
                ul = _stat_bytes(stats.get("total-upload", 0))
                if session_only:
                    dl = max(int(_cur_dl or 0), dl)
                    ul = max(int(_cur_ul or 0), ul)
                used = dl + ul
                changes["volume_used_bytes"] = used
                changes["download_used_bytes"] = dl
                changes["upload_used_bytes"] = ul
                audit = None
                if eff_limit and used >= eff_limit:
                    try:
                        um.disable_user(server_id, username)
                    except MikroTikClientError:
                        pass
                    changes["status"] = "suspended"
                    audit = {"used": used, "limit": eff_limit}
                _updates.append((acc_id, changes, audit))
            except Exception:  # noqa: BLE001 - یک اکانت خراب کل سینک را نخواباند
                continue
        if _updates:
            with SessionLocal() as db:
                for acc_id, changes, audit in _updates:
                    acc = db.get(UserAccount, acc_id)
                    if not acc:
                        continue
                    for _k, _v in changes.items():
                        setattr(acc, _k, _v)
                    if audit is not None:
                        db.add(AuditLog(actor_type="system", action="account_volume_exhausted",
                                        entity="user_account", entity_id=acc.id,
                                        detail=audit))
                db.commit()
        # کامنتِ ذخیره‌شده در ربات که روی MikroTik نیست، آنجا اضافه شود (نسخه 1.3.151)
        for _uname151, _cmt151 in _comment_pushes151:
            try:
                um.set_user_comment(server_id, _uname151, _cmt151)
            except Exception:  # noqa: BLE001 - دوره بعدی دوباره تلاش می‌شود
                pass
    # تبدیل کاربران MikroTik به اکانت ربات (نسخه 1.3.179): در سینک روزانه، هر
    # کاربر زندهٔ سرور که هنوز اکانت ربات ندارد به‌صورت اکانت ایمپورت‌شدهٔ بدون
    # مالک ثبت می‌شود تا فهرست‌ها و جستجوها از دیتابیس خوانده شوند و نیازی به
    # خواندن زنده از سرور نباشد. خطای یک سرور بقیه را متوقف نمی‌کند.
    try:
        from app.services.provisioning import (_auto_import_unmatched,
                                               _merge_mikrotik_users)
        with SessionLocal() as _db_srv179:
            _all_sids179 = [int(_s.id) for _s in _db_srv179.scalars(
                select(MikroTikServer).where(
                    MikroTikServer.is_active.is_(True))).all()]
    except Exception:  # noqa: BLE001 - بدون فهرست سرورها، سرورهای دارای اکانت فعال کفایت می‌کنند
        _all_sids179 = list(by_server.keys())
    for _sid179 in _all_sids179:
        try:
            _raw179, _ferrs179 = um.fetch_existing_users(_sid179)
        except Exception:  # noqa: BLE001 - سرور بعدی هم امتحان شود
            continue
        try:
            with SessionLocal() as _db_seen179:
                _srv179 = _db_seen179.get(MikroTikServer, int(_sid179))
                if _srv179:
                    _srv179.last_seen = _now()
                    _db_seen179.commit()
            _merged179 = _merge_mikrotik_users(_raw179)
            if not _merged179:
                continue
            with SessionLocal() as _db179:
                _by_name179: dict = {}
                _by_lower179: dict = {}
                for _a179 in _db179.scalars(select(UserAccount).where(
                        UserAccount.server_id == int(_sid179))).all():
                    _info179 = {"account_id": _a179.id, "user_id": _a179.user_id,
                                "owner_telegram_id": None, "bot_status": _a179.status,
                                "bot_expires_at": _a179.expires_at}
                    _by_name179[str(_a179.username)] = _info179
                    _by_lower179[str(_a179.username).lower()] = _info179
                _unmatched179 = [_n for _n in _merged179
                                 if _n not in _by_name179
                                 and _n.lower() not in _by_lower179]
                if _unmatched179:
                    _auto_import_unmatched(_db179, int(_sid179), _merged179,
                                           _unmatched179, _by_name179, _by_lower179)
        except Exception:  # noqa: BLE001 - سرور بعدی هم امتحان شود
            continue


def _backup_dir() -> Path:
    d = settings.data_dir / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def backup_job():
    """بکاپ رمزنگاری‌شده دیتابیس (Fernet با ENCRYPTION_KEY) با تاریخ و ساعت ایران روی نام فایل.

    بازیابی: از پنل مدیریت (بکاپ ← بازگردانی) یا اسکریپت scripts/restore_backup.py.
    خروجی: دیکشنری رکورد بکاپ (filename/path/status/...) برای ارسال به کانال.
    """
    backup_dir = _backup_dir()
    # تاریخ روی نام فایل به وقت ایران است تا با ساعت بکاپ روزانه (مثلاً 03:00) یکی باشد.
    ts = _now().astimezone(_BACKUP_TZ).strftime("%Y%m%d_%H%M%S")
    url = settings.database_url
    status, size, filename = "ok", 0, f"backup_{ts}"
    try:
        if url.startswith("sqlite"):
            src = Path(url.replace("sqlite:///", ""))
            # در حالت WAL داده‌های تازه ممکن است در فایل -wal باشند؛ قبل از کپی
            # خام فایل، checkpoint تا همه‌چیز داخل فایل اصلی بنشیند (نسخه 1.3.107)
            try:
                import sqlite3 as _sqlite3
                _chk = _sqlite3.connect(str(src))
                _chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                _chk.close()
            except Exception:  # noqa: BLE001
                pass
            raw = src.read_bytes()
            suffix = ".db.enc"
        else:
            raw = subprocess.run(["pg_dump", "--clean", "--if-exists", url], capture_output=True,
                                 check=True, env={**os.environ}).stdout
            suffix = ".sql.enc"
        enc = encrypt_bytes(raw)
        dst = backup_dir / f"backup_{ts}{suffix}"
        dst.write_bytes(enc)
        filename = dst.name
        size = len(enc)
    except Exception as e:  # noqa: BLE001
        status = f"error: {e}"
    record = {"filename": filename, "status": status, "size_bytes": size,
              "is_encrypted": (status == "ok"), "path": str(backup_dir),
              "created_at": _now()}
    with SessionLocal() as db:
        row = Backup(filename=filename, created_at=record["created_at"],
                     status=status, size_bytes=size,
                     is_encrypted=(status == "ok"), path=str(backup_dir))
        db.add(row)
        db.commit()
        record["id"] = row.id
    try:
        files = sorted(backup_dir.glob("backup_*"), key=lambda x: x.stat().st_mtime)
        for old in files[: max(0, len(files) - settings.backup_retention)]:
            old.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    return record


async def send_backup_to_channel(bot, backup) -> bool:
    """ارسال فایل بکاپ فقط به کانال مقصد (تنظیم از پنل مدیر). False یعنی کانال تنظیم نشده."""
    chat_id = get_backup_channel_id()
    if not chat_id:
        return False
    path = Path(backup.get("path") or "") / backup.get("filename", "")
    if not path.is_file():
        raise FileNotFoundError(f"فایل بکاپ یافت نشد: {path}")
    data = await asyncio.to_thread(path.read_bytes)
    caption = f"💾 بکاپ سیستم (رمزنگاری‌شده)\n📄 {backup.get('filename', '')}"
    try:
        from app.bot.common import fmt_dt as _fmt_dt_b
        _created = backup.get("created_at")
        if _created is not None:
            caption += f"\n📅 تاریخ بکاپ: {_fmt_dt_b(_created)} (به وقت ایران)"
    except Exception:  # noqa: BLE001
        pass
    await bot.send_document(chat_id=chat_id, document=data,
                            filename=path.name, caption=caption, reply_markup=None)
    return True


async def daily_backup_callback(context):
    """بکاپ روزانه (JobQueue ربات، ساعت ایران از تنظیم پنل) + ارسال فقط به کانال."""
    backup = await asyncio.to_thread(backup_job)
    if not backup or backup.get("status") != "ok":
        logger.error("بکاپ روزانه ناموفق بود: %s", (backup or {}).get("status"))
        return
    if not get_backup_auto_send():
        logger.info("ارسال خودکار بکاپ خاموش است؛ بکاپ روزانه فقط روی سرور ذخیره شد: %s",
                    backup.get("filename"))
        return
    try:
        sent = await send_backup_to_channel(context.bot, backup)
        if not sent:
            logger.warning("بکاپ روزانه ساخته شد ولی کانال مقصد تنظیم نشده است: %s",
                           backup.get("filename"))
    except Exception:  # noqa: BLE001
        logger.exception("ارسال بکاپ روزانه به کانال ناموفق بود")


def schedule_daily_backup(job_queue):
    """ثبت/به‌روزرسانی جاب روزانه بکاپ روی JobQueue با ساعت فعلی تنظیمات (به وقت ایران)."""
    if not job_queue:
        return None
    try:
        for _job in job_queue.get_jobs_by_name("daily_backup"):
            _job.schedule_removal()
    except Exception:  # noqa: BLE001
        pass
    _hhmm = get_backup_time()
    _h, _m = (int(x) for x in _hhmm.split(":"))
    return job_queue.run_daily(daily_backup_callback,
                               time=_dtime(_h, _m, tzinfo=_BACKUP_TZ),
                               name="daily_backup")


def decrypt_backup_to_staged(encrypted_path) -> Path:
    """رمزگشایی فایل بکاپ و نوشتن نسخه خام کنار آن (فایل آماده بازگردانی). خطا = توقف، بدون تغییر دیتابیس."""
    src = Path(encrypted_path)
    raw = decrypt_bytes(src.read_bytes())
    if src.name.endswith(".sql.enc"):
        if not (b"PostgreSQL database dump" in raw or b"CREATE TABLE" in raw or b"COPY " in raw):
            raise ValueError("محتوای بکاپ SQL معتبر نیست")
    else:
        if raw[:16] != b"SQLite format 3\x00":
            raise ValueError("محتوای بکاپ SQLite معتبر نیست")
    staged = src.parent / (".restore-staging-" + src.name.removesuffix(".enc"))
    staged.write_bytes(raw)
    return staged


def apply_restored_backup(staged_path) -> None:
    """اعمال فایل خام بازگردانی روی دیتابیس زنده (فراخواننده باید اول اتصال‌ها را ببندد)."""
    staged = Path(staged_path)
    url = settings.database_url
    if url.startswith("sqlite"):
        target = Path(url.replace("sqlite:///", ""))
        if not str(target) or str(target) == ":memory:":
            raise ValueError("بازگردانی روی دیتابیس حافظه‌ای مجاز نیست")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / (target.name + ".restore-tmp")
        tmp.write_bytes(staged.read_bytes())
        for _suf in ("-wal", "-shm", "-journal"):
            Path(str(target) + _suf).unlink(missing_ok=True)
        os.replace(tmp, target)
    else:
        subprocess.run(["psql", url, "-v", "ON_ERROR_STOP=1", "-f", str(staged)],
                       check=True, capture_output=True, text=True, env={**os.environ})


async def send_expiry_reminders(bot):
    """یادآوری نزدیک‌شدن به انقضا (async؛ توسط JobQueue ربات فراخوانی می‌شود)."""
    now = _now()
    soon = now + timedelta(days=3)
    with SessionLocal() as db:
        # فقط ستون‌های لازم به‌جای کل Entity اکانت (نسخه 1.3.107)
        rows = db.execute(
            select(UserAccount.username, UserAccount.expires_at, User.telegram_id)
            .join(User, User.id == UserAccount.user_id)
            .where(UserAccount.status == "active",
                   UserAccount.expires_at.isnot(None))
        ).all()
        # یادآوری تمدید برای مدیر اصلی ارسال نمی‌شود (نسخه 1.3.106)
        _owner_tgs = {tg for _un, _exp, tg in rows if _is_owner_tg_id(db, tg)}
        targets = [(tg, un, _aware(exp)) for un, exp, tg in rows
                   if tg not in _owner_tgs
                   and now <= _aware(exp) <= soon]
    from app.bot.common import (fmt_dt as _fmt_dt_jalali, result_keyboard as _result_keyboard,
                                track_sent_message as _track_sent)
    for tg, username, expires_at in targets:
        try:
            _track_sent(tg, await bot.send_message(
                chat_id=tg,
                text=(f"⏰ سرویس {username} تا تاریخ "
                      f"{_fmt_dt_jalali(expires_at)} منقضی می‌شود.\n"
                      "برای تمدید از منوی «تمدید سرویس» استفاده کنید."),
                reply_markup=_result_keyboard(tg, "main"),
            ))
        except Exception:  # noqa: BLE001 - کاربر ربات را بلاک کرده و... 
            continue


async def volume_reserve_job(bot):
    """هشدار ۹۰٪ حجم + فعال‌سازی خودکار بسته رزرو (نسخه 1.3.128؛ هر ۵ دقیقه با JobQueue).

    ۱) اکانت‌هایی که بسته رزرو دارند و بسته فعلی‌شان تمام شده (حجم پر یا منقضی) فعال
    می‌شوند (روی سرور با رمز موجود بازسازی و مصرف صفر). ۲) اکانت‌هایی که از ۹۰٪ حجم‌شان
    گذشته‌اند، یک‌بار در هر دوره هشدار تمدید/رزرو می‌گیرند.
    """
    from app.bot import common as _common_j
    from app.bot.keyboards import menu as _menu_j
    from app.services import provisioning as _prov_j
    now = _now()
    # ---------- ۱) فعال‌سازی خودکار بسته رزرو ----------
    with SessionLocal() as db:
        _rows = db.execute(
            select(UserAccount.id, UserAccount.username, UserAccount.expires_at,
                   UserAccount.volume_limit_bytes, UserAccount.volume_used_bytes,
                   User.telegram_id)
            .join(User, User.id == UserAccount.user_id)
            .where(UserAccount.reserve_product_id.isnot(None),
                   UserAccount.user_id.isnot(None),
                   UserAccount.status.in_(["active", "expired"]))
        ).all()
        _cands = []
        for _aid, _uname, _exp, _lim, _used, _tg in _rows:
            _exp_aw = _aware(_exp)
            _by_volume = bool(_lim and int(_used or 0) >= int(_lim))
            _by_time = bool(_exp_aw and _exp_aw <= now)
            if _by_volume or _by_time:
                _cands.append((_aid, _tg, _uname))
    for _aid, _tg, _uname in _cands:
        try:
            _res = await asyncio.to_thread(_prov_j.activate_reserve_package,
                                           _aid, "system", None)
        except Exception:  # noqa: BLE001 — رمز معلوم نیست/خطای سرور: دور بعد دوباره تلاش می‌شود
            continue
        try:
            with SessionLocal() as _dbchk:
                if _is_owner_tg_id(_dbchk, _tg):
                    continue
            _common_j.track_sent_message(_tg, await bot.send_message(
                chat_id=_tg,
                text=(f"✅ بسته رزرو اکانت «{_uname}» فعال شد!\n"
                      f"📦 محصول جدید: {_res.get('activated_product')}\n"
                      f"📅 انقضای جدید: {_common_j.fmt_dt(_res.get('expires_at'))}\n"
                      "📊 مصرف شما صفر شد؛ کافی است یک‌بار قطع و وصل کنید."),
                reply_markup=_common_j.result_keyboard(_tg, "main")))
        except Exception:  # noqa: BLE001
            continue
    # ---------- ۲) هشدار ۹۰٪ حجم ----------
    with SessionLocal() as db:
        _rows2 = db.execute(
            select(UserAccount.id, UserAccount.username, UserAccount.volume_limit_bytes,
                   UserAccount.volume_used_bytes, UserAccount.reserve_product_id,
                   User.telegram_id)
            .join(User, User.id == UserAccount.user_id)
            .where(UserAccount.user_id.isnot(None),
                   UserAccount.status == "active",
                   UserAccount.volume_limit_bytes > 0,
                   UserAccount.volume_warned_90.is_(False))
        ).all()
        _targets = []
        for _aid, _uname, _lim, _used, _has_res, _tg in _rows2:
            _lim = int(_lim or 0); _used = int(_used or 0)
            if _lim and _used * 100 >= _lim * 90:
                _targets.append((_aid, _uname, _lim, _used, bool(_has_res), _tg))
        # علامت‌گذاری قبل از ارسال تا در خطای ارسال هم تکرار نشود
        if _targets:
            db.execute(update(UserAccount).where(UserAccount.id.in_([_t[0] for _t in _targets]))
                       .values(volume_warned_90=True))
            db.commit()
    for _aid, _uname, _lim, _used, _has_res, _tg in _targets:
        try:
            with SessionLocal() as _dbchk2:
                if _is_owner_tg_id(_dbchk2, _tg):
                    continue
            _pct = int(_used * 100 / _lim) if _lim else 0
            if _has_res:
                _txt = (f"⚠️ اکانت «{_uname}» به {_pct}٪ از حجم بسته رسیده است\n"
                        f"📊 مصرف: {_common_j.fmt_bytes(_used)} از {_common_j.fmt_bytes(_lim)}\n"
                        "📦 بسته رزرو دارید: با تمام‌شدن بسته فعلی خودکار فعال می‌شود؛ "
                        "یا همین حالا با دکمه زیر فعالش کنید:")
                _kb = _menu_j([[("🔄 فعال‌سازی بسته رزرو", f"resact:{_aid}")]], "main")
            else:
                _txt = (f"⚠️ حجم اکانت «{_uname}» رو به پایان است! ({_pct}٪ مصرف شده)\n"
                        f"📊 مصرف: {_common_j.fmt_bytes(_used)} از {_common_j.fmt_bytes(_lim)}\n"
                        "برای جلوگیری از قطعی، سرویس را تمدید کنید یا بسته رزرو بخرید:")
                _kb = _menu_j([[("🔄 تمدید سرویس", f"renewacc:{_aid}")],
                               [("📦 خرید بسته رزرو", f"resacc:{_aid}")]], "main")
            _common_j.track_sent_message(_tg, await bot.send_message(
                chat_id=_tg, text=_txt, reply_markup=_kb))
        except Exception:  # noqa: BLE001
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
        # یک کوئری ستونی با join (به‌جای لود همه اکانت‌ها و get تکراری کاربر/محصول — نسخه 1.3.107)
        rows = db.execute(
            select(UserAccount.id, UserAccount.user_id, UserAccount.product_id,
                   UserAccount.server_id, UserAccount.expires_at, Product.price)
            .join(User, User.id == UserAccount.user_id)
            .join(Product, Product.id == UserAccount.product_id)
            .where(UserAccount.user_id.isnot(None), UserAccount.status == "active",
                   UserAccount.expires_at.isnot(None),
                   UserAccount.product_id.isnot(None),
                   User.auto_renew.is_(True))).all()
        targets = []
        for r in rows:
            exp = _aware(r.expires_at)
            if not (floor <= exp <= horizon):
                continue
            targets.append((r.id, r.user_id, r.product_id, r.server_id, exp,
                            r.price or 0))
    for acc_id, user_id, product_id, server_id, exp, price in targets:
        try:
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


def repair_profile_rates_job():
    """اصلاح سرعت (7M/7M، نسخه 1.3.146) و حجم (transfer-limit، نسخه 1.3.147) لیمیتیشن پروفایل همه محصولات روی MikroTik.

    حجم هر لیمیتیشن دقیقاً برابر حجم محصولش می‌شود تا مقدار حجم در MikroTik
    با محصول ربات یکی باشد.
    """
    try:
        from app.services.admin_service import fix_all_product_profile_rates
        _res146 = fix_all_product_profile_rates()
        if _res146.get("changed"):
            logger.info("سرعت/حجم محصولات اصلاح شد: %s مورد", len(_res146["changed"]))
        if _res146.get("volume_changed"):
            logger.info("حجم (transfer-limit) محصولات اصلاح شد: %s مورد",
                        len(_res146["volume_changed"]))
    except Exception:  # noqa: BLE001 - اجرای دوره‌ای بعدی دوباره امتحان می‌شود
        pass


def repair_concurrent_job():
    """اصلاح shared-users اکانت‌های قبلیِ ربات‌ساز روی MikroTik (تست/ایمپورت مستثنا)."""
    try:
        from app.services.provisioning import repair_concurrent_limits
        repair_concurrent_limits()
    except Exception:  # noqa: BLE001 - اجرای دوره‌ای بعدی دوباره امتحان می‌شود
        pass


def daily_mikrotik_sync_job():
    """سینک روزانه MikroTik ساعت ۰۰:۰۰ به وقت ایران (نسخه 1.3.179).

    تنها خواندن زمان‌بندی‌شده از سرورها: مصرف/کامنت/محدودیت/انقضا خوانده و
    کاربران میکروتیک به اکانت ربات تبدیل می‌شوند، سپس اصلاح shared-users و
    اصلاح سرعت/حجم پروفایل محصولات اجرا می‌گردد. هیچ خواندن دوره‌ای دیگری
    (هر ۱۵ دقیقه/۱۲ ساعت، یا هنگام استارت ربات) از MikroTik انجام نمی‌شود.
    """
    try:
        sync_usage_job()
    except Exception:  # noqa: BLE001 - خطای سینک روزانه در لاگ می‌ماند و روز بعد دوباره تلاش می‌شود
        logger.exception("سینک روزانه کاربران/مصرف MikroTik ناموفق بود")
    try:
        repair_concurrent_job()
    except Exception:  # noqa: BLE001
        logger.exception("اصلاح روزانه shared-users ناموفق بود")
    try:
        repair_profile_rates_job()
    except Exception:  # noqa: BLE001
        logger.exception("اصلاح روزانه پروفایل محصولات ناموفق بود")


# دیباگ ۱.۳.۱۸۱: همه جاب‌های پس‌زمینه (سینک روزانه، انقضا، تمدید خودکار، بکاپ،
# یادآوری و رزرو حجمی) خاموش‌اند تا تأیید رسید و ساخت کاربر تنها عملیات
# فعال ربات باشد و علت گیرکردن فعال‌سازی روی سرور شلوغ جدا شود.
BACKGROUND_JOBS_ENABLED = False

def start_scheduler(schedule_backup: bool = True):
    """زمان‌بند پس‌زمینه (بدون وابستگی به ایونت‌لوپ ربات).

    بکاپ روزانه اصلی روی JobQueue ربات ثبت می‌شود (schedule_daily_backup در main)
    تا هم ساعت آن از پنل قابل تغییر باشد و هم ارسال به کانال داخل ایونت‌لوپ انجام شود؛
    schedule_backup=True فقط برای وقتی است که JobQueue در دسترس نباشد.
    """
    try:
        ensure_backup_defaults()
    except Exception:  # noqa: BLE001
        pass
    sched = BackgroundScheduler()
    if BACKGROUND_JOBS_ENABLED:
        sched.add_job(check_expiry_job, IntervalTrigger(minutes=10), id="expiry")
        # سینک روزانه MikroTik ساعت ۰۰:۰۰ به وقت ایران (نسخه 1.3.179) — تنها خواندن
        # زمان‌بندی‌شده از سرورها. هنگام استارت ربات هیچ خواندن سنگینی اجرا نمی‌شود
        # تا راه‌اندازی و تأیید رسیدها پشت سینک‌های پس‌زمینه گیر نکنند.
        sched.add_job(daily_mikrotik_sync_job,
                      CronTrigger(hour=0, minute=0, timezone=_BACKUP_TZ),
                      id="daily_mikrotik_sync")
        sched.add_job(auto_renew_job, IntervalTrigger(hours=1), id="autorenew")
        if schedule_backup:
            _bh, _bm = (int(x) for x in get_backup_time().split(":"))
            sched.add_job(backup_job, CronTrigger(hour=_bh, minute=_bm,
                                                  timezone=_BACKUP_TZ), id="backup")
    sched.start()
    return sched
