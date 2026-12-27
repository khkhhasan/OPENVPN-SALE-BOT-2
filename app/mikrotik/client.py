"""کلاینت ارتباط با MikroTik RouterOS از طریق API معمولی (8728) یا API-SSL (8729) بر اساس تنظیمات هر سرور.
اگر حالت انتخاب‌شده در دسترس نباشد، حالت دیگر هم خودکار امتحان می‌شود.

با librouteros 3.4.x: رمزنگاری (API-SSL) با ساختن یک ssl.SSLContext و پاس‌دادن
آن به‌عنوان ssl_wrapper به connect() فعال می‌شود (پارامتر ssl/ssl_verify وجود ندارد).
گواهی‌های میکروتیک معمولاً Self-Signed هستند؛ بنابراین verify به‌صورت پیش‌فرض
خاموش است — در تولید CA واقعی سرور را با ctx.load_verify_locations فعال کنید.
"""
from __future__ import annotations
import ssl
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


def _server_row(server_id: int) -> MikroTikServer:
    with SessionLocal() as db:
        srv = db.get(MikroTikServer, server_id)
        if not srv:
            raise MikroTikClientError(f"سرور {server_id} یافت نشد")
        db.expunge(srv)
        return srv


def _ssl_context(use_ssl: bool):
    if not use_ssl:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # گواهی Self-Signed میکروتیک؛ در تولید CA بارگذاری شود
    return ctx


def _open_connection(srv: MikroTikServer, use_ssl: bool):
    """یک کانکشن با حالت مشخص (API-SSL یا API معمولی) باز می‌کند؛ خطا را بالا می‌دهد."""
    return connect(
        host=srv.host,
        port=srv.api_ssl_port if use_ssl else srv.api_port,
        username=srv.username,
        password=decrypt(srv.password_encrypted),
        login_method=plain,  # روی کانال SSL امن است؛ بدون SSL فقط در شبکه خصوصی
        ssl_wrapper=_ssl_context(use_ssl),
    )


@contextmanager
def get_api(server_id: int):
    """کانکشن به MikroTik؛ اول حالت انتخاب‌شده سرور (use_ssl) و اگر در دسترس نبود حالت دیگر.

    یعنی با هر کدام از api/api-ssl که روی MikroTik روشن باشد کار می‌کند (با آی‌پی یا
    دامنه) و use_ssl فقط ترتیب تلاش است، نه الزام.
    """
    srv = _server_row(server_id)
    modes = (True, False) if srv.use_ssl else (False, True)
    api = None
    last_err = None
    for mode in modes:
        try:
            api = _open_connection(srv, mode)
            break
        except (LibRouterosError, OSError) as e:
            last_err = e
            api = None
    if api is None:
        raise MikroTikClientError(f"خطا در اتصال به {srv.name}: {last_err}")
    try:
        yield api
    except (LibRouterosError, OSError) as e:
        raise MikroTikClientError(f"خطا در اتصال به {srv.name}: {e}") from e
    finally:
        try:
            api.close()
        except Exception:  # noqa: BLE001
            pass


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
        except (LibRouterosError, OSError) as e:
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
    """
    srv = _server_row(server_id)
    cert_name = "vpn-bot-ssl"

    def _cert_row(api):
        for r in list(api("/certificate/print")):
            if str(r.get("name")) == cert_name:
                return r
        return {}

    def _wait_issued(api):
        for _ in range(20):
            row = _cert_row(api)
            if row and str(row.get("status") or "") == "issued":
                return True
            time.sleep(1)
        return False

    def _try_sign(api, row):
        # در RouterOS 7 امضای گواهی پارامتر CA جداگانه نمی‌گیرد؛ امضا بدون آن یعنی self-signed.
        # شناسه گواهی در بعضی نسخه‌ها با .id و در بعضی با name پذیرفته می‌شود؛ هر دو امتحان می‌شوند.
        _cid = row.get(".id", cert_name) if row else cert_name
        _errors = []
        for _att in ({".id": _cid}, {"name": cert_name}):
            try:
                list(api("/certificate/sign", **_att))
                return
            except Exception as e:  # noqa: BLE001 — تلاش با شکل دیگر شناسه
                _errors.append(str(e))
        raise MikroTikClientError("امضای گواهی روی MikroTik ناموفق بود: " + " | ".join(_errors))

    with get_api(server_id) as api:
        services = [r for r in list(api("/ip/service/print"))
                    if str(r.get("name")) == "api-ssl"]
        if not services:
            raise MikroTikClientError("سرویس api-ssl روی MikroTik یافت نشد.")
        svc = services[0]
        current = str(svc.get("certificate") or "").strip()
        certs = {str(r.get("name")): r for r in list(api("/certificate/print"))}
        created = False
        if current and current != "none" and current in certs:
            cert_name = current
        else:
            existing = certs.get(cert_name)
            if existing is None:
                list(api("/certificate/add", name=cert_name,
                         **{"common-name": str(srv.host), "trusted": "no"}))
                created = True
                existing = _cert_row(api)
            if str(existing.get("status") or "") == "signing":
                _wait_issued(api)
            if str(_cert_row(api).get("status") or "") != "issued":
                _try_sign(api, _cert_row(api))
                if not _wait_issued(api):
                    raise MikroTikClientError(
                        "ساخت گواهی روی MikroTik طول کشید/ناموفق بود؛ دوباره دکمه را بزنید.")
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


def enable_api_services(server_id: int) -> dict:
    """هر دو سرویس api و api-ssl را روی MikroTik فعال می‌کند و پورت‌ها را از ربات می‌خواند.

    برای api-ssl اول گواهی ساخته/اختصاص داده می‌شود (ensure_api_ssl_certificate) تا
    سرویس بدون خطا بالا بیاید. خروجی: {"api_port", "api_ssl_port", "cert_name", "cert_created"}
    """
    srv = _server_row(server_id)
    cert_res = ensure_api_ssl_certificate(server_id)
    with get_api(server_id) as api:
        rows = [r for r in list(api("/ip/service/print"))
                if str(r.get("name")) == "api"]
        if not rows:
            raise MikroTikClientError("سرویس api روی MikroTik یافت نشد.")
        svc = rows[0]
        list(api("/ip/service/set",
                 **{".id": svc.get(".id"), "disabled": "no",
                    "port": str(srv.api_port)}))
    return {"api_port": srv.api_port, "api_ssl_port": srv.api_ssl_port,
            "cert_name": cert_res.get("cert_name"),
            "cert_created": bool(cert_res.get("created"))}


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
