"""کلاینت ارتباط با MikroTik RouterOS از طریق API معمولی (8728) یا API-SSL (8729) بر اساس تنظیمات هر سرور.
اگر حالت انتخاب‌شده در دسترس نباشد، حالت دیگر هم خودکار امتحان می‌شود.

با librouteros 3.4.x: رمزنگاری (API-SSL) با ساختن یک ssl.SSLContext و پاس‌دادن
ctx.wrap_socket به‌عنوان ssl_wrapper به connect() فعال می‌شود (در نسخه sync خودِ
SSLContext callable نیست و TypeError می‌دهد؛ پارامتر ssl/ssl_verify وجود ندارد).
گواهی‌های میکروتیک معمولاً Self-Signed هستند؛ بنابراین verify به‌صورت پیش‌فرض
خاموش است — در تولید CA واقعی سرور را با ctx.load_verify_locations فعال کنید.
"""
from __future__ import annotations
import ipaddress
import ssl
import threading
import time
from contextlib import contextmanager

from librouteros import connect
from librouteros.login import plain
from librouteros.exceptions import LibRouterosError

from app.database import SessionLocal
from app.models import MikroTikServer
from app.security.crypto import decrypt


class MikroTikClientError(Exception):
    pass


class _ServerGate:
    """دروازهٔ هم‌زمانی ارتباط API هر سرور با صف اولویت (نسخه 1.3.178).

    ارتباطات پروویژنینگ (مثل تأیید رسید) با اولویت وارد می‌شوند: خواندن‌های
    عادی و کارهای پس‌زمینهٔ همان سرور تا پایان آن‌ها پشت دروازه می‌مانند تا
    MikroTik زیر فشار هم‌زمانی تایم‌اوت ندهد و تأیید رسید معطل نشود.
    """

    def __init__(self):
        self.cond = threading.Condition()
        self.owner = None
        self.depth = 0
        self.owner_priority = False
        self.prio_waiting = 0
        self.prio_active = 0


_SERVER_GATES: dict[int, _ServerGate] = {}
_SERVER_GATES_LOCK = threading.Lock()
_priority_local = threading.local()


def _server_gate(server_id: int) -> _ServerGate:
    _sid178 = int(server_id)
    with _SERVER_GATES_LOCK:
        _g178 = _SERVER_GATES.get(_sid178)
        if _g178 is None:
            _g178 = _ServerGate()
            _SERVER_GATES[_sid178] = _g178
        return _g178


def _gate_acquire(server_id: int, priority: bool = False,
                  timeout: float | None = None) -> None:
    _g178 = _server_gate(server_id)
    _me178 = threading.get_ident()
    with _g178.cond:
        if _g178.owner == _me178:
            _g178.depth += 1
            return
        # سقف انتظار (نسخه 1.3.179): هیچ ارتباطی پشت یک خواندن طولانی بی‌نهایت
        # نمی‌ماند؛ تمام‌شدن مهلت با خطای مشخص برمی‌گردد تا فراخواننده (مثل
        # تأیید رسید) بتواند آن را گزارش یا یک بار دیگر تلاش کند.
        _deadline178 = None if timeout is None else time.monotonic() + float(timeout)
        if priority:
            _g178.prio_waiting += 1
        try:
            while _g178.owner is not None or (
                    not priority and (_g178.prio_waiting > 0 or _g178.prio_active > 0)):
                if _deadline178 is None:
                    _g178.cond.wait()
                else:
                    _remain178 = _deadline178 - time.monotonic()
                    if _remain178 <= 0:
                        raise MikroTikClientError(
                            f"timeout: gate API server #{int(server_id)} busy; "
                            "previous MikroTik connection still running.")
                    _g178.cond.wait(timeout=_remain178)
        finally:
            if priority:
                _g178.prio_waiting -= 1
        _g178.owner = _me178
        _g178.depth = 1
        _g178.owner_priority = bool(priority)
        if priority:
            _g178.prio_active += 1


def _gate_release(server_id: int) -> None:
    _g178 = _server_gate(server_id)
    _me178 = threading.get_ident()
    with _g178.cond:
        if _g178.owner != _me178:
            return
        _g178.depth -= 1
        if _g178.depth <= 0:
            _g178.depth = 0
            _g178.owner = None
            if _g178.owner_priority:
                _g178.prio_active -= 1
                _g178.owner_priority = False
            _g178.cond.notify_all()


@contextmanager
def priority_api_mode():
    """همهٔ ارتباطات API در این نخ را «اولویت‌دار» می‌کند (پروویژنینگ؛ نسخه 1.3.178)."""
    _prev178 = bool(getattr(_priority_local, "active", False))
    _priority_local.active = True
    try:
        yield
    finally:
        _priority_local.active = _prev178


def _api_priority_active() -> bool:
    return bool(getattr(_priority_local, "active", False))


def _server_row(server_id: int) -> MikroTikServer:
    with SessionLocal() as db:
        srv = db.get(MikroTikServer, server_id)
        if not srv:
            raise MikroTikClientError(f"سرور {server_id} یافت نشد")
        db.expunge(srv)
        return srv


def _ssl_wrapper(use_ssl: bool):
    # در نسخه sync از librouteros مقدار ssl_wrapper باید callable باشد (ctx.wrap_socket)؛
    # خود SSLContext callable نیست و موقع wrap کردن سوکت TypeError می‌دهد.
    if not use_ssl:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # گواهی Self-Signed میکروتیک؛ در تولید CA بارگذاری شود
    return ctx.wrap_socket


_WORKING_API_MODE: dict[tuple, bool] = {}


def _open_connection(srv: MikroTikServer, use_ssl: bool):
    """یک کانکشن با حالت مشخص (API-SSL یا API معمولی) باز می‌کند؛ خطا را بالا می‌دهد."""
    api = connect(
        host=srv.host,
        port=srv.api_ssl_port if use_ssl else srv.api_port,
        username=srv.username,
        password=decrypt(srv.password_encrypted),
        login_method=plain,  # روی کانال SSL امن است؛ بدون SSL فقط در شبکه خصوصی
        ssl_wrapper=_ssl_wrapper(use_ssl),
        timeout=15,  # مهلت اتصال/لاگین؛ مهلت خواندن عملیات بعد از اتصال جدا ست می‌شود (نسخه 1.3.177)
    )
    # بعد از اتصال و لاگین، مهلت بیکاری خواندن سوکت را بیشتر کن تا چاپ‌های سنگین
    # UM روی سرور شلوغ (مثل ایران) وسط کار تایم‌اوت نگیرند (نسخه 1.3.177)
    try:
        api.protocol.transport.sock.settimeout(120)
    except Exception:  # noqa: BLE001 — نبود مسیر سوکت (Mockها) نباید اتصال را خراب کند
        pass
    return api


@contextmanager
def get_api(server_id: int, priority: bool = False):
    """کانکشن به MikroTik؛ اول حالت انتخاب‌شده سرور (use_ssl) و اگر در دسترس نبود حالت دیگر.

    یعنی با هر کدام از api/api-ssl که روی MikroTik روشن باشد کار می‌کند (با آی‌پی یا
    دامنه) و use_ssl فقط ترتیب تلاش است، نه الزام.
    """
    srv = _server_row(server_id)
    # دروازهٔ اولویت‌دار همین سرور: پروویژنینگ (تأیید رسید/خرید) جلو می‌افتد و
    # بقیهٔ ارتباطات خواندنی تا پایان آن پشت دروازه می‌مانند (نسخه 1.3.178)
    _gate_acquire(int(srv.id), priority=bool(priority) or _api_priority_active(),
                  timeout=180)
    # پروتکل موفق قبلی هر سرور اول امتحان می‌شود تا روی لینک‌های کند، وقت روی حالت ناموفق تلف نشود (نسخه 1.3.175)
    _cache_key175 = (int(srv.id), str(srv.host or ""), int(srv.api_port or 0),
                     int(srv.api_ssl_port or 0))
    _pref175 = _WORKING_API_MODE.get(_cache_key175)
    if _pref175 is None:
        _pref175 = bool(srv.use_ssl)
    modes = (_pref175, not _pref175)
    api = None
    last_err = None
    _mode_errs176: dict[bool, str] = {}
    for mode in modes:
        for _attempt175 in range(3):
            try:
                api = _open_connection(srv, mode)
                _WORKING_API_MODE[_cache_key175] = bool(mode)
                break
            except Exception as e:  # noqa: BLE001 — هر خطای اتصال یعنی تلاش با پروتکل دیگر
                last_err = e
                api = None
                _mode_errs176[bool(mode)] = str(e)
                # تایم‌اوت اتصال/خواندن روی لینک پرتردد گذرا است؛ روی پروتکل اصلی تا دو بار دیگر تلاش شود (نسخه 1.3.176)
                _is_timeout175 = (isinstance(e, TimeoutError)
                                  or "timed out" in str(e).lower()
                                  or "timeout" in str(e).lower())
                if _is_timeout175 and _attempt175 < 2 and bool(mode) == bool(_pref175):
                    continue
                break
        if api is not None:
            break
    if api is None:
        _gate_release(int(srv.id))
        _ssl_err176 = _mode_errs176.get(True, str(last_err))
        _plain_err176 = _mode_errs176.get(False, str(last_err))
        raise MikroTikClientError(
            f"خطا در اتصال به {srv.name} ({srv.host}): "
            f"API-SSL پورت {srv.api_ssl_port}: {_ssl_err176} | "
            f"API پورت {srv.api_port}: {_plain_err176}")
    try:
        yield api
    except (LibRouterosError, OSError) as e:
        raise MikroTikClientError(f"خطا در اتصال به {srv.name}: {e}") from e
    finally:
        try:
            api.close()
        except Exception:  # noqa: BLE001
            pass
        _gate_release(int(srv.id))


def test_protocols(server_id: int) -> dict:
    """هر دو پروتکل (API معمولی و API-SSL) را جدا تست می‌کند و نتیجه هرکدام را می‌دهد."""
    srv = _server_row(server_id)
    result = {"host": srv.host, "name": srv.name, "plain": None, "ssl": None}
    any_ok = False
    for key, use_ssl, port in (("plain", False, srv.api_port),
                               ("ssl", True, srv.api_ssl_port)):
        try:
            api = _open_connection(srv, use_ssl)
            try:
                list(api("/system/identity/print"))
            finally:
                try:
                    api.close()
                except Exception:  # noqa: BLE001
                    pass
            result[key] = {"ok": True, "port": port, "error": None}
            any_ok = True
        except Exception as e:  # noqa: BLE001 — تست یک پروتکل نباید کل تست را خراب کند
            result[key] = {"ok": False, "port": port, "error": str(e)[:200]}
    if any_ok:
        with SessionLocal() as db:
            row = db.get(MikroTikServer, server_id)
            if row:
                from datetime import datetime, timezone
                row.last_seen = datetime.now(timezone.utc)
                db.commit()
    return result


def ensure_api_ssl_certificate(server_id: int) -> dict:
    """گواهی SSL برای api-ssl را (اگر نیست) خودکار می‌سازد و به سرویس اختصاص می‌دهد.

    اگر api-ssl از قبل گواهی داشته باشد همان حفظ می‌شود. در پایان سرویس api-ssl
    فعال می‌شود و پورتش از تنظیمات سرور در ربات خوانده و ست می‌شود.
    خروجی: {"created", "cert_name", "assigned", "enabled", "api_ssl_port"}

    نکته RouterOS 7: برای اینکه یک قالب گواهی بدون CA جداگانه (self-signed)
    امضا شود باید key-usage آن شامل key-cert-sign باشد؛ در غیر این صورت روتر
    با خطای «failure: CA not found» امضا را رد می‌کند. قالب‌های نیم‌ساخته‌ای که
    نسخه‌های قبلی ربات بدون این مقدار ساخته‌اند هم همین‌جا خودکار تعمیر
    می‌شوند (set کردن key-usage و trusted) و اگر تعمیر جواب نداد حذف و از نو
    با مقدار درست ساخته می‌شوند تا مدیر مجبور به پاک‌سازی دستی نباشد.
    امضاشدن گواهی با وجود fingerprint (و نه فقط status=issued) تشخیص داده
    می‌شود و برای کلیدهای کندِ بعضی روترها تا ۱۸۰ ثانیه با فاصله فزاینده
    منتظر می‌مانیم؛ گواهی در حال امضا هم دوباره امضا نمی‌شود.
    """
    srv = _server_row(server_id)
    cert_name = "vpn-bot-ssl"
    key_usage = "tls-server,key-cert-sign"
    created = False

    def _san_value():
        host = str(srv.host or "").strip()
        if not host:
            return ""
        try:
            ipaddress.ip_address(host)
            return f"IP:{host}"
        except ValueError:
            return f"DNS:{host}"

    def _cert_row(api):
        for r in list(api("/certificate/print")):
            if str(r.get("name")) == cert_name:
                return r
        return {}

    def _is_issued(row):
        # گواهی امضاشده در RouterOS fingerprint دارد؛ قالب امضانشده ندارد.
        # گواهی self-signed چون key-cert-sign دارد Authority می‌شود و ممکن است
        # status آن هیچ‌وقت «issued» نشود، پس status به‌تنهایی معیار نیست.
        if not row:
            return False
        status = str(row.get("status") or "").strip().lower()
        if status == "signing":
            return False
        if status == "issued":
            return True
        fp = str(row.get("fingerprint") or "").strip()
        return bool(fp and fp.lower() != "false")

    def _wait_issued(api, timeout=180):
        # ساخت کلید RSA روی بعضی روترها کند است و روتر هنگام امضا ممکن است
        # مدتی جواب ندهد؛ با فاصله فزاینده (حداکثر ۱۰ ثانیه) باز هم چک می‌کنیم.
        waited = 0
        delay = 1
        while True:
            try:
                if _is_issued(_cert_row(api)):
                    return True
            except Exception:  # noqa: BLE001 — روتر هنگام امضا مشغول است؛ ادامه می‌دهیم
                pass
            if waited >= timeout:
                return False
            time.sleep(delay)
            waited += delay
            delay = min(delay * 2, 10)

    def _timeout_error(api):
        try:
            row = _cert_row(api)
        except Exception:  # noqa: BLE001
            row = {}
        fp = "دارد" if str(row.get("fingerprint") or "").strip() else "ندارد"
        return MikroTikClientError(
            "ساخت گواهی روی MikroTik طول کشید/ناموفق بود "
            f"(status={row.get('status') or '-'}, fingerprint={fp})؛ دوباره دکمه را بزنید.")

    def _add_cert(api):
        args = {"name": cert_name,
                "common-name": str(srv.host),
                "key-usage": key_usage,
                "days-valid": "3650", "key-size": "2048"}
        san = _san_value()
        if san:
            args["subject-alt-name"] = san
        list(api("/certificate/add", **args))

    def _sign_once(api, row):
        # در RouterOS 7 دستور sign از طریق API شناسه گواهی (template) را با .id می‌گیرد؛
        # بدون پارامتر CA یعنی self-signed (به شرط key-cert-sign در key-usage قالب).
        cid = (row or {}).get(".id")
        attempts = []
        if cid:
            attempts.append({".id": cid})
            attempts.append({".id": cid, "name": cert_name})
        else:
            attempts.append({"name": cert_name})
        errors = []
        for att in attempts:
            try:
                list(api("/certificate/sign", **att))
                return
            except Exception as e:  # noqa: BLE001 — تلاش با شکل دیگر شناسه
                msg = str(e).lower()
                if "in progress" in msg or "already signing" in msg:
                    return  # امضا از قبل در جریان است؛ صبر می‌کنیم issued شود
                errors.append(str(e))
        raise Exception(" | ".join(errors))

    def _try_sign(api, row):
        nonlocal created
        if _is_issued(row):
            return
        errors = []
        try:
            _sign_once(api, row)
            return
        except Exception as e:  # noqa: BLE001 — قالب قبلی احتمالاً key-cert-sign ندارد
            errors.append(str(e))
        # تعمیر ۱: روی قالب نیم‌ساخته، key-usage/trusted را درست کن و دوباره امضا کن
        fresh = _cert_row(api)
        if _is_issued(fresh):
            return
        cid = (fresh or row or {}).get(".id")
        if cid:
            try:
                list(api("/certificate/set",
                         **{".id": cid, "key-usage": key_usage, "trusted": "yes"}))
                _sign_once(api, _cert_row(api) or fresh)
                return
            except Exception as e:  # noqa: BLE001 — تعمیر نشد؛ می‌رویم سراغ بازسازی
                errors.append(str(e))
        # تعمیر ۲: قالب خراب را حذف و با پارامترهای درست از نو بساز و امضا کن
        try:
            cur = _cert_row(api)
            if _is_issued(cur):
                return
            if cur and cur.get(".id"):
                list(api("/certificate/remove", **{".id": cur.get(".id")}))
            _add_cert(api)
            created = True
            _sign_once(api, _cert_row(api))
            return
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
        raise MikroTikClientError(
            "امضای گواهی روی MikroTik ناموفق بود: " + " | ".join(errors))

    with get_api(server_id) as api:
        services = [r for r in list(api("/ip/service/print"))
                    if str(r.get("name")) == "api-ssl"]
        if not services:
            raise MikroTikClientError("سرویس api-ssl روی MikroTik یافت نشد.")
        svc = services[0]
        current = str(svc.get("certificate") or "").strip()
        certs = {str(r.get("name")): r for r in list(api("/certificate/print"))}
        if current and current != "none" and current in certs:
            cert_name = current
        else:
            existing = certs.get(cert_name)
            if existing is None:
                _add_cert(api)
                created = True
                existing = _cert_row(api)
            was_signing = str(existing.get("status") or "").lower() == "signing"
            if was_signing:
                # امضا از قبل در جریان است؛ دوباره امضا نمی‌کنیم، فقط صبر می‌کنیم
                _wait_issued(api)
            if not _is_issued(_cert_row(api)):
                if was_signing:
                    raise _timeout_error(api)
                _try_sign(api, _cert_row(api))
                if not _wait_issued(api):
                    raise _timeout_error(api)
        was_disabled = str(svc.get("disabled") or "").lower() in ("true", "yes", "1")
        # پورت هم از تنظیمات سرور در ربات خوانده می‌شود تا روی MikroTik دقیقاً با پنل یکی باشد
        set_args = {"port": str(srv.api_ssl_port)}
        if current != cert_name:
            set_args["certificate"] = cert_name
        if was_disabled:
            set_args["disabled"] = "no"
        if set_args:
            list(api("/ip/service/set", **{".id": svc.get(".id"), **set_args}))
        enabled = (not was_disabled) or ("disabled" in set_args)
    return {"created": created, "cert_name": cert_name,
            "assigned": current != cert_name, "enabled": enabled,
            "api_ssl_port": srv.api_ssl_port}


def enable_api_service(server_id: int, use_ssl: bool) -> dict:
    """فقط یکی از سرویس‌های api/api-ssl را روی MikroTik باز می‌کند و به سرویس دیگر دست نمی‌زند.

    پورت از تنظیمات سرور در ربات خوانده می‌شود. برای api-ssl اول گواهی
    ساخته/اختصاص داده می‌شود (ensure_api_ssl_certificate) تا سرویس بدون خطا بالا بیاید.
    خروجی: {"service", "port", "api_port", "api_ssl_port", "cert_name", "cert_created"}
    """
    srv = _server_row(server_id)
    if use_ssl:
        cert_res = ensure_api_ssl_certificate(server_id)
        return {"service": "api-ssl", "port": srv.api_ssl_port,
                "api_port": srv.api_port, "api_ssl_port": srv.api_ssl_port,
                "cert_name": cert_res.get("cert_name"),
                "cert_created": bool(cert_res.get("created"))}
    with get_api(server_id) as api:
        rows = [r for r in list(api("/ip/service/print"))
                if str(r.get("name")) == "api"]
        if not rows:
            raise MikroTikClientError("سرویس api روی MikroTik یافت نشد.")
        svc = rows[0]
        list(api("/ip/service/set",
                 **{".id": svc.get(".id"), "disabled": "no",
                    "port": str(srv.api_port)}))
    return {"service": "api", "port": srv.api_port,
            "api_port": srv.api_port, "api_ssl_port": srv.api_ssl_port,
            "cert_name": None, "cert_created": False}


def enable_api_services(server_id: int) -> dict:
    """هر دو سرویس api و api-ssl را با enable_api_service جدا جدا باز می‌کند (سازگاری قبلی).

    خروجی: {"api_port", "api_ssl_port", "cert_name", "cert_created"}
    """
    ssl_res = enable_api_service(server_id, True)
    plain_res = enable_api_service(server_id, False)
    return {"api_port": plain_res["api_port"],
            "api_ssl_port": ssl_res["api_ssl_port"],
            "cert_name": ssl_res.get("cert_name"),
            "cert_created": bool(ssl_res.get("cert_created"))}


def _service_disabled(row) -> bool:
    return str((row or {}).get("disabled") or "").lower() in ("true", "yes", "1")


def _services_by_name(api) -> dict:
    return {str(r.get("name")): r for r in list(api("/ip/service/print"))}


def disable_api_service(server_id: int, use_ssl: bool) -> dict:
    """یکی از سرویس‌های api/api-ssl را روی MikroTik می‌بندد؛ هر دو را هرگز با هم نمی‌بندد.

    اگر پروتکل دیگر خاموش باشد یا اتصال از طریق آن تست نشود، بستن انجام نمی‌شود
    تا ارتباط ربات با MikroTik کامل از دست نرود. بعد از بستن هم با اتصال‌های
    تازه تأیید می‌شود که سرویس بسته شده و پروتکل دیگر هنوز کار می‌کند.
    خروجی: {"service", "port", "other_service", "other_port", "already_disabled"}
    """
    srv = _server_row(server_id)
    target = "api-ssl" if use_ssl else "api"
    other = "api" if use_ssl else "api-ssl"
    target_port = srv.api_ssl_port if use_ssl else srv.api_port
    other_port = srv.api_port if use_ssl else srv.api_ssl_port
    target_fa = "API-SSL" if use_ssl else "API معمولی"
    other_fa = "API معمولی" if use_ssl else "API-SSL"
    target_key = "ssl" if target == "api-ssl" else "plain"
    other_key = "plain" if other == "api" else "ssl"

    def _refuse_other_off():
        return MikroTikClientError(
            f"بستن {target_fa} ممکن نیست چون {other_fa} روی MikroTik خاموش است و با بستن "
            "این پورت ارتباط ربات با MikroTik کامل قطع می‌شود؛ ابتدا پروتکل دیگر را باز کنید.")

    with get_api(server_id) as api:
        services = _services_by_name(api)
    if target not in services:
        raise MikroTikClientError(f"سرویس {target} روی MikroTik یافت نشد.")
    if _service_disabled(services[target]):
        return {"service": target, "port": target_port,
                "other_service": other, "other_port": other_port,
                "already_disabled": True}
    if other not in services or _service_disabled(services[other]):
        raise _refuse_other_off()
    # مطمئن شو از طریق پروتکل دیگر واقعاً وصل می‌شود، نه فقط اینکه سرویسش enabled است
    res = test_protocols(server_id)
    other_res = res.get(other_key) or {}
    if not other_res.get("ok"):
        raise MikroTikClientError(
            f"بستن {target_fa} ممکن نیست چون اتصال از طریق {other_fa} هم تست نشد "
            f"({other_res.get('error') or 'ناموفق'})؛ اول مشکل پروتکل دیگر را رفع کنید "
            "تا ارتباط از دست نرود.")
    with get_api(server_id) as api:
        services = _services_by_name(api)
        if other not in services or _service_disabled(services[other]):
            raise _refuse_other_off()
        svc = services[target]
        if _service_disabled(svc):
            return {"service": target, "port": target_port,
                    "other_service": other, "other_port": other_port,
                    "already_disabled": True}
        list(api("/ip/service/set", **{".id": svc.get(".id"), "disabled": "yes"}))
    # تأیید با اتصال تازه: سرویس هدف بسته و پروتکل دیگر برقرار است
    after = test_protocols(server_id)
    if not (after.get(other_key) or {}).get("ok"):
        raise MikroTikClientError(
            f"{target_fa} بسته شد ولی اتصال از طریق {other_fa} بعد از آن تست نشد؛ "
            "از WinBox/ترمینال MikroTik پروتکل دیگر را بررسی کنید.")
    if (after.get(target_key) or {}).get("ok"):
        raise MikroTikClientError(f"بستن {target_fa} روی MikroTik تأیید نشد.")
    return {"service": target, "port": target_port,
            "other_service": other, "other_port": other_port,
            "already_disabled": False}


def test_connection(server_id: int) -> bool:
    try:
        with get_api(server_id) as api:
            list(api("/system/identity/print"))
        with SessionLocal() as db:
            srv = db.get(MikroTikServer, server_id)
            if srv:
                from datetime import datetime, timezone
                srv.last_seen = datetime.now(timezone.utc)
                db.commit()
        return True
    except MikroTikClientError:
        return False


def list_ppp_secrets(server_id: int) -> list[dict]:
    with get_api(server_id) as api:
        return list(api("/ppp/secret/print"))


def list_active_ppp(server_id: int) -> list[dict]:
    with get_api(server_id) as api:
        return list(api("/ppp/active/print"))


def count_online(server_id: int) -> int:
    return len(list_active_ppp(server_id))
