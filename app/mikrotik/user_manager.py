"""مدیریت کاربران OpenVPN از طریق User Manager (RADIUS) روی MikroTik.

نکات حیاتی (بر اساس مستندات رسمی MikroTik RouterOS 7):
- OpenVPN در میکروتیک مبتنی بر PPP است و User Manager سرور RADIUS آن است،
  لذا محدودیت‌ها روی کاربرهای UM اعمال می‌شود.
- محدودیت حجم: transfer-limit (بایت). وقتی به سقف رسید، UM سشن را قطع و
  ورود بعدی را رد می‌کند.
- انقضا: validity روی پروفایل UM.
- اتصال همزمان: shared-users روی کاربر UM (پیش‌فرض ۱).
- در RouterOS 7 نام کاربر UM فیلد `name` است (در UM قدیمی v6 فیلد `username`
  و پارامتر `customer`)؛ این لایه هر دو را پشتیبانی می‌کند.
- در librouteros فراخوانی api(...) یک generator تنبل است و تا وقتی iterate
  نشود هیچ دستوری روی روتر اجرا نمی‌شود؛ برای همین همه فراخوانی‌های تغییردهنده
  حتماً با list(...) اجرا می‌شوند (تابع _exec).

فرض: روی میکروتیک `/ppp aaa set use-radius=yes` و User Manager به‌عنوان
RADIUS تنظیم شده است.
"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from typing import Optional

try:
    from zoneinfo import ZoneInfo
    _ROUTER_TZ = ZoneInfo("Asia/Tehran")
except Exception:  # noqa: BLE001
    _ROUTER_TZ = timezone(timedelta(hours=3, minutes=30), name="Asia/Tehran")

from app.mikrotik.client import get_api, MikroTikClientError


def _exec(api, path: str, **kwargs) -> list:
    """اجرای اجباری یک فرمان API (مصرف generator) و برگرداندن ردیف‌ها."""
    return list(api(path, **kwargs))


def _rows_where(api, path: str, key: str, value: str) -> list:
    """خواندن همه ردیف‌ها و فیلتر در پایتون.

    عمداً از where در librouteros استفاده نمی‌شود: انکودینگ عملگر آن روی
    نسخه‌های مختلف روتر یکسان نیست و خطای آن بی‌صدا نتیجه خالی می‌داد.
    """
    out = []
    for row in list(api(path)):
        if str(row.get(key)) == str(value):
            out.append(row)
    return out


def _is_timeout_error(e) -> bool:
    """تشخیص تایم‌اوت خواندن/اتصال (TimeoutError سوکت یا متن خطای librouteros)."""
    return (isinstance(e, TimeoutError)
            or "timed out" in str(e).lower()
            or "timeout" in str(e).lower())


def _rows_filtered(api, base_path: str, key: str, value: str) -> list:
    """چاپ فیلترشده سمت سرور با ?key=value (نسخه 1.3.180).

    پاسخ کوچک و سریع برمی‌گردد حتی روی سرور شلوغ؛ چاپ کامل جدول کاربران UM
    روی سرور ایران با تایم‌اوت خواندن مواجه می‌شد (علت رد تأیید رسید #۶).
    اگر روتر/نسخه‌ای فیلتر سمت سرور را نپذیرد (هر خطای غیر تایم‌اوت)، به چاپ
    کامل + فیلتر پایتون برمی‌گردد. تایم‌اوت یعنی اتصال مرده/ناهمگام شده و
    تلاش دوباره روی همان سوکت بی‌فایده است، پس همان‌جا بالا می‌آید.
    """
    try:
        try:
            from librouteros.api.query import Key as _MkKey
        except ImportError:  # نسخه‌هایی که query مستقیم در librouteros است
            from librouteros.query import Key as _MkKey
        _p = api(base_path)
        if type(_p).__name__ != "Path" or not str(type(_p).__module__).startswith("librouteros"):
            raise TypeError("filtered print unsupported by this api object")
        _rows = list(_p.select().where(_MkKey(key) == value))
        return [r for r in _rows if str(r.get(key)) == str(value)]
    except Exception as e:  # noqa: BLE001
        if _is_timeout_error(e):
            raise
        return _rows_where(api, base_path + "/print", key, value)


def _find_um_user(api, username: str) -> list:
    """یافتن کاربر UM با چاپ فیلترشده سمت سرور (نسخه 1.3.180).

    اول فیلد name (ROS7) و اگر نبود فیلد قدیمی username سمت سرور فیلتر
    می‌شود؛ هر دو خالی یعنی کاربر نیست — بدون چاپ کامل جدول. روی سرورهای
    شلوغ، چاپ کامل فهرست کاربران می‌توانست تایم‌اوت خواندن بدهد (نسخه 1.3.177
    آن را به یک چاپ کامل رسانده بود؛ 1.3.180 چاپ کامل را هم حذف کرد).
    """
    _uname = str(username)
    try:
        for _key in ("name", "username"):
            _rows = _rows_filtered(api, "/user-manager/user", _key, _uname)
            _out = [r for r in _rows
                    if str(r.get("name")) == _uname
                    or str(r.get("username")) == _uname]
            if _out:
                return _out
        return []
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        if _is_timeout_error(e):
            raise MikroTikClientError(
                f"timeout: خواندن کاربران سرور برای یافتن «{_uname}» "
                f"طول کشید و سرور پاسخ نداد") from e
        raise


def _activate_profile(api, username: str, profile_name: str, customer: str = "admin") -> None:
    """فعال‌کردن پروفایل برای کاربر: مسیر ROS7 و در صورت خطا مسیر قدیمی v6.

    اگر همه مسیرها خطا بدهند، خطای واقعی روتر (با جزئیات هر تلاش) به‌صورت
    MikroTikClientError پرتاب می‌شود تا در ربات نمایش داده شود.
    """
    errors: list[str] = []
    try:
        _exec(api, "/user-manager/user-profile/add",
              **{"user": username, "profile": profile_name})
    except Exception as e:  # noqa: BLE001 — تلاش با مسیرهای دیگر
        if _is_timeout_error(e):
            # اتصال مرده/ناهمگام است؛ تلاش فرم دیگر روی همان سوکت فقط وقت تلف می‌کند (نسخه 1.3.180)
            raise MikroTikClientError(
                f"timeout: فعال‌سازی پروفایل «{profile_name}» برای «{username}» "
                f"روی سرور طول کشید و سرور پاسخ نداد") from e
        errors.append(f"ROS7 user-profile/add: {e}")
    else:
        # ROS7: فعال‌سازی فوری انتساب جدید (اختیاری؛ نبود فرمان خطا نیست)
        try:
            rows = _rows_filtered(api, "/user-manager/user-profile", "user", username)
            target = next((r for r in rows if str(r.get("profile")) == profile_name), None)
            if target is not None:
                _exec(api, "/user-manager/user-profile/activate-user-profile",
                      **{".id": target[".id"]})
        except Exception:  # noqa: BLE001 — انتساب با starts-when مناسب خودکار فعال می‌شود
            pass
        return
    for args in ({"username": username, "profile": profile_name, "customer": customer},
                 {"numbers": username, "profile": profile_name, "customer": customer}):
        try:
            _exec(api, "/user-manager/user/create-and-activate-profile", **args)
            return
        except Exception as e:  # noqa: BLE001
            if _is_timeout_error(e):
                raise MikroTikClientError(
                    f"timeout: فعال‌سازی پروفایل «{profile_name}» برای «{username}» "
                    f"روی سرور طول کشید و سرور پاسخ نداد") from e
            errors.append(f"v6 create-and-activate-profile: {e}")
    raise MikroTikClientError(
        f"فعال‌سازی پروفایل «{profile_name}» برای کاربر {username} روی سرور ناموفق بود: "
        + " | ".join(errors))


# سرعت استاندارد همه محصولات: دانلود ۷ مگ و آپلود ۷ مگ روی لیمیتیشن UM (نسخه 1.3.146)
PRODUCT_RATE_RX = "7M"
PRODUCT_RATE_TX = "7M"


def _norm_rate(v) -> str:
    return str(v or "").strip().upper().replace(" ", "")


def _set_limitation_rates_on_api(api, lim_name: str,
                                 rate_rx: str = PRODUCT_RATE_RX,
                                 rate_tx: str = PRODUCT_RATE_TX) -> bool:
    """ست‌کردن نرخ دانلود/آپلود یک لیمیتیشن روی MikroTik؛ True یعنی اصلاح شد.

    اگر لیمیتیشن نباشد یا نرخ‌هایش از قبل دقیقاً مطلوب باشند، دست نمی‌خورد.
    """
    _rx = _norm_rate(rate_rx) or PRODUCT_RATE_RX
    _tx = _norm_rate(rate_tx) or PRODUCT_RATE_TX
    _rows = _rows_where(api, "/user-manager/limitation/print", "name", str(lim_name))
    if not _rows:
        return False
    _row = _rows[0]
    if (_norm_rate(_row.get("rate-limit-rx")) == _rx
            and _norm_rate(_row.get("rate-limit-tx")) == _tx):
        return False
    _args = ({".id": _row[".id"]} if _row.get(".id")
             else {"numbers": str(lim_name)})
    _args.update({"rate-limit-rx": _rx, "rate-limit-tx": _tx})
    _exec(api, "/user-manager/limitation/set", **_args)
    return True


def _set_limitation_volume_on_api(api, lim_name: str, volume_bytes) -> bool:
    """ست‌کردن transfer-limit یک لیمیتیشن دقیقاً برابر حجم محصول؛ True یعنی اصلاح شد.

    حجم محصول منبع حقیقت است (نسخه 1.3.147). اگر روی لیمیتیشن به‌جای
    transfer-limit، سقف جدا دانلود/آپلود هم باشد پاک می‌شود تا سقف کل
    محصول حاکم باشد. اگر لیمیتیشن نباشد یا حجمش از قبل درست باشد دست نمی‌خورد.
    """
    _want = int(volume_bytes or 0)
    _rows = _rows_where(api, "/user-manager/limitation/print", "name", str(lim_name))
    if not _rows:
        return False
    _row = _rows[0]
    _cur_transfer = parse_ros_bytes(_row.get("transfer-limit"))
    _has_split = (parse_ros_bytes(_row.get("download-limit")) > 0
                  or parse_ros_bytes(_row.get("upload-limit")) > 0)
    if _cur_transfer == _want and not _has_split:
        return False
    if _cur_transfer == _want and _want == 0 and not _has_split:
        return False
    _args = ({".id": _row[".id"]} if _row.get(".id")
             else {"numbers": str(lim_name)})
    _args["transfer-limit"] = _want
    if _has_split:
        _args.update({"download-limit": "0B", "upload-limit": "0B"})
    _exec(api, "/user-manager/limitation/set", **_args)
    return True


def _linked_limitation_names_on_api(api, profile_name: str) -> list:
    """نام لیمیتیشن‌های لینک‌شده پروفایل از profile-limitation؛ جایگزین: لیمیت هم‌نام."""
    _name = str(profile_name or "").strip()
    _out: list[str] = []
    for _r in list(api("/user-manager/profile-limitation/print")):
        if _row_profile_name(_r) != _name:
            continue
        _ln = str(_r.get("limitation") or _r.get("limitation-name") or "").strip()
        if _ln and _ln not in _out:
            _out.append(_ln)
    if not _out and _rows_where(api, "/user-manager/limitation/print", "name", _name):
        _out = [_name]
    return _out


def ensure_limitation_rates(server_id: int, limitation_name: str,
                            rate_rx: str = PRODUCT_RATE_RX,
                            rate_tx: str = PRODUCT_RATE_TX,
                            volume_bytes=None, fix_rates: bool = True) -> bool:
    """اعمال نرخ استاندارد (و در صورت دادن volume_bytes، حجم محصول) روی یک لیمیتیشن.

    True یعنی دست‌کم یکی از مقادیر روی MikroTik اصلاح شد (نسخه 1.3.146/1.3.147).
    """
    _name = str(limitation_name or "").strip()
    if not _name:
        return False
    try:
        with get_api(server_id) as api:
            _changed = False
            if fix_rates:
                _changed = _set_limitation_rates_on_api(api, _name, rate_rx, rate_tx) or _changed
            if volume_bytes is not None:
                _changed = _set_limitation_volume_on_api(api, _name, volume_bytes) or _changed
            return _changed
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(
            f"اصلاح سرعت/حجم لیمیتیشن «{_name}» روی MikroTik ناموفق بود: {e}") from e


def ensure_limitation_volume(server_id: int, limitation_name: str, volume_bytes) -> bool:
    """اعمال حجم دقیق محصول روی یک لیمیتیشن مشخص (نسخه 1.3.147)."""
    return ensure_limitation_rates(
        server_id, limitation_name, volume_bytes=int(volume_bytes or 0), fix_rates=False)


def ensure_profile_rates(server_id: int, profile_name: str,
                         rate_rx: str = PRODUCT_RATE_RX,
                         rate_tx: str = PRODUCT_RATE_TX,
                         volume_bytes=None, fix_rates: bool = True,
                         fix_volume: bool = False) -> dict:
    """اعمال نرخ استاندارد و/یا حجم دقیق روی همه لیمیتیشن‌های لینک‌شده پروفایل UM.

    نسخه 1.3.146 سرعت (7M/7M) را اصلاح می‌کرد؛ نسخه 1.3.147 در صورت دادن
    volume_bytes، transfer-limit را هم دقیقاً برابر حجم محصول می‌کند.
    لینک‌ها از profile-limitation خوانده می‌شوند؛ اگر لینکی نبود لیمیتیشن
    هم‌نام پروفایل اصلاح می‌شود. برمی‌گرداند:
    {"profile": نام, "limitations": [...], "changed": [...اصلاح‌شده‌ها],
     "volume_changed": [فقط حجمشان اصلاح شد]}
    """
    _name = str(profile_name or "").strip()
    if not _name:
        return {"profile": "", "limitations": [], "changed": [],
                "rate_changed": [], "volume_changed": []}
    _fix_vol = bool(fix_volume or volume_bytes is not None)
    try:
        with get_api(server_id) as api:
            if not _rows_where(api, "/user-manager/profile/print", "name", _name):
                return {"profile": _name, "limitations": [], "changed": [],
                        "rate_changed": [], "volume_changed": []}
            _lim_names = _linked_limitation_names_on_api(api, _name)
            _changed: list[str] = []
            _rate_changed: list[str] = []
            _vol_changed: list[str] = []
            for _ln in _lim_names:
                if fix_rates and _set_limitation_rates_on_api(api, _ln, rate_rx, rate_tx):
                    _rate_changed.append(_ln)
                    _changed.append(_ln)
                if _fix_vol and _set_limitation_volume_on_api(api, _ln, volume_bytes):
                    _vol_changed.append(_ln)
                    if _ln not in _changed:
                        _changed.append(_ln)
            return {"profile": _name, "limitations": _lim_names, "changed": _changed,
                    "rate_changed": _rate_changed, "volume_changed": _vol_changed}
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(
            f"اصلاح سرعت/حجم پروفایل «{_name}» روی MikroTik ناموفق بود: {e}") from e


def ensure_profile_volume(server_id: int, profile_name: str, volume_bytes) -> dict:
    """اعمال حجم دقیق محصول روی لیمیتیشن‌های لینک‌شده پروفایل (نسخه 1.3.147)."""
    return ensure_profile_rates(
        server_id, profile_name, volume_bytes=int(volume_bytes or 0),
        fix_rates=False, fix_volume=True)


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
    rate_limit_mb: int = 7,
) -> str:
    """یک پروفایل و محدودیت UM ایجاد/بازیابی می‌کند و نام پروفایل را برمی‌گرداند.

    validity: رشته مدت اعتبار به فرمت RouterOS، مثلاً '30d' یا '1h'.
    سرعت محصول همیشه 7M دانلود/7M آپلود است (نسخه 1.3.146)؛ rate_limit_mb
    فقط برای سازگاری فراخوانی‌های قدیمی مانده و پیش‌فرضش ۷ است.
    """
    profile_name = f"vpn-{product_name}".replace(" ", "_")[:50]
    try:
        with get_api(server_id) as api:
            # بررسی وجود پروفایل
            existing = _rows_where(api, "/user-manager/profile/print", "name", profile_name)
            if not existing:
                _exec(api, "/user-manager/profile/add", **{
                    "name": profile_name,
                    "validity": validity,
                })
            # محدودیت؛ نرخ همیشه استاندارد محصول (7M/7M) ست و روی لیمیت قبلی هم اصلاح می‌شود
            lim_name = f"{profile_name}-lim"
            _rate = f"{int(rate_limit_mb or 7)}M"
            if not _rows_where(api, "/user-manager/limitation/print", "name", lim_name):
                lim_args = {
                    "name": lim_name,
                    "transfer-limit": int(volume_bytes),
                    "rate-limit-rx": _rate,
                    "rate-limit-tx": _rate,
                }
                _exec(api, "/user-manager/limitation/add", **lim_args)
            else:
                # لیمیتیشن موجود: هم سرعت استاندارد و هم حجم دقیق محصول اصلاح می‌شود (1.3.147)
                _set_limitation_rates_on_api(api, lim_name, _rate, _rate)
                _set_limitation_volume_on_api(api, lim_name, volume_bytes)
            # اتصال پروفایل به محدودیت (همیشه فعال)
            if not _rows_where(api, "/user-manager/profile-limitation/print", "profile", profile_name):
                _exec(api, "/user-manager/profile-limitation/add", **{
                    "profile": profile_name,
                    "limitation": lim_name,
                    "from-time": "0s",
                    "till-time": "23h59m59s",
                })
    except MikroTikClientError as e:  # noqa: BLE001
        if _is_timeout_error(e):
            raise MikroTikClientError(
                f"timeout: آماده‌سازی پروفایل «{profile_name}» روی سرور طول کشید "
                f"و سرور پاسخ نداد") from e
        raise
    return profile_name


def ensure_profile_exact(server_id: int, profile_name: str, volume_bytes: int,
                         validity: str = "30d",
                         rate_rx: str = PRODUCT_RATE_RX,
                         rate_tx: str = PRODUCT_RATE_TX) -> str:
    """ساخت (در صورت نبودن) پروفایل UM با نام دقیق + لیمیت هم‌نام + لینک (نسخه 1.3.143).

    برخلاف ensure_profile_and_limitation، پیشوند vpn- اضافه نمی‌شود؛ نام
    پروفایل دقیقاً همان نامی است که محصول به آن وصل است (مثل 120d-30g).
    لیمیتیشن هم‌نام پروفایل با transfer-limit = حجم محصول ساخته و برای همه
    ساعت (0s تا 23h59m59s) لینک می‌شود؛ سرعت دانلود/آپلود آن همیشه 7M/7M
    ست می‌شود و روی لیمیتیشن موجود هم اصلاح می‌گردد (نسخه 1.3.146).
    نام پروفایل برمی‌گردد.
    """
    _name = str(profile_name or "").strip()
    if not _name:
        raise MikroTikClientError("نام پروفایل User Manager خالی است")
    try:
        with get_api(server_id) as api:
            if not _rows_where(api, "/user-manager/profile/print", "name", _name):
                _exec(api, "/user-manager/profile/add",
                      **{"name": _name, "validity": validity})
            if not _rows_where(api, "/user-manager/limitation/print", "name", _name):
                _exec(api, "/user-manager/limitation/add", **{
                    "name": _name,
                    "transfer-limit": int(volume_bytes or 0),
                    "rate-limit-rx": _norm_rate(rate_rx) or PRODUCT_RATE_RX,
                    "rate-limit-tx": _norm_rate(rate_tx) or PRODUCT_RATE_TX,
                })
            else:
                # لیمیتیشن هم‌نام موجود: هم سرعت 7M/7M و هم حجم دقیق محصول اصلاح می‌شود (1.3.147)
                _set_limitation_rates_on_api(api, _name, rate_rx, rate_tx)
                _set_limitation_volume_on_api(api, _name, volume_bytes)
            if not _rows_where(api, "/user-manager/profile-limitation/print",
                               "profile", _name):
                _exec(api, "/user-manager/profile-limitation/add", **{
                    "profile": _name,
                    "limitation": _name,
                    "from-time": "0s",
                    "till-time": "23h59m59s",
                })
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(
            f"ساخت خودکار پروفایل/لیمیت روی MikroTik ناموفق بود: {e}") from e
    return _name


def list_um_profiles(server_id: int) -> list[str]:
    """نام همه پروفایل‌های User Manager روی سرور (برای اتصال محصول به پروفایل)."""
    names: list[str] = []
    try:
        with get_api(server_id) as api:
            for row in list(api("/user-manager/profile/print")):
                n = row.get("name")
                if n is not None and str(n).strip():
                    names.append(str(n).strip())
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"دریافت فهرست پروفایل‌های UM ناموفق بود: {e}") from e
    return names


def list_um_profiles_detailed(server_id: int) -> list[dict]:
    """جزئیات پروفایل‌های UM سرور برای همگام‌سازی محصول (نسخه 1.3.137).

    برمی‌گرداند: [{name, validity, validity_seconds, starts_when,
                    transfer_limit (بایت اولین لیمیتیشن لینک‌شده یا لیمیت هم‌نام),
                    limitations: [{name, transfer_limit, rate_rx, rate_tx}]}]
    لینک پروفایل↔لیمیتیشن از /user-manager/profile-limitation خوانده می‌شود؛
    اگر لینکی نبود، لیمیت هم‌نام پروفایل به‌عنوان جایگزین در نظر گرفته می‌شود.
    """
    def _to_int(v) -> int:
        try:
            return int(float(str(v).replace(",", "").strip()))
        except (TypeError, ValueError):
            return 0

    try:
        with get_api(server_id) as api:
            _profiles = list(api("/user-manager/profile/print"))
            _limitations = list(api("/user-manager/limitation/print"))
            _links = list(api("/user-manager/profile-limitation/print"))
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"دریافت پروفایل‌های UM ناموفق بود: {e}") from e
    _lim_by_name = {}
    for _r in _limitations:
        _n = _r.get("name")
        if _n is not None and str(_n).strip():
            _lim_by_name[str(_n).strip()] = _r
    _linked: dict[str, list[str]] = {}
    for _r in _links:
        _pn = _row_profile_name(_r)
        _ln = _r.get("limitation") or _r.get("limitation-name")
        if _pn and _ln:
            _linked.setdefault(str(_pn), []).append(str(_ln))
    out: list[dict] = []
    for _r in _profiles:
        _name = str(_r.get("name") or "").strip()
        if not _name:
            continue
        _lim_names = _linked.get(_name) or ([_name] if _name in _lim_by_name else [])
        _lims = []
        for _ln in _lim_names:
            _lr = _lim_by_name.get(_ln)
            if not _lr:
                continue
            _lims.append({
                "name": _ln,
                "transfer_limit": _to_int(_lr.get("transfer-limit")),
                "rate_rx": str(_lr.get("rate-limit-rx") or ""),
                "rate_tx": str(_lr.get("rate-limit-tx") or ""),
            })
        _td = _parse_ros_duration(_r.get("validity"))
        out.append({
            "name": _name,
            "validity": str(_r.get("validity") or ""),
            "validity_seconds": int(_td.total_seconds()) if _td else None,
            "starts_when": str(_r.get("starts-when") or ""),
            "transfer_limit": _lims[0]["transfer_limit"] if _lims else 0,
            "limitations": _lims,
        })
    return out


def create_user(
    server_id: int,
    username: str,
    password: str,
    profile_name: str,
    concurrent_connections: Optional[int] = 3,
    customer: str = "admin",
    comment: str = "",
) -> str:
    """کاربر UM را می‌سازد، تعداد اتصال همزمان را ست می‌کند و پروفایل را فعال می‌کند.

    ابتدا فرم ROS7 (name=) و در صورت خطا فرم قدیمی (username=/customer=) امتحان می‌شود.
    concurrent_connections=None یعنی shared-users دست نخورد و پیش‌فرض MikroTik/پروفایل اعمال شود.
    """
    with get_api(server_id) as api:
        if _find_um_user(api, username):
            raise MikroTikClientError(f"نام کاربری {username} روی سرور تکراری است")
        created = False
        last_exc: Optional[Exception] = None
        _shared = {} if concurrent_connections is None else {
            "shared-users": int(concurrent_connections)}
        _cmt = {"comment": str(comment)} if str(comment or "") else {}
        attempts = (
            {"name": username, "password": password, **_shared, **_cmt},
            {"username": username, "password": password, "customer": customer, **_shared, **_cmt},
        )
        for args in attempts:
            try:
                _exec(api, "/user-manager/user/add", **args)
                created = True
                break
            except Exception as e:  # noqa: BLE001 — تلاش با فرم دیگر
                if _is_timeout_error(e):
                    # سوکت مرده است؛ فرم دوم روی همان اتصال بی‌فایده است و فقط صدها
                    # ثانیه وقت و تلاش مجدد هندلر را می‌سوزاند (نسخه 1.3.180)
                    raise MikroTikClientError(
                        f"timeout: ساخت کاربر «{username}» روی سرور طول کشید "
                        f"و سرور پاسخ نداد") from e
                last_exc = e
        if not created:
            raise MikroTikClientError(f"ساخت کاربر روی سرور ناموفق بود: {last_exc}")
        _activate_profile(api, username, profile_name, customer)
    return username


def set_concurrent_limit(server_id: int, username: str, concurrent: int) -> None:
    with get_api(server_id) as api:
        users = _find_um_user(api, username)
        if not users:
            raise MikroTikClientError("کاربر یافت نشد")
        _exec(api, "/user-manager/user/set", **{
            ".id": users[0][".id"],
            "shared-users": int(concurrent),
        })


def get_all_user_comments(server_id: int) -> dict:
    """کامنت همه کاربران سرور به‌صورت {username: comment} (نسخه 1.3.151).

    کامنت کاربر UM اولویت دارد؛ برای کاربرانی که فقط PPP Secret هستند از
    کامنت سکرت خوانده می‌شود. کاربر بدون کامنت با مقدار خالی در نقشه می‌آید.
    """
    out: dict[str, str] = {}
    try:
        with get_api(server_id) as api:
            for u in list(api("/user-manager/user/print")):
                uname = u.get("name") if u.get("name") is not None else u.get("username")
                if uname is None or not str(uname).strip():
                    continue
                out[str(uname).strip()] = str(u.get("comment") or "")
            for s in list(api("/ppp/secret/print")):
                sname = str(s.get("name") or "").strip()
                if not sname or sname in out:
                    continue
                out[sname] = str(s.get("comment") or "")
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"دریافت کامنت کاربران ناموفق بود: {e}") from e
    return out


def get_user_comment(server_id: int, username: str):
    """کامنت یک کاربر روی سرور (نسخه 1.3.151): UM اول، بعد PPP Secret.

    رشته (شاید خالی) یعنی کاربر هست ولی کامنت ندارد/دارد؛ None یعنی کاربر
    روی این سرور یافت نشد.
    """
    _name = str(username or "").strip()
    if not _name:
        return None
    try:
        with get_api(server_id) as api:
            rows = _find_um_user(api, _name)
            if rows:
                return str(rows[0].get("comment") or "")
            secrets = _rows_where(api, "/ppp/secret/print", "name", _name)
            if secrets:
                return str(secrets[0].get("comment") or "")
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"خواندن کامنت کاربر ناموفق بود: {e}") from e
    return None


def set_user_comment(server_id: int, username: str, comment: str) -> bool:
    """ست‌کردن کامنت کاربر روی MikroTik (نسخه 1.3.151): UM اول، بعد PPP Secret.

    True یعنی ست شد؛ False یعنی کاربر روی سرور یافت نشد.
    """
    _name = str(username or "").strip()
    if not _name:
        return False
    _cmt = str(comment or "")
    try:
        with get_api(server_id) as api:
            rows = _find_um_user(api, _name)
            if rows:
                _r = rows[0]
                _args = ({".id": _r[".id"]} if _r.get(".id")
                         else {"numbers": _name})
                _args["comment"] = _cmt
                _exec(api, "/user-manager/user/set", **_args)
                return True
            secrets = _rows_where(api, "/ppp/secret/print", "name", _name)
            if secrets:
                _r = secrets[0]
                _args = ({".id": _r[".id"]} if _r.get(".id")
                         else {"numbers": _name})
                _args["comment"] = _cmt
                _exec(api, "/ppp/secret/set", **_args)
                return True
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"ثبت کامنت کاربر روی MikroTik ناموفق بود: {e}") from e
    return False


def set_user_password(server_id: int, username: str, password: str) -> None:
    """تنظیم رمز عبور کاربر UM موجود (برای تحویل رمز تازه پس از تمدید دوم اکانت ایمپورت‌شده)."""
    with get_api(server_id) as api:
        users = _find_um_user(api, username)
        if not users:
            raise MikroTikClientError("کاربر یافت نشد")
        _exec(api, "/user-manager/user/set", **{
            ".id": users[0][".id"],
            "password": password,
        })


def get_user_password(server_id: int, username: str) -> Optional[str]:
    """خواندن رمز فعلی کاربر از MikroTik بدون هیچ تغییری روی سرور.

    اول از User Manager و اگر آنجا برنگشت از PPP Secret خوانده می‌شود؛
    None یعنی سرور رمز این کاربر را برنمی‌گرداند (یا کاربر یافت نشد).
    """
    def _usable(v) -> Optional[str]:
        if v is None:
            return None
        _s = str(v).strip()
        if not _s or set(_s) <= {"*"}:
            return None
        return _s

    try:
        with get_api(server_id) as api:
            users = _find_um_user(api, username)
            if users:
                _pw = _usable(users[0].get("password"))
                if _pw:
                    return _pw
            secrets = _rows_where(api, "/ppp/secret/print", "name", username)
            if secrets:
                return _usable(secrets[0].get("password"))
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"خواندن رمز از سرور ناموفق بود: {e}") from e
    return None


def enable_user(server_id: int, username: str) -> None:
    with get_api(server_id) as api:
        users = _find_um_user(api, username)
        if users:
            _exec(api, "/user-manager/user/set",
                  **{".id": users[0][".id"], "disabled": "no"})


def disable_user(server_id: int, username: str) -> None:
    """غیرفعال‌سازی (قطع سشن فعال نیازمند RADIUS incoming accept=yes)."""
    with get_api(server_id) as api:
        users = _find_um_user(api, username)
        if users:
            _exec(api, "/user-manager/user/set",
                  **{".id": users[0][".id"], "disabled": "yes"})


def set_user_disabled(server_id: int, username: str, disabled: bool) -> bool:
    """فعال/غیرفعال‌کردن کاربر روی سرور در هر دو منبع (UM و PPP Secret هم‌نام).

    اگر کاربر در هیچ منبعی روی سرور نباشد MikroTikClientError می‌دهد.
    """
    _val = "yes" if disabled else "no"
    _found = False
    with get_api(server_id) as api:
        for _u in _find_um_user(api, username):
            _exec(api, "/user-manager/user/set",
                  **{".id": _u[".id"], "disabled": _val})
            _found = True
        for _sec in _rows_where(api, "/ppp/secret/print", "name", username):
            _args = {".id": _sec[".id"]} if _sec.get(".id") else {"numbers": str(username)}
            _args["disabled"] = _val
            _exec(api, "/ppp/secret/set", **_args)
            _found = True
    if not _found:
        raise MikroTikClientError("کاربر روی سرور یافت نشد")
    return True


def renew_user(
    server_id: int,
    username: str,
    profile_name: str,
    concurrent_connections: Optional[int] = 3,
    password: Optional[str] = None,
) -> None:
    """تمدید کاربر موجود با پروفایل جدید و صفرشدن واقعی مصرف (نسخه 1.3.118).

    شمارنده مصرف در UM روی خودِ کاربر و سشن‌هایش است، نه روی انتساب پروفایل؛
    پس صرفِ عوض‌کردن پروفایل مصرف را صفر نمی‌کند (تجربه مدیر). اگر رمز کاربر
    معلوم باشد (اکانت‌های ربات)، کاربر UM حذف و با همان رمز از نو ساخته و
    پروفایل انتخابی به آن فعال می‌شود تا مصرف کامل صفر شود — همان روال دستی
    «کپی یوزر/پسورد، حذف کاربر، ساخت مجدد و اختصاص پروفایل». اگر رمز معلوم
    نباشد (ایمپورت‌شده‌های بدون رمز ذخیره‌شده)، رمز فعلی دست نمی‌خورد: همه
    انتساب‌های پروفایل و سشن‌های کاربر حذف و پروفایل جدید فعال می‌شود.
    در هر دو حالت کاربر از حالت disabled خارج می‌شود.
    توجه: اگر سشن فعال باشد، کاربر باید یک‌بار قطع/وصل شود تا اعمال شود.
    """
    with get_api(server_id) as api:
        users = _find_um_user(api, username)
        if not users:
            raise MikroTikClientError("کاربر یافت نشد")
        _old_row = users[0]
        uid = _old_row[".id"]
        try:
            _sv = _old_row.get("shared-users")
            _old_shared = (int(_sv) if _sv is not None
                           and str(_sv).strip().lower() != "unlimited" else None)
        except (TypeError, ValueError):
            _old_shared = None
        _eff_conc = (concurrent_connections if concurrent_connections is not None
                     else _old_shared)
        if password:
            # حذف کاربر UM: سشن‌ها، انتساب‌ها و شمارنده مصرفش هم پاک می‌شود
            _exec(api, "/user-manager/user/remove", **{".id": uid})
            _recreate = True
        else:
            _recreate = False
            # حذف همه انتساب‌های پروفایل فعلی (با هر نام فیلد ممکن برای کاربر)
            for _up in list(api("/user-manager/user-profile/print")):
                if _profile_row_user(_up) == username and _up.get(".id"):
                    _exec(api, "/user-manager/user-profile/remove",
                          **{".id": _up[".id"]})
            # حذف سشن‌های کاربر تا شمارنده مصرف تجمیعی هم صفر شود (بهترین تلاش)
            try:
                for _s in list(api("/user-manager/session/print")):
                    _su = next((str(_s.get(_k)) for _k in
                                ("user", "username", "user-name")
                                if _s.get(_k) is not None), None)
                    if _su == username and _s.get(".id"):
                        _exec(api, "/user-manager/session/remove",
                              **{".id": _s[".id"]})
            except Exception:  # noqa: BLE001 — نبودن مسیر سشن در این نسخه خطای تمدید نیست
                pass
        # قطع سشن فعال PPP هم‌نام (بهترین تلاش) تا آمار سشن هم از صفر شروع شود
        try:
            for _pa in list(api("/ppp/active/print")):
                if str(_pa.get("name") or "") == username and _pa.get(".id"):
                    _exec(api, "/ppp/active/remove", **{".id": _pa[".id"]})
        except Exception:  # noqa: BLE001 — نبودن PPP در این سرور خطای تمدید نیست
            pass
    if _recreate:
        # ساخت مجدد کاربر با همان رمز + پروفایل جدید (create_user shared و انتساب را هم انجام می‌دهد)
        create_user(server_id, username, password, profile_name, _eff_conc)
        with get_api(server_id) as api:
            _users = _find_um_user(api, username)
            if _users:
                _args = {".id": _users[0][".id"], "disabled": "no"}
                if _eff_conc is not None:
                    _args["shared-users"] = int(_eff_conc)
                _exec(api, "/user-manager/user/set", **_args)
        return
    with get_api(server_id) as api:
        # فعال‌سازی پروفایل جدید و تنظیم اتصال همزمان
        _activate_profile(api, username, profile_name)
        _users = _find_um_user(api, username)
        if _users:
            _set_args = {".id": _users[0][".id"], "disabled": "no"}
            if concurrent_connections is not None:
                _set_args["shared-users"] = int(concurrent_connections)
            _exec(api, "/user-manager/user/set", **_set_args)


def delete_user(server_id: int, username: str) -> None:
    """حذف کاربر از MikroTik: کاربر UM (با انتساب‌های پروفایلش) و اگر بود PPP Secret هم‌نامش.

    نبودن کاربر روی سرور خطا نیست (حذف تکراری بی‌اثر است)؛ خطای اتصال/اجرا پرتاب می‌شود.
    """
    with get_api(server_id) as api:
        users = _find_um_user(api, username)
        if users:
            _u = users[0]
            _args = {".id": _u[".id"]} if _u.get(".id") else {"numbers": str(username)}
            _exec(api, "/user-manager/user/remove", **_args)
        for _sec in _rows_where(api, "/ppp/secret/print", "name", username):
            _args = {".id": _sec[".id"]} if _sec.get(".id") else {"numbers": str(username)}
            _exec(api, "/ppp/secret/remove", **_args)


def list_ppp_profiles(server_id: int) -> list[str]:
    """نام همه پروفایل‌های PPP روی سرور (برای ساخت سکرت PPP؛ نسخه 1.3.141)."""
    names: list[str] = []
    try:
        with get_api(server_id) as api:
            for row in list(api("/ppp/profile/print")):
                n = row.get("name")
                if n is not None and str(n).strip():
                    names.append(str(n).strip())
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"دریافت پروفایل‌های PPP ناموفق بود: {e}") from e
    return names


def list_ppp_secrets(server_id: int) -> list[dict]:
    """فهرست سکرت‌های PPP سرور برای انتخاب قالب (نسخه 1.3.141).

    برمی‌گرداند: [{name, service, profile, caller_id, local_address,
                    remote_address, comment}]
    """
    out: list[dict] = []
    try:
        with get_api(server_id) as api:
            for row in list(api("/ppp/secret/print")):
                n = row.get("name")
                if n is not None and str(n).strip():
                    out.append({
                        "name": str(n).strip(),
                        "service": str(row.get("service") or "any"),
                        "profile": str(row.get("profile") or "default"),
                        "caller_id": str(row.get("caller-id") or ""),
                        "local_address": str(row.get("local-address") or ""),
                        "remote_address": str(row.get("remote-address") or ""),
                        "comment": str(row.get("comment") or ""),
                    })
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"دریافت سکرت‌های PPP ناموفق بود: {e}") from e
    return out


def get_ppp_secret(server_id: int, name: str) -> Optional[dict]:
    """یک سکرت PPP با نام مشخص یا None (نسخه 1.3.141)."""
    target = str(name or "").strip()
    for s in list_ppp_secrets(server_id):
        if s["name"] == target:
            return s
    return None


def create_ppp_secret(server_id: int, name: str, password: str,
                      service: str = "any", profile: str = "default",
                      caller_id: str = "", local_address: str = "",
                      remote_address: str = "", comment: str = "") -> str:
    """ساخت سکرت PPP روی MikroTik دقیقاً مثل PPP ▸ Secrets (نسخه 1.3.141).

    /ppp/secret/add با name/password/service/profile؛ فیلدهای خالی (caller-id،
    آدرس‌ها، comment) ارسال نمی‌شوند تا پیش‌فرض‌های خود روتر اعمال شوند.
    اگر سکرتی با این نام از قبل باشد خطا می‌دهد. نام سکرت برمی‌گردد.
    """
    _name = str(name or "").strip()
    if not _name:
        raise MikroTikClientError("نام کاربری سکرت PPP خالی است")
    _pw = str(password or "").strip() or _name
    try:
        with get_api(server_id) as api:
            if _rows_where(api, "/ppp/secret/print", "name", _name):
                raise MikroTikClientError(
                    f"سکرت PPP «{_name}» روی این سرور از قبل وجود دارد")
            _args = {
                "name": _name, "password": _pw,
                "service": str(service or "any"),
                "profile": str(profile or "default"),
                "disabled": "no",
            }
            if caller_id:
                _args["caller-id"] = str(caller_id)
            if local_address:
                _args["local-address"] = str(local_address)
            if remote_address:
                _args["remote-address"] = str(remote_address)
            if comment:
                _args["comment"] = str(comment)
            _exec(api, "/ppp/secret/add", **_args)
    except MikroTikClientError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MikroTikClientError(f"ساخت سکرت PPP ناموفق بود: {e}") from e
    return _name


def parse_ros_bytes(value) -> int:
    """تبدیل مقدار بایت RouterOS به int؛ عدد خام یا انسانی مثل 4.7GiB / 986.6MiB."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if not s:
        return 0
    try:
        return int(float(s))
    except ValueError:
        pass
    mult = {"": 1, "b": 1, "kib": 1024, "kb": 1024, "k": 1024,
            "mib": 1024 ** 2, "mb": 1024 ** 2, "m": 1024 ** 2,
            "gib": 1024 ** 3, "gb": 1024 ** 3, "g": 1024 ** 3,
            "tib": 1024 ** 4, "tb": 1024 ** 4, "t": 1024 ** 4}
    low = s.lower()
    for suffix in ("kib", "mib", "gib", "tib", "kb", "mb", "gb", "tb",
                   "k", "m", "g", "t", "b"):
        if low.endswith(suffix):
            try:
                return int(round(float(low[: -len(suffix)].strip()) * mult[suffix]))
            except ValueError:
                return 0
    return 0


def _monitor_row(api, path: str, attempts: list[dict]) -> Optional[dict]:
    for args in attempts:
        try:
            res = list(api(path, **args))
        except Exception:  # noqa: BLE001 — تلاش بعدی
            continue
        if res:
            return dict(res[0])
    return None


def _um_stats_row(row: dict) -> dict:
    return {
        "total-download": parse_ros_bytes(row.get("total-download", row.get("download"))),
        "total-upload": parse_ros_bytes(row.get("total-upload", row.get("upload"))),
        "active-sessions": row.get("active-sessions"),
        "actual-profile": row.get("actual-profile"),
    }


def _ppp_secret_stats(api, username: str) -> Optional[dict]:
    """فالبک برای یوزرهای فقط PPP Secret (در UM نیستند): آمار سشن فعال فعلی."""
    secrets = _rows_where(api, "/ppp/secret/print", "name", username)
    if not secrets:
        return None
    sid = secrets[0].get(".id")
    attempts = ([{".id": sid, "once": "yes"}] if sid else []) + [
        {"name": username, "once": "yes"}]
    row = _monitor_row(api, "/ppp/secret/monitor", attempts)
    if not row:
        return None
    return {
        "total-download": parse_ros_bytes(row.get("bytes-out")),
        "total-upload": parse_ros_bytes(row.get("bytes-in")),
        "_session_only": True,
    }


def get_user_stats(server_id: int, username: str) -> Optional[dict]:
    """آمار مصرف یک کاربر از UM monitor.

    نکته مهم RouterOS: فرمان monitor با name=/username= خالی برمی‌گردد؛ باید با
    .id داخلی کاربر (از print) و once=yes صدا زده شود. برای یوزرهایی که فقط در
    MikroTik به‌صورت PPP Secret ساخته شده‌اند (کاربر UM نیستند)، از مانیتور
    سکرت PPP آمار سشن فعال خوانده می‌شود (_session_only=True).
    مقادیر total-download/total-upload همیشه به صورت int بایت برگردانده می‌شوند.
    """
    try:
        with get_api(server_id) as api:
            users = _find_um_user(api, username)
            if users:
                uid = users[0].get(".id")
                attempts = ([{".id": uid, "once": "yes"}] if uid else []) + [
                    {"name": username, "once": "yes"},
                    {"username": username, "once": "yes"},
                ]
                row = _monitor_row(api, "/user-manager/user/monitor", attempts)
                if row:
                    return _um_stats_row(row)
            return _ppp_secret_stats(api, username)
    except Exception:  # noqa: BLE001
        return None


def get_all_user_stats(server_id: int) -> dict[str, dict]:
    """آمار مصرف همه کاربران یک سرور در یک اتصال (برای سینک دوره‌ای).

    کلید نقشه نام کاربر است؛ برای یوزرهای UM از monitor با .id و برای
    سکرت‌های PPP بدون کاربر UM از مانیتور سکرت (فقط سشن فعال) آمار می‌آید.
    """
    out: dict[str, dict] = {}
    with get_api(server_id) as api:
        for u in list(api("/user-manager/user/print")):
            raw_name = u.get("name") if u.get("name") is not None else u.get("username")
            if raw_name is None or not str(raw_name).strip():
                continue
            name = str(raw_name)
            uid = u.get(".id")
            attempts = ([{".id": uid, "once": "yes"}] if uid else []) + [
                {"name": name, "once": "yes"}]
            row = _monitor_row(api, "/user-manager/user/monitor", attempts)
            if row:
                out[name] = _um_stats_row(row)
        for s in list(api("/ppp/secret/print")):
            raw_name = s.get("name")
            if raw_name is None or not str(raw_name).strip():
                continue
            name = str(raw_name)
            if name in out:
                continue
            stats = _ppp_secret_stats(api, name)
            if stats:
                out[name] = stats
    return out


def _limitation_total(row: dict) -> int:
    """سقف حجم یک لیمیتیشن UM به بایت: transfer-limit، وگرنه دانلود+آپلود."""
    transfer = parse_ros_bytes(row.get("transfer-limit"))
    if transfer > 0:
        return transfer
    return (parse_ros_bytes(row.get("download-limit"))
            + parse_ros_bytes(row.get("upload-limit")))


# فیلد اصلی انقضا در /user-manager/user-profile/print برابر `end-time` است (فقط‌خواندنی؛
# تاریخ میلادی، یا ثابت‌های unlimited/not-yet-running)؛ بقیه کلیدها سازگاری با نسخه‌های دیگرند.
_EXPIRY_KEYS = ("end-time", "end_time", "valid-till", "valid-to", "valid-until",
              "expires-at", "expiry-time", "expiry", "expires", "expire-time",
              "expiration-time", "expiration", "end", "till")
_MONTHS = {m: i + 1 for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}


def _parse_ros_datetime(value) -> Optional[datetime]:
    """تبدیل تاریخ MikroTik (میلادی) به datetime آگاه UTC برای ذخیره در دیتابیس.

    فرمت‌های ISO و فرمت RouterOS (مثل jan/15/2026) پشتیبانی می‌شوند؛ زمانِ بدون
    منطقه زمانی، ساعت محلی روتر (تهران) فرض و به UTC تبدیل می‌شود تا نمایش
    شمسی (fmt_dt) همان ساعت دیواری روتر را نشان دهد.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        _dt = value
    else:
        _s = str(value).strip()
        if not _s:
            return None
        if _s.lower() in ("unlimited", "not-yet-running", "never", "none", "-", "0"):
            return None
        _dt = None
        try:
            _dt = datetime.fromisoformat(_s.replace("Z", "+00:00"))
        except ValueError:
            pass
        if _dt is None:
            for _fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                         "%b/%d/%Y %H:%M:%S", "%b/%d/%Y %H:%M", "%b/%d/%Y",
                         "%d/%b/%Y %H:%M:%S", "%d/%b/%Y"):
                try:
                    _dt = datetime.strptime(_s, _fmt)
                    break
                except ValueError:
                    continue
        if _dt is None:
            import re as _re
            _m = _re.match(r"([A-Za-z]{3,9})[/-](\d{1,2})[/-](\d{4})"
                           r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", _s) or \
                _re.match(r"(\d{1,2})[/-]([A-Za-z]{3,9})[/-](\d{4})"
                          r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", _s)
            if _m:
                _g = _m.groups()
                if _g[0].isalpha():
                    _mon = _MONTHS.get(_g[0][:3].lower())
                    _day, _yr = int(_g[1]), int(_g[2])
                else:
                    _mon = _MONTHS.get(_g[1][:3].lower())
                    _day, _yr = int(_g[0]), int(_g[2])
                if _mon:
                    try:
                        _dt = datetime(_yr, _mon, _day, int(_g[3] or 0),
                                       int(_g[4] or 0), int(_g[5] or 0))
                    except ValueError:
                        _dt = None
        if _dt is None:
            return None
    if _dt.tzinfo is None:
        _dt = _dt.replace(tzinfo=_ROUTER_TZ)
    return _dt.astimezone(timezone.utc)


def _row_expiry(row: dict) -> Optional[datetime]:
    for _k in _EXPIRY_KEYS:
        if row.get(_k) not in (None, ""):
            _dt = _parse_ros_datetime(row.get(_k))
            if _dt is not None:
                return _dt
    return None


def _expiry_state_rank(state) -> int:
    """رتبه اعتبار ردیف user-profile برای انتخاب انقضا؛ running-active معتبرترین است."""
    _s = str(state or "").strip().lower().replace(" ", "-")
    return {"running-active": 40, "running": 30, "waiting": 20,
            "not-yet-running": 20, "used": 5}.get(_s, 10)


def _chosen_profile_expiry(vals) -> Optional[datetime]:
    """از میان [(state, end-time)] یک کاربر، انقضای معتبرترین ردیف (در رتبه یکسان، دیرترین تاریخ)."""
    if not vals:
        return None
    _best = max(_expiry_state_rank(st) for st, _d in vals)
    _cands = [_d for st, _d in vals if _expiry_state_rank(st) == _best]
    return max(_cands) if _cands else None


def _profile_row_user(row: dict) -> Optional[str]:
    for _k in ("user", "username", "user-name"):
        _v = row.get(_k)
        if _v is not None and str(_v).strip():
            return str(_v)
    return None


# مدت اعتبار پیش‌فرض پروفایل UM وقتی validity آن روی سرور پیدا نشود: ۳۰ روز
_DEFAULT_VALIDITY = timedelta(days=30)


def _parse_ros_duration(value) -> Optional[timedelta]:
    """تبدیل مدت اعتبار پروفایل UM (مثل 30d یا 1w2d) به timedelta؛ unlimited/0 یعنی None."""
    if value is None:
        return None
    if isinstance(value, timedelta):
        return value or None
    _s = str(value).strip().lower()
    if not _s or _s in ("unlimited", "never", "none", "-"):
        return None
    if _s.isdigit():
        _secs = int(_s)
        return timedelta(seconds=_secs) if _secs else None
    import re as _re
    _units = {"w": timedelta(weeks=1), "d": timedelta(days=1),
              "h": timedelta(hours=1), "m": timedelta(minutes=1),
              "s": timedelta(seconds=1)}
    _total = timedelta(0)
    _found = False
    for _num, _unit in _re.findall(r"(\d+(?:\.\d+)?)(w|d|h|m|s)", _s):
        _total += float(_num) * _units[_unit]
        _found = True
    return _total if (_found and _total) else None


def _profile_validities(api) -> dict[str, timedelta]:
    """{نام پروفایل UM: validity} از روی /user-manager/profile/print."""
    out: dict[str, timedelta] = {}
    for _r in list(api("/user-manager/profile/print")):
        _n = _r.get("name")
        if _n is None or not str(_n).strip():
            continue
        _v = _parse_ros_duration(_r.get("validity"))
        if _v is not None:
            out[str(_n)] = _v
    return out


def _row_profile_name(row: dict) -> Optional[str]:
    for _k in ("profile", "profile-name"):
        _v = row.get(_k)
        if _v is not None and str(_v).strip():
            return str(_v)
    return None


def _chosen_profile_row(vals):
    """ردیف معتبرتر [(state, end-time, profile)] را برمی‌گرداند (همان رتبه‌بندی انقضا)."""
    if not vals:
        return None
    _best = max(_expiry_state_rank(st) for st, _d, _p in vals)
    _cands = [_v for _v in vals if _expiry_state_rank(_v[0]) == _best]
    return max(_cands, key=lambda _v: _v[1]) if _cands else None


def _profile_times_map(api) -> dict[str, tuple]:
    """{username: (end-time, start)} هر کاربر UM از روی user-profile روی MikroTik.

    start = end-time منهای validity پروفایل همان ردیف (پیش‌فرض ۳۰ روز وقتی validity
    پروفایل پیدا نشود)؛ برای پروفایل ۳۰روزه شروع دقیقاً ۳۰ روز قبل از انقضاست.
    """
    try:
        _validities = _profile_validities(api)
    except Exception:  # noqa: BLE001 - بدون validityها با پیش‌فرض ۳۰ روز ادامه یابد
        _validities = {}
    _by_user: dict[str, list] = {}
    for _up in list(api("/user-manager/user-profile/print")):
        _uname = _profile_row_user(_up)
        if _uname is None:
            continue
        _dt = _row_expiry(_up)  # اولویت اول با end-time همین user-profile است
        if _dt is not None:
            _by_user.setdefault(_uname, []).append(
                (str(_up.get("state") or ""), _dt, _row_profile_name(_up)))
    out: dict[str, tuple] = {}
    for _user, _vals in _by_user.items():
        _ch = _chosen_profile_row(_vals)
        if _ch is not None:
            _dt = _ch[1]
            out[_user] = (_dt, _dt - _validities.get(_ch[2] or "", _DEFAULT_VALIDITY))
    if not out:
        for _u in list(api("/user-manager/user/print")):
            _uname = _u.get("name") if _u.get("name") is not None else _u.get("username")
            if _uname is None or not str(_uname).strip():
                continue
            _dt = _row_expiry(_u)
            if _dt is not None:
                out[str(_uname)] = (_dt, _dt - _DEFAULT_VALIDITY)
    return out


def get_all_expiries(server_id: int) -> dict[str, datetime]:
    """تاریخ انقضای هر کاربر UM از user-profile روی MikroTik: {username: expires_at}.

    برای هر کاربر، end-time ردیف user-profile او خوانده می‌شود و ردیف معتبرتر
    (running-active ← running ← waiting ← used) ملاک است؛ ردیف unlimited یعنی
    بدون انقضا و در نقشه نمی‌آید. اگر user-profile چیزی برنگرداند، ردیف خود
    کاربر UM هم برای فیلدهای انقضا بررسی می‌شود.
    """
    with get_api(server_id) as api:
        return {_u: _exp for _u, (_exp, _st) in _profile_times_map(api).items()}


def get_all_starts(server_id: int) -> dict[str, datetime]:
    """تاریخ شروع هر کاربر UM: end-time پروفایلش منهای validity همان پروفایل.

    روی MikroTik فیلد مستقلی برای شروع وجود ندارد؛ شروع از انقضا به عقب حساب
    می‌شود (برای پروفایل ۳۰روزه دقیقاً ۳۰ روز قبل از انقضا). اگر validity
    پروفایل پیدا نشود ۳۰ روز پیش‌فرض گرفته می‌شود.
    """
    with get_api(server_id) as api:
        return {_u: _st for _u, (_exp, _st) in _profile_times_map(api).items()}


def get_user_start(server_id: int, username: str) -> Optional[datetime]:
    """تاریخ شروع یک کاربر UM (= end-time منهای validity پروفایلش) یا None."""
    with get_api(server_id) as api:
        _t = _profile_times_map(api).get(str(username))
        return _t[1] if _t else None


def get_user_expiry(server_id: int, username: str) -> Optional[datetime]:
    """تاریخ انقضای یک کاربر UM از user-profile روی MikroTik (یا None)."""
    with get_api(server_id) as api:
        _rows = _rows_where(api, "/user-manager/user-profile/print", "user", username)
        _vals = []
        for _r in _rows:
            _dt = _row_expiry(_r)
            if _dt is not None:
                _vals.append((str(_r.get("state") or ""), _dt))
        if _vals:
            return _chosen_profile_expiry(_vals)
        for _r in _find_um_user(api, username):
            _dt = _row_expiry(_r)
            if _dt is not None:
                return _dt
    return None


def get_all_volume_limits(server_id: int) -> dict[str, int]:
    """محدودیت حجم هر کاربر UM از روی پروفایلش: {username: volume_limit_bytes}.

    مسیر: user-profile (کاربر ← پروفایل، ترجیحاً running-active) ←
    profile-limitation (پروفایل ← لیمیتیشن) ← limitation (transfer-limit یا
    دانلود+آپلود). اگر چند لیمیتیشن باشد بزرگ‌ترین سقف ملاک است؛ پروفایل بدون
    محدودیت یعنی ۰ (نامحدود). کاربری که هیچ انتساب پروفایلی ندارد در نقشه نیست.
    """
    with get_api(server_id) as api:
        lim_by_name: dict[str, int] = {}
        for r in list(api("/user-manager/limitation/print")):
            if r.get("name") is not None:
                lim_by_name[str(r["name"])] = _limitation_total(r)
        lim_by_profile: dict[str, list[str]] = {}
        for pl in list(api("/user-manager/profile-limitation/print")):
            if pl.get("profile") is not None and pl.get("limitation") is not None:
                lim_by_profile.setdefault(str(pl["profile"]), []).append(
                    str(pl["limitation"]))
        prof_by_user: dict[str, list[tuple[str, str]]] = {}
        for up in list(api("/user-manager/user-profile/print")):
            if up.get("user") is not None and up.get("profile") is not None:
                prof_by_user.setdefault(str(up["user"]), []).append(
                    (str(up.get("state") or ""), str(up["profile"])))
    out: dict[str, int] = {}
    for user, profs in prof_by_user.items():
        chosen = [p for s, p in profs if s == "running-active"] or [p for _, p in profs]
        vals = [lim_by_name[lname] for p in chosen
                for lname in lim_by_profile.get(p, []) if lname in lim_by_name]
        out[user] = max(vals) if vals else 0
    return out


def fetch_existing_users(server_id: int) -> tuple[list[dict], list[str]]:
    """خواندن کاربران موجود از هر دو منبع UM و PPP Secret، به‌صورت مستقل.

    خطای یک منبع، نتیجه منبع دیگر را از بین نمی‌برد. برمی‌گرداند:
    (users, errors) — errors لیست خطاهای متنی هر منبع است.
    در ROS7 نام کاربر UM فیلد `name` است؛ در UM قدیمی `username` (هر دو خوانده می‌شوند).
    """
    users: list[dict] = []
    errors: list[str] = []

    def _is_yes(v) -> bool:
        return v is True or str(v).strip().lower() in ("yes", "true", "1")

    def _as_name(v) -> str:
        # librouteros نام‌های صرفاً عددی را int برمی‌گرداند؛ همیشه رشته‌ای کن
        return "" if v is None else str(v).strip()

    _um_states: dict[str, list[str]] = {}
    _um_profiles: dict[str, list[str]] = {}
    # کاربران UM و وضعیت انتساب پروفایلشان در یک سشن (بهینه‌سازی 1.3.119)
    try:
        with get_api(server_id) as api:
            for u in api("/user-manager/user/print"):
                uname = _as_name(u.get("name") if u.get("name") is not None else u.get("username"))
                if not uname:
                    continue
                shared = u.get("shared-users", "1")
                if str(shared).strip().lower() == "unlimited":
                    shared = "1"
                users.append({
                    "source": "user-manager",
                    "username": uname,
                    "disabled": _is_yes(u.get("disabled", "no")),
                    "shared_users": shared,
                    "comment": str(u.get("comment") or ""),
                })
            # وضعیت انتساب پروفایل هر کاربر UM (used/running/...) در همان سشن
            try:
                for _up in list(api("/user-manager/user-profile/print")):
                    _un = _profile_row_user(_up)
                    if not _un:
                        continue
                    _st = str(_up.get("state") or "").strip()
                    if _st and _st not in _um_states.setdefault(_un, []):
                        _um_states[_un].append(_st)
                    _pn = _row_profile_name(_up)
                    if _pn and _pn not in _um_profiles.setdefault(_un, []):
                        _um_profiles[_un].append(_pn)
            except Exception as e:  # noqa: BLE001
                errors.append(f"User Profile: {e}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"User Manager: {e}")
    for _u in users:
        if _u.get("source") == "user-manager":
            _u["um_states"] = _um_states.get(_u["username"], [])
            _u["um_profiles"] = _um_profiles.get(_u["username"], [])
    # سکرت‌های PPP محلی (اگر RADIUS غیرفعال باشد)
    try:
        with get_api(server_id) as api:
            for s in api("/ppp/secret/print"):
                if str(s.get("service", "any")).strip().lower() in ("ovpn", "any", "ppp"):
                    users.append({
                        "source": "ppp-secret",
                        "username": _as_name(s.get("name")),
                        "disabled": _is_yes(s.get("disabled", "no")),
                        "comment": str(s.get("comment") or ""),
                    })
    except Exception as e:  # noqa: BLE001
        errors.append(f"PPP Secret: {e}")
    users = [u for u in users if u.get("username")]
    return users, errors


def import_existing_users(server_id: int) -> list[dict]:
    """Read existing MikroTik users for bootstrap/import."""



    users, errors = fetch_existing_users(server_id)
    if not users and errors:
        raise MikroTikClientError("خطا در خواندن کاربران: " + " | ".join(errors))
    return users
