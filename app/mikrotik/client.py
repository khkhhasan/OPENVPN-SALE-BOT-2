"""کلاینت ارتباط با MikroTik RouterOS از طریق API معمولی (8728) یا API-SSL (8729) بر اساس تنظیمات هر سرور.

با librouteros 3.4.x: رمزنگاری (API-SSL) با ساختن یک ssl.SSLContext و پاس‌دادن
آن به‌عنوان ssl_wrapper به connect() فعال می‌شود (پارامتر ssl/ssl_verify وجود ندارد).
گواهی‌های میکروتیک معمولاً Self-Signed هستند؛ بنابراین verify به‌صورت پیش‌فرض
خاموش است — در تولید CA واقعی سرور را با ctx.load_verify_locations فعال کنید.
"""
from __future__ import annotations
import ssl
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


@contextmanager
def get_api(server_id: int):
    """یک کانکشن به میکروتیک باز می‌کند (API یا API-SSL بر اساس use_ssl سرور)."""
    srv = _server_row(server_id)
    api = None
    try:
        api = connect(
            host=srv.host,
            port=srv.effective_port,  # API-SSL یا API بر اساس تنظیمات سرور
            username=srv.username,
            password=decrypt(srv.password_encrypted),
            login_method=plain,  # روی کانال SSL امن است؛ بدون SSL فقط در شبکه خصوصی
            ssl_wrapper=_ssl_context(srv.use_ssl),
        )
        yield api
    except (LibRouterosError, OSError) as e:
        raise MikroTikClientError(f"خطا در اتصال به {srv.name}: {e}") from e
    finally:
        if api is not None:
            try:
                api.close()
            except Exception:  # noqa: BLE001
                pass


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
