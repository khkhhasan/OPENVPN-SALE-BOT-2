"""تست هسته سیستم: init_db، کیف پول (Ledger)، سفارش+پورسانت، پروویژنینگ Mock، ربات.

اجرا:  python tests/test_core.py
میکروتیک با Mock جایگزین شده؛ منطق DB/حسابداری/Idempotency واقعاً تست می‌شود.
"""
import os
import sys
import tempfile
import threading
import time

# --- تنظیم محیط قبل از import هر ماژول اپ ---
_tmp = tempfile.mkdtemp(prefix="vpnbot_test_")
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/app.db"
os.environ["SUPER_ADMIN_IDS"] = "111"
os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["CARD_NUMBER"] = "6037-XXXX"
os.environ["CARD_HOLDER"] = "Test"
from cryptography.fernet import Fernet  # noqa: E402
os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import settings  # noqa: E402
from app.init_db import init  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import (  # noqa: E402
    User, Admin, Product, MikroTikServer, BotButton, Commission, Order,
    UserAccount, AuditLog,
)
from app.security.crypto import encrypt, decrypt  # noqa: E402
from app.services import wallet, orders, provisioning  # noqa: E402
from app.mikrotik import user_manager as um  # noqa: E402

passed = []


def check(name, cond):
    assert cond, f"FAIL: {name}"
    passed.append(name)
    print(f"  ✅ {name}")


print("== init_db ==")
init()
check("SUPER_ADMIN_IDS از .env خوانده شد", settings.super_admin_ids == [111])
with SessionLocal() as db:
    check("ادمین اصلی ثبت شد", db.query(Admin).filter_by(telegram_id=111).first() is not None)
    product = db.query(Product).first()
    check("محصول نمونه وجود دارد", product is not None and product.price == 300000)
    check("۱۲ دکمه منوی پویا ساخته شد", db.query(BotButton).count() == 12)

print("== crypto ==")
check("رمزنگاری/رمزگشایی", decrypt(encrypt("s3cret")) == "s3cret")

print("== ساخت کاربر و کیف پول (Ledger) ==")
with SessionLocal() as db:
    u1 = User(telegram_id=1001, first_name="Ali")
    db.add(u1); db.flush()
    u2 = User(telegram_id=1002, first_name="Reza", referrer_id=u1.id)
    db.add(u2); db.commit()
    u1_id, u2_id = u1.id, u2.id

wallet.credit(u1_id, 1_000_000, "gift", note="هدیه تست")
check("موجودی پس از واریز", wallet.get_balance(u1_id) == 1_000_000)
wallet.debit(u1_id, 300_000, "order", note="خرید تست")
check("موجودی پس از برداشت", wallet.get_balance(u1_id) == 700_000)
wallet.adjust(u1_id, 500_000, "اصلاح تست", created_by=111)
check("موجودی پس از اصلاح ادمین (با سند)", wallet.get_balance(u1_id) == 500_000)
try:
    wallet.debit(u1_id, 999_999_999, "order")
    check("برداشت بیش از موجودی رد می‌شود", False)
except ValueError:
    check("برداشت بیش از موجودی رد می‌شود", True)

print("== سرور و فروشنده ==")
with SessionLocal() as db:
    srv = MikroTikServer(name="DE-1", host="127.0.0.1", api_port=8729, use_ssl=False,
                         username="admin", password_encrypted=encrypt("mkpass"),
                         location_id=1)
    db.add(srv)
    from app.models import Seller
    db.add(Seller(telegram_id=1001, full_name="فروشنده تست", commission_rate=10.0))
    db.commit()
    server_id, product_id = srv.id, db.query(Product).first().id

print("== سفارش + Idempotency + پورسانت Snapshot ==")
o1 = orders.create_order(u2_id, product_id, "wallet", server_id=server_id,
                         idempotency_key="test-key-1")
o2 = orders.create_order(u2_id, product_id, "wallet", server_id=server_id,
                         idempotency_key="test-key-1")
check("سفارش تکراری ساخته نشد (Idempotency)", o1.id == o2.id)
check("فروشنده از معرف تشخیص داده شد", o1.seller_id is not None)
orders.mark_paid(o1.id)
with SessionLocal() as db:
    comms = db.query(Commission).filter_by(order_id=o1.id).all()
    rates = {c.type: round(c.amount) for c in comms}
    check("پورسانت معرف (۵٪) ثبت شد", rates.get("referrer") == 15000)
    check("پورسانت فروشنده (۱۰٪) ثبت شد", rates.get("seller") == 30000)

print("== پروویژنینگ خرید جدید (Mock میکروتیک) ==")
calls = {"create": 0, "renew": 0}
um.ensure_profile_and_limitation = lambda *a, **k: "vpn-profile"  # type: ignore
def _fake_create(server_id, username, password, profile, concurrent=3, customer="admin", **_kw):
    calls["create"] += 1
    return username
um.create_user = _fake_create  # type: ignore

r1 = provisioning.provision_order(o1.id)
check("اکانت ساخته شد (یوزرنیم کاربر بدون یوزرنیم تلگرام: پایه شناسه + _ + عدد)",
      r1["username"].startswith("id1002_admin") and len(r1["username"].rsplit("_", 1)[-1]) == 6 and r1["username"].rsplit("_", 1)[-1].isalnum() and any(c.isalpha() for c in r1["username"].rsplit("_", 1)[-1]) and any(c.isdigit() for c in r1["username"].rsplit("_", 1)[-1])
      and len(r1["username"]) <= 27)
r2 = provisioning.provision_order(o1.id)
check("پروویژنینگ تکراری = همان اکانت (بدون فروش مضاعف)",
      r2["username"] == r1["username"] and calls["create"] == 1)
with SessionLocal() as db:
    acc = db.query(UserAccount).filter_by(order_id=o1.id).first()
    check("رکورد اکانت در DB ثبت شد", acc is not None)
    acc_id, expiry1 = acc.id, acc.expires_at

print("== تمدید (Mock) ==")
def _fake_renew(server_id, username, profile_name, concurrent=3, password=None):
    calls["renew"] += 1
um.renew_user = _fake_renew  # type: ignore
o3 = orders.create_order(u2_id, product_id, "wallet", server_id=server_id,
                         account_id=acc_id, idempotency_key="renew-key-1")
orders.mark_paid(o3.id)
r3 = provisioning.provision_order(o3.id)
check("تمدید روی همان نام کاربری", r3["username"] == r1["username"])
check("تاریخ انقضا ۳۰ روز جلو رفت", r3["expires_at"] > expiry1)
r4 = provisioning.provision_order(o3.id)
check("تمدید تکراری اعمال نشد (Idempotent)", calls["renew"] == 1 and r4["expires_at"] == r3["expires_at"])

print("== شارژ کیف پول (سفارش بدون محصول) ==")
oc = orders.create_wallet_charge_order(u1_id, 50000)
check("سفارش شارژ با کارت ساخته شد", oc.product_id is None and oc.status == "awaiting_receipt")

print("== ساخت اپلیکیشن ربات ==")
from app.bot.main import build_application, build_ovpn_config  # noqa: E402
app = build_application()
check("JobQueue فعال است (job-queue نصب شده)", app.job_queue is not None)
cfg = build_ovpn_config("1.2.3.4", 1194, "tcp", 1, "vpnuser1", "pass1234")
check("کانفیگ OVPN شامل یوزر/پسورد است", "vpnuser1" in cfg and "pass1234" in cfg and "1.2.3.4 1194" in cfg)


print("== فاز ۲: پورت‌های API/API-SSL و تسویه پورسانت ==")
with SessionLocal() as db:
    srv2 = MikroTikServer(name="NL-1", host="127.0.0.1", api_port=8728, api_ssl_port=8829,
                          use_ssl=True, username="admin",
                          password_encrypted=encrypt("x"), location_id=2)
    db.add(srv2); db.commit()
    server2_id = srv2.id
    check("پورت مؤثر با SSL روشن = API-SSL", srv2.effective_port == 8829)
    srv2.use_ssl = False; db.commit()
    check("پورت مؤثر با SSL خاموش = API معمولی", srv2.effective_port == 8728)
    srv2.use_ssl = True; db.commit()
check("تسویه پورسانت معرف به کیف پول (۲ سفارش)", wallet.get_balance(u1_id) == 530000)
with SessionLocal() as db:
    seller_row = db.query(Seller).filter_by(telegram_id=1001).first()
    check("تسویه پورسانت فروشنده به موجودی او", seller_row.wallet_balance == 60000)
    comms_paid = db.query(Commission).filter_by(order_id=o1.id).all()
    check("پورسانت‌ها پس از پرداخت paid شدند", all(c.status == "paid" for c in comms_paid))

print("== فاز ۲: کد تخفیف ==")
from app.models import Coupon
with SessionLocal() as db:
    db.add(Coupon(code="TEST20", percent=20.0, max_uses=10, used=0, active=True))
    db.commit()
ocp = orders.create_order(u2_id, product_id, "wallet", server_id=server_id,
                          idempotency_key="coupon-key-1", coupon_code="test20")
check("تخفیف ۲۰٪ روی مبلغ سفارش اعمال شد", ocp.amount == 240000 and ocp.coupon_id is not None)
orders.mark_paid(ocp.id)
with SessionLocal() as db:
    cp = db.query(Coupon).filter_by(code="TEST20").first()
    check("مصرف کوپن پس از پرداخت ثبت شد", cp.used == 1)
    seller_row = db.query(Seller).filter_by(telegram_id=1001).first()
    check("پورسانت سفارش تخفیف‌دار بر اساس مبلغ نهایی", seller_row.wallet_balance == 84000)
check("موجودی معرف پس از کوپن", wallet.get_balance(u1_id) == 542000)
txs = wallet.list_transactions(u1_id, 30)
check("تاریخچه تراکنش و سند پورسانت موجود است",
      len(txs) >= 5 and any(x["ref_type"] == "commission" for x in txs))
check("مجموع بدهی کیف پول‌ها با جمع موجودی‌ها برابر است",
      wallet.total_liability() == wallet.get_balance(u1_id) + wallet.get_balance(u2_id))

print("== فاز ۲: اتصال همزمان توسط مدیر، تعلیق، اکانت اضافی، انتقال سرور ==")
captured = {}
um.set_concurrent_limit = lambda sid, un, c: captured.update(server=sid, username=un, concurrent=c)
um.disable_user = lambda sid, un: captured.update(disabled=un)
um.enable_user = lambda sid, un: captured.update(enabled=un)
um.delete_user = lambda sid, un: captured.update(deleted=(sid, un))
with SessionLocal() as db:
    prod_row = db.get(Product, product_id)
    prod_row.allowed_accounts = 3
    db.commit()
rc = provisioning.set_account_concurrent(acc_id, 5, actor_id=111)
check("تنظیم اتصال همزمان مدیر روی MikroTik اعمال شد",
      rc["concurrent_limit"] == 5 and captured.get("concurrent") == 5)
provisioning.suspend_account(acc_id, u2_id)
with SessionLocal() as db:
    check("تعلیق موقت اکانت", db.get(UserAccount, acc_id).status == "suspended")
provisioning.resume_account(acc_id, u2_id)
with SessionLocal() as db:
    check("فعال‌سازی مجدد اکانت", db.get(UserAccount, acc_id).status == "active")
ex1 = provisioning.add_extra_account(acc_id, u2_id)
check("اکانت اضافی اول ساخته شد", ex1["username"] != r1["username"])
ex2 = provisioning.add_extra_account(acc_id, u2_id)
try:
    provisioning.add_extra_account(acc_id, u2_id)
    check("سقف اکانت اضافی رعایت می‌شود", False)
except ValueError:
    check("سقف اکانت اضافی رعایت می‌شود", True)
provisioning.delete_extra_account(ex1["account_id"], u2_id)
with SessionLocal() as db:
    check("حذف اکانت اضافی (disabled در DB)", db.get(UserAccount, ex1["account_id"]).status == "disabled")
tr = provisioning.transfer_account(ex2["account_id"], server2_id, u2_id)
with SessionLocal() as db:
    check("انتقال اکانت به سرور دیگر", db.get(UserAccount, ex2["account_id"]).server_id == server2_id)

print("== فاز ۲: Import کاربران قدیمی و Claim مالکیت ==")
_imp_list = [
    {"username": "olduser1", "disabled": False, "shared_users": "2"},
    {"username": r1["username"], "disabled": False, "shared_users": "3"},
    {"username": "olduser1", "disabled": True, "shared_users": "1"},
    {"username": 778899, "disabled": False, "shared_users": 3},  # نام عددی -> int از librouteros
]
um.import_existing_users = lambda sid: list(_imp_list)  # type: ignore
um.fetch_existing_users = lambda sid: (list(_imp_list), [])  # type: ignore
imp = provisioning.import_server_users(server_id, 111)
check("Import بدون تکرار انجام شد", imp["imported"] == 2 and imp["skipped"] == 2)
with SessionLocal() as db:
    old_acc = db.query(UserAccount).filter_by(username="olduser1").first()
    check("اکانت واردشده بدون مالک ثبت شد", old_acc.user_id is None and old_acc.concurrent_limit == 2)
    check("نام کاربری عددی (int) به رشته تبدیل و وارد شد",
          db.query(UserAccount).filter_by(username="778899").first() is not None)
    old_id = old_acc.id
claim_code = provisioning.generate_claim_code(old_id, 111)
try:
    provisioning.claim_account(u2_id, "olduser1", "WRONG123")
    check("Claim با کد اشتباه رد می‌شود", False)
except ValueError:
    check("Claim با کد اشتباه رد می‌شود", True)
provisioning.claim_account(u2_id, "olduser1", claim_code)
with SessionLocal() as db:
    claimed = db.get(UserAccount, old_id)
    check("ثبت مالکیت اکانت قدیمی با کد مدیر", claimed.user_id == u2_id and claimed.claim_code is None)

print("== فاز ۲: سرویس مدیریت، تیکت، گزارش، Excel، بکاپ رمزنگاری ==")
from app.services import admin_service, export as export_svc
admin_service.set_setting("maintenance_mode", "true")
check("تنظیم حالت تعمیرات از سرویس مدیریت", admin_service.get_setting("maintenance_mode") == "true")
admin_service.set_setting("maintenance_mode", "false")
new_prod = admin_service.create_product({
    "name": "بسته تست فاز۲", "price": 12345, "duration_days": 10,
    "volume_bytes": 0, "concurrent_connections": 2, "allowed_accounts": 2,
    "commission_rate": 7.0})
ok_edit, _msg = admin_service.update_product_field(new_prod.id, "price", "99999")
check("ویرایش محصول از سرویس مدیریت", ok_edit and admin_service.get_product(new_prod.id).price == 999990)
new_srv = admin_service.create_server({
    "name": "SVC-1", "host": "10.0.0.2", "api_port": 8728, "api_ssl_port": 8729,
    "use_ssl": True, "username": "admin", "password": "pw123456",
    "ovpn_port": 1194, "ovpn_proto": "tcp", "location_id": 1})
check("ساخت سرور با رمز رمزنگاری‌شده و پورت جدا", new_srv.effective_port == 8729 and new_srv.password_encrypted != "pw123456")
ok_srv, _msg2 = admin_service.update_server_field(new_srv.id, "api_ssl_port", "8899")
check("تغییر پورت API-SSL از سرویس مدیریت", ok_srv and admin_service.get_server(new_srv.id).effective_port == 8899)
tk = admin_service.create_ticket(u2_id, "مشکل اتصال", "متن تست تیکت")
check("تیکت با شماره پیگیری ساخته شد", tk["tracking_no"].startswith("TKT-"))
admin_service.add_ticket_message(tk["id"], "admin", "پاسخ تست")
check("گفت‌وگوی تیکت کامل است", len(admin_service.get_ticket(tk["id"])["messages"]) == 2)
rep = admin_service.reports()
check("گزارش فروش و سود کار می‌کند", rep["users_total"] >= 2 and rep["revenue_total"] > 0)
check("مخاطب پیام همگانی", 1001 in admin_service.audience_tg_ids("all"))
snap = admin_service.monitoring_snapshot()
check("اسنپ‌شات مانیتورینگ سرورها را دارد", len(snap["servers"]) >= 3)
exports = {k: export_svc.build_excel(k) for k in ("users", "orders", "transactions", "commissions", "sellers", "usage")}
check("خروجی Excel همه انواع معتبر است", all(v[:2] == b"PK" and len(v) > 500 for v in exports.values()))
from app.security.crypto import decrypt_bytes, encrypt_bytes
check("رمزنگاری باینری بکاپ", decrypt_bytes(encrypt_bytes(b"backup-data")) == b"backup-data")

print("== فاز ۲: آرشیو سفارش‌های قدیمی ==")
from datetime import datetime as _dt, timedelta as _td, timezone as _tz
with SessionLocal() as db:
    oo = db.get(Order, o1.id)
    oo.created_at = _dt.now(_tz.utc).replace(tzinfo=None) - _td(days=120)
    db.commit()
n_arch = orders.archive_old_orders(90)
with SessionLocal() as db:
    check("آرشیو سفارش قدیمی بدون حذف سوابق مالی", n_arch >= 1 and db.get(Order, o1.id).archived is True)

print("== فاز ۳ (نسخه 1.1): حذف سرور، فایل ovpn، ویدئو، ناوبری، Import واقعی ROS7 ==")
from app.version import APP_VERSION
from app.bot.keyboards import back_only, result_nav
from app.bot.admin_handlers import SRV_FIELD_FA, SRV_NEW_STEPS
from app.bot import common as bot_common
from contextlib import contextmanager as _cm

check("نسخه ربات 1.3.39 است", APP_VERSION == "1.3.277")
check("فیلدهای پورت/پروتکل OpenVPN از فرم سرور حذف شدند",
      "ovpn_port" not in SRV_FIELD_FA and "ovpn_proto" not in SRV_FIELD_FA
      and all(k not in ("ovpn_port", "ovpn_proto") for k, _ in SRV_NEW_STEPS))
_cbs = [b.callback_data for row in back_only("adm:servers").inline_keyboard for b in row]
check("دکمه بازگشت+شروع مجدد+پنل مدیریت در صفحات مدیریت",
      "adm:servers" in _cbs and "main" in _cbs and "admin" in _cbs)
_cbs2 = [b.callback_data for row in result_nav("wallet", is_admin=True).inline_keyboard for b in row]
check("دکمه‌های نتیجه برای مدیر (بازگشت/شروع مجدد/پنل)",
      "wallet" in _cbs2 and "main" in _cbs2 and "admin" in _cbs2)
_cbs3 = [b.callback_data for row in result_nav("wallet", is_admin=False).inline_keyboard for b in row]
check("دکمه‌های نتیجه برای کاربر عادی (بدون پنل مدیریت)",
      "wallet" in _cbs3 and "main" in _cbs3 and "admin" not in _cbs3)

# --- Import روی ROS7: فیلد name + جدایی خطای PPP از UM ---
import importlib as _importlib
_importlib.reload(um)  # برگرداندن توابع واقعی UM (Mockهای فاز قبل حذف شوند)
class _FakeApi:
    def __init__(self, mode):
        self.mode = mode
    def __call__(self, path, **kw):  # generator واقعی (مثل librouteros)
        if path == "/user-manager/user/print":
            yield {"name": "ros7user", "disabled": "no", "shared-users": "4", ".id": "*1"}
            yield {"username": "legacyuser", "disabled": "yes", "shared-users": "1", ".id": "*2"}
            yield {"name": 445566, "disabled": "no", "shared-users": 2, ".id": "*3"}  # عددی -> int
        elif path == "/ppp/secret/print":
            if self.mode == "ppp_fail":
                raise RuntimeError("ppp unavailable")
            yield {"name": "pppuser", "service": "ovpn", "disabled": "no"}

@_cm
def _fake_get_api(sid):
    yield _FakeApi(_state.get("mode", "ok"))
_state = {"mode": "ok"}
_orig_get_api = um.get_api
um.get_api = _fake_get_api  # type: ignore
_users, _errs = um.fetch_existing_users(server_id)
check("Import از ROS7 با فیلد name کار می‌کند",
      {u["username"] for u in _users} == {"ros7user", "legacyuser", "pppuser", "445566"} and _errs == [])
check("Import تعداد اتصال همزمان را از shared-users می‌خواند",
      next(u for u in _users if u["username"] == "ros7user")["shared_users"] == "4")
_state["mode"] = "ppp_fail"
_users2, _errs2 = um.fetch_existing_users(server_id)
check("خطای PPP نتیجه UM را پاک نمی‌کند",
      {u["username"] for u in _users2} == {"ros7user", "legacyuser", "445566"} and len(_errs2) == 1)
um.get_api = _orig_get_api  # type: ignore

# --- اجرای واقعی فراخوانی‌های تغییردهنده (رگرسیون generator تنبل librouteros) ---
_um_state = {"users": [], "calls": []}
class _FakeUMApi:
    def __call__(self, path, **kw):  # generator: فقط با مصرف اجرا می‌شود
        _um_state["calls"].append((path, kw))
        if path == "/user-manager/user/print":
            where = kw.get("where") or ()
            prop, val = (where[0], where[2]) if len(where) == 3 else (None, None)
            for u in _um_state["users"]:
                if prop is None or str(u.get(prop)) == str(val):
                    yield dict(u)
        elif path == "/user-manager/user/add":
            _um_state["users"].append({
                "name": kw.get("name") or kw.get("username"),
                "shared-users": kw.get("shared-users"), ".id": "*9"})
            yield {".id": "*9"}
        elif path in ("/user-manager/user-profile/add",
                      "/user-manager/user-profile/activate-user-profile",
                      "/user-manager/user/set"):
            yield {}
        else:
            yield {}
@_cm
def _fake_um_get_api(sid):
    yield _FakeUMApi()
um.get_api = _fake_um_get_api  # type: ignore
um.create_user(server_id, "newros7user", "pw", "vpn-profile", 2)
um.set_concurrent_limit(server_id, "newros7user", 7)
_paths = [c[0] for c in _um_state["calls"]]
check("ساخت کاربر ROS7 واقعاً روی API اجرا شد (name= و user-profile)",
      "/user-manager/user/add" in _paths and "/user-manager/user-profile/add" in _paths
      and len(_um_state["users"]) == 1 and _um_state["users"][0]["name"] == "newros7user")
check("تنظیم اتصال همزمان روی کاربر ROS7 با name پیدا و اعمال شد",
      "/user-manager/user/set" in _paths
      and _um_state["calls"][-1][1].get("shared-users") == 7)
um.get_api = _orig_get_api  # type: ignore

# --- فایل .ovpn آپلودی مدیر + تزریق اعتبار و حذف سرور ---
srv_del = admin_service.create_server({
    "name": "DEL-1", "host": "10.9.9.9", "api_port": 8728, "api_ssl_port": 8729,
    "use_ssl": True, "username": "admin", "password": "pw", "location_id": 1})
admin_service.set_server_ovpn_file(
    srv_del.id, "server.ovpn",
    b"client\nproto {{PROTO}}\nremote {{HOST}} {{PORT}}\n<auth-user-pass>\nold\nold\n</auth-user-pass>\n")
check("فایل ovpn سرور ذخیره شد", admin_service.get_server(srv_del.id).ovpn_file_name == "server.ovpn")
_doc = bot_common.ovpn_document_bytes({
    "server_id": srv_del.id, "username": "alice1", "password": "secret1",
    "host": "203.0.113.5", "ovpn_port": 1194, "ovpn_proto": "tcp"}).decode()
check("تزریق اعتبار کاربر به فایل ovpn آپلودی",
      "alice1" in _doc and "secret1" in _doc and "old" not in _doc
      and "{{HOST}}" not in _doc and "203.0.113.5 1194" in _doc)
try:
    admin_service.delete_server(server_id)
    check("حذف سرور دارای اکانت رد می‌شود", False)
except ValueError:
    check("حذف سرور دارای اکانت رد می‌شود", True)
check("حذف سرور بدون اکانت انجام شد", admin_service.delete_server(srv_del.id) is True
      and admin_service.get_server(srv_del.id) is None)

# --- آموزش ویدئویی ---
tut_v = admin_service.create_tutorial("android", "ویدئو تست", "متن آموزشی",
                                      media_type="video", file_id="VIDFILE123")
_tut = next(t for t in admin_service.list_tutorials("android") if t["id"] == tut_v.id)
check("آموزش ویدئویی با file_id ذخیره و خوانده می‌شود",
      _tut["media_type"] == "video" and _tut["file_id"] == "VIDFILE123")
admin_service.delete_tutorial(tut_v.id)

# --- شروع تازه با /start: پاک‌شدن user_data ---
import asyncio as _asyncio
from types import SimpleNamespace as _NS
from unittest.mock import AsyncMock as _AM
from app.bot import main as _bot_main
_ctx = _NS(user_data={"state": {"kind": "adm_srv_new"}, "buy_pid": 5})
_upd = _NS(
    callback_query=None,
    effective_user=_NS(id=1001, first_name="Ali", last_name=None, username="ali"),
    message=_NS(text="/start", reply_text=_AM()),
)
_asyncio.run(_bot_main.start(_upd, _ctx))
check("/start وضعیت و داده قبلی کاربر را کامل پاک می‌کند", _ctx.user_data == {})

# --- اطلاعات آپدیت ---
from app.services import updater as _updater
_info = _updater.repo_info()
check("repo_info نسخه و کامیت را می‌خواند", _info["version"] == "1.3.277" and bool(_info["commit"]))

print("== فاز ۳: تست دود هندلرهای تلگرام (SSL/حذف/ovpn/ویدئو/آپدیت) ==")
from unittest.mock import AsyncMock as _AMock
from app.bot import admin_handlers as _adm_h, user_handlers as _usr_h

def _fake_cb(data, tg=111):
    q = _NS(data=data, from_user=_NS(id=tg),
            message=_NS(chat=_NS(id=tg)),
            edit_message_text=_AMock(), answer=_AMock(), bot=_AMock())
    upd = _NS(callback_query=q, effective_user=_NS(id=tg),
              effective_chat=_NS(id=tg),
              message=_NS(reply_text=_AMock(), video=None, document=None, animation=None))
    return upd, q

def _markup_cbs(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]

srv_ui = admin_service.create_server({
    "name": "UI-1", "host": "10.9.9.10", "api_port": 8728, "api_ssl_port": 8729,
    "use_ssl": True, "username": "admin", "password": "pw", "location_id": 1})

# دکمه SSL در ویرایش سرور
_upd, _q = _fake_cb(f"adm:srvedit:{srv_ui.id}:use_ssl")
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, f"adm:srvedit:{srv_ui.id}:use_ssl", 111))
check("ویرایش SSL با دکمه شیشه‌ای انجام می‌شود",
      f"adm:srvsslset:{srv_ui.id}:1" in _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"]))

# انتخاب SSL در ساخت سرور
_ctx = _NS(user_data={"state": {"kind": "adm_srv_new", "step": 4, "buf": {"name": "X"}}}, bot=_AMock())
_upd, _q = _fake_cb("adm:srvsslnew:0")
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:srvsslnew:0", 111))
check("انتخاب SSL در ساخت سرور با دکمه، فلو را جلو می‌برد",
      _ctx.user_data["state"]["buf"].get("use_ssl") == "false"
      and _ctx.user_data["state"]["step"] == 5)

# ست‌کردن SSL از دکمه ویرایش
_upd, _q = _fake_cb(f"adm:srvsslset:{srv_ui.id}:0")
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, f"adm:srvsslset:{srv_ui.id}:0", 111))
check("دکمه SSL مقدار سرور را تغییر می‌دهد", admin_service.get_server(srv_ui.id).use_ssl is False)

# تأیید حذف سرور
_upd, _q = _fake_cb(f"adm:srvdel:{srv_ui.id}")
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, f"adm:srvdel:{srv_ui.id}", 111))
check("حذف سرور صفحه تأیید با دکمه دارد",
      f"adm:srvdelok:{srv_ui.id}" in _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"]))

# آپلود فایل ovpn از پیام تلگرام
_upd, _q = _fake_cb(f"adm:srvovpn:{srv_ui.id}")
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, f"adm:srvovpn:{srv_ui.id}", 111))
check("دکمه آپلود ovpn حالت دریافت فایل را فعال می‌کند",
      _ctx.user_data.get("state", {}).get("kind") == "adm_srv_ovpn")
_upd.message.document = _NS(file_id="F1", file_name="my.ovpn", file_size=13)
_ctx.bot.get_file = _AMock(return_value=_NS(
    download_as_bytearray=_AMock(return_value=b"client\nremote x")))
_asyncio.run(_adm_h.handle_document(_upd, _ctx, _ctx.user_data["state"]))
check("فایل ovpn ارسالی مدیر ذخیره شد",
      admin_service.get_server(srv_ui.id).ovpn_file_name == "my.ovpn"
      and "state" not in _ctx.user_data)

# ویدئوی آموزش: دریافت فایل + تکمیل ساخت آموزش
_ctx = _NS(user_data={"state": {"kind": "adm_tut_new", "os": "android", "step": 1,
                                 "buf": {"text": "توضیح"}}}, bot=_AMock())
_upd, _q = _fake_cb("x")
_upd.message.video = _NS(file_id="VID9")
_asyncio.run(_adm_h.handle_media(_upd, _ctx, _ctx.user_data["state"]))
check("ویدئوی آموزش دریافت و مرحله بعد فعال شد",
      _ctx.user_data["state"]["buf"].get("file_id") == "VID9"
      and _ctx.user_data["state"]["step"] == 2)
_upd.message.reply_text = _AMock()
_asyncio.run(_adm_h.handle_text(_upd, _ctx, _ctx.user_data["state"], "-"))
_tut2 = next((t for t in admin_service.list_tutorials("android") if t["title"] == "توضیح"), None)
check("آموزش ویدئویی از فلو کامل ساخته شد", _tut2 is not None and _tut2["file_id"] == "VID9")
if _tut2:
    admin_service.delete_tutorial(_tut2["id"])

# نمایش آموزش ویدئویی به کاربر
_tut3 = admin_service.create_tutorial("android", "نمایش ویدئو", "متن", media_type="video", file_id="VIDSHOW")
_upd, _q = _fake_cb("tutshow:1", tg=1002)
del _q.bot  # شبیه‌سازی PTB 22: آبجکت تلگرام دیگر .bot ندارد
_tut_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h._show_tutorial(_upd, _tut_ctx, _tut3.id))
check("ارسال ویدئو به کاربر در آموزش انجام می‌شود", _tut_ctx.bot.send_video.await_count == 1)
admin_service.delete_tutorial(_tut3.id)

# صفحه آپدیت ربات
_upd, _q = _fake_cb("adm:update")
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:update", 111))
check("صفحه آپدیت ربات نسخه جاری را نشان می‌دهد",
      "1.3.277" in str(_q.edit_message_text.call_args.args[0]))
admin_service.delete_server(srv_ui.id)


print("== فاز ۴ (نسخه 1.2): پروفایل MikroTik محصول + معرف سراسری + تخفیف ==")
from app.services import referral as referral_svc
from app.bot.admin_handlers import PROD_NEW_STEPS, PROD_FIELD_FA

_step_keys = [k for k, _ in PROD_NEW_STEPS]
check("سؤالات اتصال همزمان/اکانت مجاز/پورسانت معرف از ساخت محصول حذف شدند",
      "concurrent_connections" not in _step_keys and "allowed_accounts" not in _step_keys
      and "commission_rate" not in _step_keys and "concurrent_connections" not in PROD_FIELD_FA
      and "commission_rate" not in PROD_FIELD_FA)
check("نام و قیمت محصول جدید از مدیر پرسیده نمی‌شود (خودکار از مدت/حجم و فرمول)",
      "name" not in _step_keys and "price" not in _step_keys
      and _step_keys[0] == "duration_months")
check("محصول به پروفایل MikroTik وصل می‌شود (خودکار در ساخت + فیلد ویرایش)",
      "um_profile_name" not in _step_keys and "um_profile_name" in PROD_FIELD_FA)

# تنظیمات سراسری معرف: پاداش ۱۰٪ + تخفیف خریدار ۱۰٪
admin_service.set_setting("referral_reward_percent", "10")
admin_service.set_setting("referral_discount_percent", "10")
check("تنظیمات سراسری معرف خوانده می‌شود",
      referral_svc.reward_percent() == 10.0 and referral_svc.discount_percent() == 10.0)
o_ref = orders.create_order(u2_id, product_id, "wallet", server_id=server_id,
                            idempotency_key="v12-refkey")
check("تخفیف معرف فوری کسر نمی‌شود؛ مبلغ کامل سفارش (۳۰۰هزار) ثبت می‌شود", o_ref.amount == 300000)
with SessionLocal() as db:
    _comms = {c.type: c.amount for c in db.query(Commission).filter_by(order_id=o_ref.id).all()}
    _snap = db.get(Order, o_ref.id).commission_snapshot or {}
    check("پاداش معرف ۱۰٪ مبلغ کامل سفارش ثبت شد (۳۰هزار)", _comms.get("referrer") == 30000)
    check("اسنپ‌شات معرف سراسری ذخیره شد",
          _snap.get("referral_reward_percent") == 10.0 and _snap.get("referral_discount_amount") == 30000)
o_noref = orders.create_order(u1_id, product_id, "wallet", server_id=server_id,
                              idempotency_key="v12-noref")
check("کاربر بدون معرف تخفیف نمی‌گیرد", o_noref.amount == 300000)

# یافتن معرف با نام کاربری/شماره موبایل
check("نرمال‌سازی شماره موبایل (+98 و ارقام فارسی)",
      referral_svc.normalize_phone("+98 912 345 6789") == "9123456789"
      and referral_svc.normalize_phone("۰۹۱۲۳۴۵۶۷۸۹") == "9123456789")
with SessionLocal() as db:
    _u3 = User(telegram_id=3003, first_name="Ref", username="SmokeRef", phone_number="09120001122")
    db.add(_u3); db.commit(); _u3_id = _u3.id
    _u4 = User(telegram_id=3004, first_name="Buyer4")
    db.add(_u4); db.commit(); _u4_id = _u4.id
_ref_by_name = referral_svc.find_referrer("@smokeref")
_ref_by_phone = referral_svc.find_referrer("+989120001122")
check("معرف با نام کاربری و با شماره موبایل پیدا می‌شود",
      _ref_by_name is not None and _ref_by_name.id == _u3_id
      and _ref_by_phone is not None and _ref_by_phone.id == _u3_id)
check("کاربر نمی‌تواند خودش را معرف خودش کند",
      referral_svc.find_referrer("@SmokeRef", exclude_user_id=_u3_id) is None)
_ok_s, _m_s = referral_svc.set_referrer_by_identifier(_u4_id, "09120001122")
check("ثبت معرف با شماره موبایل", _ok_s is True)
_ok_s2, _ = referral_svc.set_referrer_by_identifier(_u4_id, "@SmokeRef")
check("ثبت دوباره معرف رد می‌شود", _ok_s2 is False)

# پروویژنینگ با پروفایل متصل به محصول
_bound_state = {"profiles": ["VIP30", "OTHER"], "users": [], "assigned": [], "calls": []}
class _BoundApi:
    def __call__(self, path, **kw):
        _bound_state["calls"].append((path, kw))
        where = kw.get("where") or ()
        if path == "/user-manager/profile/print":
            for _n in _bound_state["profiles"]:
                yield {"name": _n}
        elif path == "/user-manager/user/print":
            for _u in _bound_state["users"]:
                if len(where) == 3 and str(_u.get(where[0])) != str(where[2]):
                    continue
                yield dict(_u)
        elif path == "/user-manager/user/add":
            _u = {"name": kw.get("name") or kw.get("username"),
                  "shared-users": kw.get("shared-users"), ".id": "*77"}
            _bound_state["users"].append(_u)
            yield {".id": "*77"}
        elif path == "/user-manager/user-profile/print":
            for _a in _bound_state["assigned"]:
                if len(where) == 3 and str(_a.get(where[0])) != str(where[2]):
                    continue
                yield dict(_a)
        elif path == "/user-manager/user-profile/add":
            _bound_state["assigned"].append(
                {"user": kw.get("user"), "profile": kw.get("profile"), ".id": "*5"})
            yield {}
        elif path == "/user-manager/user/remove":
            _bound_state["users"] = [_u for _u in _bound_state["users"]
                                     if _u.get(".id") != kw.get(".id")]
            yield {}
        elif path == "/user-manager/user-profile/remove":
            yield {}
        else:
            yield {}
@_cm
def _bound_get_api(sid):
    yield _BoundApi()
um.get_api = _bound_get_api  # type: ignore
check("فهرست پروفایل‌های UM خوانده می‌شود", um.list_um_profiles(server_id) == ["VIP30", "OTHER"])
_bound_prod = admin_service.create_product({
    "name": "بسته VIP", "price": 50000, "duration_days": 30, "volume_bytes": 0,
    "um_profile_name": "VIP30"})
_o_bound = orders.create_order(_u4_id, _bound_prod.id, "wallet", server_id=server_id,
                               idempotency_key="v12-bound")
_r_bound = provisioning.provision_order(_o_bound.id)
_add_calls = [kw for pth, kw in _bound_state["calls"] if pth == "/user-manager/user-profile/add"]
_prod_paths = [pth for pth, _ in _bound_state["calls"]]
check("خرید محصول پروفایل‌دار: یوزر با همان پروفایل ساخته شد (بدون ساخت پروفایل خودکار)",
      ("_admin" in _r_bound["username"] and len(_r_bound["username"].rsplit("_", 1)[-1]) == 6 and _r_bound["username"].rsplit("_", 1)[-1].isalnum() and any(c.isalpha() for c in _r_bound["username"].rsplit("_", 1)[-1]) and any(c.isdigit() for c in _r_bound["username"].rsplit("_", 1)[-1]))
      and any(kw.get("profile") == "VIP30" for kw in _add_calls)
      and "/user-manager/profile/add" not in _prod_paths)
check("با پروفایل متصل هم shared-users روی یوزر UM ست می‌شود (پیش‌فرض ۳)",
      [kw.get("shared-users") for pth, kw in _bound_state["calls"]
       if pth == "/user-manager/user/add"] == [3]
      and _bound_state["users"] and _bound_state["users"][0]["shared-users"] == 3)

# پروفایل ناموجود روی سرور → خودکار ساخته می‌شود (نسخه 1.3.143)
_bound_state["profiles"] = ["OTHER"]
_bound_state["calls"] = []
_o_missing = orders.create_order(_u4_id, _bound_prod.id, "wallet", server_id=server_id,
                                 fingerprint="missing-prof", idempotency_key="v12-missing")
_missing_msg = ""
try:
    provisioning.provision_order(_o_missing.id)
except Exception as e:  # noqa: BLE001
    _missing_msg = str(e)
_missing_paths = [p for p, _ in _bound_state["calls"]]
check("پروفایل ناموجود روی سرور خودکار (پروفایل+لیمیت+لینک) ساخته می‌شود و کاربر ساخته می‌شود",
      not _missing_msg
      and "/user-manager/profile/add" in _missing_paths
      and "/user-manager/limitation/add" in _missing_paths
      and "/user-manager/profile-limitation/add" in _missing_paths
      and "/user-manager/user/add" in _missing_paths
      and any(kw.get("name") == "VIP30" and kw.get("validity") == "30d"
              for pth, kw in _bound_state["calls"]
              if pth == "/user-manager/profile/add")
      and any(kw.get("name") == "VIP30"
              for pth, kw in _bound_state["calls"]
              if pth == "/user-manager/limitation/add"))

# تمدید با پروفایل متصل: حذف انتساب قبلی و فعال‌سازی دوباره همان پروفایل
_bound_state["profiles"] = ["VIP30"]
_bound_state["calls"] = []
_o_renew_bound = orders.create_order(_u4_id, _bound_prod.id, "wallet", server_id=server_id,
                                     account_id=_r_bound["account_id"],
                                     idempotency_key="v12-bound-renew")
provisioning.provision_order(_o_renew_bound.id)
_ren_paths = [p for p, _ in _bound_state["calls"]]
check("تمدید پروفایل‌دار: کاربر بازسازی (حذف و ساخت مجدد) و VIP30 دوباره فعال شد",
      "/user-manager/user/remove" in _ren_paths
      and any(kw.get("profile") == "VIP30" for pth, kw in _bound_state["calls"]
              if pth == "/user-manager/user-profile/add")
      and any(kw.get("shared-users") == 3 for pth, kw in _bound_state["calls"]
              if pth == "/user-manager/user/set"))
um.get_api = _orig_get_api  # type: ignore

# دکمه‌های ناوبری نتیجه (بازگشت + شروع مجدد + پنل مدیریت فقط مدیر)
def _nav_labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]
check("ناوبری نتیجه کاربر: بازگشت + شروع مجدد",
      "🔙 بازگشت" in _nav_labels(result_nav("main")) and "🏠 شروع مجدد" in _nav_labels(result_nav("main")))
check("ناوبری نتیجه مدیر: بازگشت + شروع مجدد + پنل مدیریت",
      "🛠 پنل مدیریت" in _nav_labels(result_nav("adm:products", is_admin=True)))

# هندلر پرسش معرف: /start اولین ورود → سؤال؛ «نه» → ثبت prompted؛ «بله» + شماره موبایل → معرف
from app.bot import main as _main_h
_tg_new = 3006
with SessionLocal() as db:
    db.query(User).filter_by(telegram_id=_tg_new).delete(); db.commit()
_start_upd = _NS(
    message=_NS(text="/start", reply_text=_AMock()),
    callback_query=None,
    effective_user=_NS(id=_tg_new, first_name="New", last_name="", username=None),
    effective_chat=_NS(id=_tg_new))
_start_ctx = _NS(user_data={"stale": 1}, bot=_AMock())
_asyncio.run(_main_h.start(_start_upd, _start_ctx))
_start_text = str(_start_upd.message.reply_text.call_args.args[0])
_start_kb = _start_upd.message.reply_text.call_args.kwargs.get("reply_markup")
check("/start اولین ورود سؤال «معرف داری؟» را نشان می‌دهد",
      "معرف" in _start_text and _start_ctx.user_data.get("stale") is None
      and _markup_cbs(_start_kb) == ["ref:yes", "ref:no", "ref:later"])

_upd, _q = _fake_cb("ref:no", tg=_tg_new)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, "ref:no", _tg_new))
with SessionLocal() as db:
    _nu = db.query(User).filter_by(telegram_id=_tg_new).first()
    check("پاسخ «نه» سؤال معرف ثبت و منوی اصلی نمایش داده شد",
          _nu is not None and _nu.referral_prompted is True and _nu.referrer_id is None)

with SessionLocal() as db:
    _u5 = User(telegram_id=3005, first_name="Buyer5")
    db.add(_u5); db.commit(); _u5_id = _u5.id
_upd, _q = _fake_cb("ref:yes", tg=3005)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, "ref:yes", 3005))
check("دکمه «بله، معرف دارم» حالت ورود معرف را فعال می‌کند",
      (_ctx.user_data.get("state") or {}).get("kind") == "ref_ask")
_txt_upd = _NS(effective_user=_NS(id=3005),
               message=_NS(text="09120001122", reply_text=_AMock()))
_asyncio.run(_usr_h.handle_text(_txt_upd, _ctx, _ctx.user_data["state"], "09120001122"))
with SessionLocal() as db:
    _u5db = db.get(User, _u5_id)
    check("ورود شماره موبایل معرف، معرف را ثبت کرد",
          _u5db.referrer_id == _u3_id and _u5db.referral_prompted is True)
check("پیام موفقیت ثبت معرف دکمه‌های ناوبری دارد",
      "✅" in str(_txt_upd.message.reply_text.call_args.args[0])
      and bool(_txt_upd.message.reply_text.call_args.kwargs.get("reply_markup")))



print("== حذف محصول (نسخه 1.2.1) ==")
_tmp_prod = admin_service.create_product({"name": "محصول حذفی", "price": 1000})
check("حذف محصول بدون اکانت/سفارش انجام شد",
      admin_service.delete_product(_tmp_prod.id) is True
      and admin_service.get_product(_tmp_prod.id) is None)
_del_guard = ""
try:
    admin_service.delete_product(_bound_prod.id)  # اکانت و سفارش دارد
except ValueError as e:
    _del_guard = str(e)
check("حذف محصول دارای اکانت/سفارش رد می‌شود", "قابل حذف نیست" in _del_guard)
_tmp_prod2 = admin_service.create_product({"name": "محصول حذفی ۲", "price": 1000})
_upd, _q = _fake_cb(f"adm:proddel:{_tmp_prod2.id}")
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, f"adm:proddel:{_tmp_prod2.id}", 111))
check("دکمه حذف محصول صفحه تأیید دارد",
      "حذف" in str(_q.edit_message_text.call_args.args[0]))
_upd, _q = _fake_cb(f"adm:proddelok:{_tmp_prod2.id}")
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, f"adm:proddelok:{_tmp_prod2.id}", 111))
check("تأیید حذف محصول، محصول را پاک می‌کند",
      admin_service.get_product(_tmp_prod2.id) is None)


print("== اعتبار قابل کپی هنگام تأیید رسید (نسخه 1.2.2) ==")
from app.bot import common as _common
from datetime import datetime as _dt, timezone as _tz
from app.models import PaymentReceipt as _PR
_ct = _common.credentials_text({"username": "vpnx1", "password": "Pw123"})
check("یوزر/پسورد به‌صورت code قابل کپی ارسال می‌شود",
      "<code>vpnx1</code>" in _ct and "<code>Pw123</code>" in _ct)
check("کاراکترهای خاص در متن اعتبار escape می‌شوند",
      "<code>a&lt;b</code>" in _common.credentials_text({"username": "a<b", "password": "x"}))
_o_receipt = orders.create_order(_u5_id, product_id, "card", idempotency_key="v122-receipt")
with SessionLocal() as db:
    _rcpt = _PR(order_id=_o_receipt.id, user_id=_u5_id, photo_file_id="PH1", status="pending")
    db.add(_rcpt); db.commit(); _rcpt_id = _rcpt.id
_orig_prov = _adm_h.provision_order
_adm_h.provision_order = lambda oid: {  # type: ignore
    "username": "vpntest9", "password": "TestPw123", "server_id": server_id,
    "server_name": "DE-1", "host": "127.0.0.1", "ovpn_port": 1194, "ovpn_proto": "tcp",
    "expires_at": _dt.now(_tz.utc), "volume_limit_bytes": 0, "concurrent_limit": 3}
_upd, _q = _fake_cb("receipt:0:a", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h._review_receipt(_upd, _ctx, _rcpt_id, "a", 111))
_adm_h.provision_order = _orig_prov  # type: ignore
_send_texts = [(c.kwargs.get("text") or "", c.kwargs.get("parse_mode"))
               for c in _ctx.bot.send_message.call_args_list]
check("پس از تأیید مدیر، یوزر/پسورد قابل کپی برای کاربر ارسال شد",
      any(pm == "HTML" and "<code>vpntest9</code>" in t and "<code>TestPw123</code>" in t
          for t, pm in _send_texts))
check("صفحه تأیید مدیر هم رمز عبور را نشان می‌دهد",
      "TestPw123" in str(_q.edit_message_text.call_args.args[0]))


print("== مقاوم‌سازی ساخت کاربر روی روتر واقعی (نسخه 1.2.3) ==")
from app.mikrotik.client import MikroTikClientError as _MtErr
_nowhere_state = {"users": [], "calls": []}
class _NoWhereApi:
    def __call__(self, path, **kw):
        _nowhere_state["calls"].append(path)
        if "where" in kw:
            raise RuntimeError("where operator not supported")
        if path == "/user-manager/user/print":
            for _u in _nowhere_state["users"]:
                yield dict(_u)
        elif path == "/user-manager/user/add":
            _nowhere_state["users"].append({"name": kw.get("name"), ".id": "*1"})
            yield {".id": "*1"}
        elif path == "/user-manager/user-profile/print":
            yield {"user": _nowhere_state["users"][-1]["name"] if _nowhere_state["users"] else "?",
                   "profile": "VIP30", ".id": "*2"}
        else:
            yield {}
@_cm
def _nowhere_get_api(sid):
    yield _NoWhereApi()
um.get_api = _nowhere_get_api  # type: ignore
um.create_user(server_id, "nowhereuser", "pw", "VIP30", None)
check("ساخت کاربر بدون تکیه بر where در librouteros انجام می‌شود",
      len(_nowhere_state["users"]) == 1
      and "/user-manager/user-profile/add" in _nowhere_state["calls"])
um.get_api = _orig_get_api  # type: ignore

class _BadProfileApi:
    def __call__(self, path, **kw):
        if path == "/user-manager/user/print":
            return
            yield {}
        elif path == "/user-manager/user/add":
            yield {".id": "*3"}
        elif path == "/user-manager/user-profile/add":
            raise RuntimeError("bad profile name")
        elif path == "/user-manager/user/create-and-activate-profile":
            raise RuntimeError("v6 customer invalid")
        else:
            yield {}
@_cm
def _badprof_get_api(sid):
    yield _BadProfileApi()
um.get_api = _badprof_get_api  # type: ignore
_act_err = ""
try:
    um.create_user(server_id, "badprofuser", "pw", "WRONG", None)
except _MtErr as e:
    _act_err = str(e)
um.get_api = _orig_get_api  # type: ignore
check("خطای واقعی فعال‌سازی پروفایل به‌جای خطای عمومی گزارش می‌شود",
      "bad profile name" in _act_err and "v6 customer invalid" in _act_err)

_orig_create = um.create_user
um.ensure_profile_and_limitation = lambda *a, **k: "vpn-x"  # type: ignore
def _boom_create(*a, **k):
    raise RuntimeError("boom-raw-42")
um.create_user = _boom_create  # type: ignore
_o_boom = orders.create_order(_u4_id, product_id, "wallet", server_id=server_id,
                              idempotency_key="v123-boom")
_boom_msg = ""
try:
    provisioning.provision_order(_o_boom.id)
except _MtErr as e:
    _boom_msg = str(e)
um.create_user = _orig_create  # type: ignore
check("خطای خام MikroTik در پروویژنینگ به پیام قابل‌نمایش تبدیل می‌شود",
      "boom-raw-42" in _boom_msg)


print("== فایل خام کانفیگ: تزریق خودکار یوزر/پسورد با حفظ سرتیفیکیت (نسخه 1.2.4) ==")
_raw_tmpl = ("client\ndev tun\n<ca>\nCERTDATA\n</ca>\n<cert>\nUSERCERT\n</cert>\n"
             "auth-user-pass\nremote example.com 1194\n")
_inj = _common._inject_credentials(_raw_tmpl, {"username": "vpnabc", "password": "Pw9"})
check("دستور خالی auth-user-pass فایل خام MikroTik با اعتبار کاربر جایگزین شد",
      "<auth-user-pass>\nvpnabc\nPw9\n</auth-user-pass>" in _inj)
check("سرتیفیکیت‌ها و تنظیمات خاص فایل خام دست‌نخورده ماندند",
      "CERTDATA" in _inj and "USERCERT" in _inj and "remote example.com 1194" in _inj
      and _inj.count("auth-user-pass") == 2)
_inj2 = _common._inject_credentials("client\nauth-user-pass auth.txt\n",
                                    {"username": "u2", "password": "p2"})
check("auth-user-pass با آرگومان فایل هم به بلوک داخلی تبدیل می‌شود",
      "<auth-user-pass>\nu2\np2\n</auth-user-pass>" in _inj2 and "auth.txt" not in _inj2)
admin_service.set_default_ovpn_file("rawdef.ovpn", _raw_tmpl.encode())
_def = admin_service.get_default_ovpn_file()
check("فایل خام پیش‌فرض ذخیره و خوانده می‌شود",
      _def is not None and _def["file_name"] == "rawdef.ovpn" and b"CERTDATA" in _def["data"])
_out_def = _common.ovpn_document_bytes({
    "username": "vpnz9", "password": "Zz9", "server_id": server_id,
    "host": "h.example", "ovpn_port": 1194, "ovpn_proto": "tcp"}).decode()
check("سرور بدون فایل اختصاصی: فایل خام پیش‌فرض با اعتبار کاربر ارسال می‌شود",
      "CERTDATA" in _out_def and "<auth-user-pass>\nvpnz9\nZz9\n</auth-user-pass>" in _out_def)
admin_service.clear_default_ovpn_file()
_out_gen = _common.ovpn_document_bytes({
    "username": "vpnz9", "password": "Zz9", "server_id": server_id,
    "host": "h.example", "ovpn_port": 1194, "ovpn_proto": "tcp"}).decode()
check("پس از حذف پیش‌فرض، کانفیگ خودکار ساخته می‌شود",
      admin_service.get_default_ovpn_file() is None and "CERTDATA" not in _out_gen)
_upd, _q = _fake_cb("x")
_upd.message.document = _NS(file_name="stray.ovpn", file_size=10, file_id="FX")
_hint_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_main_h.media_router(_upd, _hint_ctx))
check("ارسال فایل بدون زدن دکمه آپلود، راهنما می‌گیرد (نه سکوت)",
      _upd.message.reply_text.await_count == 1
      and "ثبت نمی‌شود" in str(_upd.message.reply_text.call_args.args[0]))
_upd, _q = _fake_cb("adm:setovpn", tg=111)
_upd.message.document = _NS(file_id="F9", file_name="rawdef2.ovpn", file_size=20)
_ctx = _NS(user_data={"state": {"kind": "adm_default_ovpn"}}, bot=_AMock())
_ctx.bot.get_file = _AMock(return_value=_NS(
    download_as_bytearray=_AMock(return_value=b"<ca>CERT2</ca>\nauth-user-pass\n")))
_asyncio.run(_adm_h.handle_document(_upd, _ctx, _ctx.user_data["state"]))
_def2 = admin_service.get_default_ovpn_file()
check("آپلود از مسیر تنظیمات، فایل پیش‌فرض را ذخیره می‌کند",
      _def2 is not None and _def2["file_name"] == "rawdef2.ovpn" and b"CERT2" in _def2["data"])
admin_service.clear_default_ovpn_file()


print("== دکمه کانال اطلاع‌رسانی در ورود اول (نسخه 1.2.5) ==")
from app.bot.keyboards import referral_prompt_keyboard as _ref_kb
_kb = _ref_kb("https://t.me/mychannel")
_urls = [b.url for row in _kb.inline_keyboard for b in row if b.url]
_cbs_rk = [b.callback_data for row in _kb.inline_keyboard for b in row if b.callback_data]
check("دکمه کانال با لینک در صفحه ورود اول قرار گرفت",
      _urls == ["https://t.me/mychannel"] and _cbs_rk == ["ref:yes", "ref:no", "ref:later"])
check("بدون لینک کانال، دکمه‌ای اضافه نمی‌شود",
      all(b.url is None for row in _ref_kb().inline_keyboard for b in row))
admin_service.set_setting("channel_url", "https://t.me/mychannel")
check("لینک کانال از تنظیمات خوانده می‌شود", referral_svc.channel_url() == "https://t.me/mychannel")
_upd, _q = _fake_cb("x", tg=111)
_asyncio.run(_usr_h.show_referral_prompt(_upd, 111))
_pm = _q.edit_message_text.call_args.kwargs.get("reply_markup")
check("پرامپت ورود اول دکمه عضویت در کانال را نشان می‌دهد",
      any(b.url == "https://t.me/mychannel" for row in _pm.inline_keyboard for b in row))
_txt_upd = _NS(effective_user=_NS(id=111),
               message=_NS(text="@MyChan99", reply_text=_AMock()))
_ctx = _NS(user_data={"state": {"kind": "adm_set_card", "field": "channel_url"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_txt_upd, _ctx, _ctx.user_data["state"], "@MyChan99"))
check("مدیر می‌تواند لینک کانال را از تنظیمات عوض کند (@نام کانال)",
      admin_service.get_setting("channel_url") == "https://t.me/MyChan99")
_txt_upd2 = _NS(effective_user=_NS(id=111),
                message=_NS(text="not-a-link", reply_text=_AMock()))
_ctx2 = _NS(user_data={"state": {"kind": "adm_set_card", "field": "channel_url"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_txt_upd2, _ctx2, _ctx2.user_data["state"], "not-a-link"))
check("لینک نامعتبر رد می‌شود و قبلی می‌ماند",
      admin_service.get_setting("channel_url") == "https://t.me/MyChan99"
      and "⚠️" in str(_txt_upd2.message.reply_text.call_args.args[0]))
_txt_upd3 = _NS(effective_user=_NS(id=111),
                message=_NS(text="-", reply_text=_AMock()))
_ctx3 = _NS(user_data={"state": {"kind": "adm_set_card", "field": "channel_url"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_txt_upd3, _ctx3, _ctx3.user_data["state"], "-"))
check("با «-» دکمه کانال حذف می‌شود", referral_svc.channel_url() == "")
admin_service.set_setting("channel_url", "")


admin_service.set_setting("channel_url", "https://t.me/HomeChan")
_upd, _q = _fake_cb("admin", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "admin", 111))
_home_kb = _q.edit_message_text.call_args.kwargs.get("reply_markup")
check("دکمه لینک کانال مستقیم در پنل مدیریت (خانه) هست تا مدیر دستی وارد کند",
      "adm:setcard:channel_url" in _markup_cbs(_home_kb)
      and "HomeChan" in str(_q.edit_message_text.call_args.kwargs.get("reply_markup")))
admin_service.set_setting("channel_url", "")


print("== ناوبری همه پیام‌ها + سفارش فارسی + لیست کاربران (نسخه 1.3.0) ==")
import glob as _glob, re as _re
_pat = _re.compile(r"\.(reply_text|send_message|send_document|send_video|send_photo|send_animation)\(")
_missing = []
for _f in sorted(_glob.glob("app/bot/*.py") + _glob.glob("app/scheduler/*.py")):
    _src = open(_f).read()
    for _m in _pat.finditer(_src):
        _i = _m.end() - 1; _d = 0; _j = _i
        while _j < len(_src):
            _c = _src[_j]
            if _c == "(": _d += 1
            elif _c == ")":
                _d -= 1
                if _d == 0: break
            _j += 1
        if "reply_markup" not in _src[_m.start():_j + 1]:
            _missing.append(_f)
check("هیچ پیام ارسالی ربات بدون دکمه بازگشت/شروع مجدد نیست", _missing == [])
check("وضعیت و روش پرداخت سفارش فارسی است",
      _common.method_fa("card") == "کارت‌به‌کارت"
      and _common.status_fa("awaiting_receipt") == "در انتظار رسید")
_upd, _q = _fake_cb("adm:ord:pending", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:ord:pending", 111))
_ord_text = str(_q.edit_message_text.call_args.args[0])
_ord_kb = _q.edit_message_text.call_args.kwargs.get("reply_markup")
_ord_labels = [b.text for row in _ord_kb.inline_keyboard for b in row]
check("عنوان و دکمه‌های فیلتر سفارش‌ها فارسی‌اند",
      "در انتظار پرداخت" in _ord_text and "(pending)" not in _ord_text
      and "pending" not in _ord_labels and "همه سفارش‌ها" in _ord_labels)
_page1 = admin_service.list_users(1, 10)
_page2 = admin_service.list_users(2, 10)
_ids1 = {u["id"] for u in _page1["items"]}
_ids2 = {u["id"] for u in _page2["items"]}
check("لیست کاربران صفحه‌بندی دارد و صفحات تکراری نیستند",
      _page1["total"] >= len(_ids1) and _page1["pages"] >= 1
      and (not _ids1.intersection(_ids2) or _page1["total"] <= 10))
_upd, _q = _fake_cb("adm:users", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:users", 111))
_usr_kb = _q.edit_message_text.call_args.kwargs.get("reply_markup")
_usr_cbs = _markup_cbs(_usr_kb)
check("بخش کاربران لیست قابل‌انتخاب + جستجو + صفحه‌بندی دارد",
      any(c.startswith("adm:user:") for c in _usr_cbs) and "adm:usersearch" in _usr_cbs
      and "صفحه" in str(_q.edit_message_text.call_args.args[0]))
_upd, _q = _fake_cb("adm:userspage:2", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:userspage:2", 111))
check("صفحه‌بندی لیست کاربران کار می‌کند",
      "صفحه 2" in str(_q.edit_message_text.call_args.args[0]))
_qry = _NS(from_user=_NS(id=1002), edit_message_text=_AMock())
_asyncio.run(_common.safe_edit(_qry, "x"))
_se_kb = _qry.edit_message_text.call_args.kwargs.get("reply_markup")
check("safe_edit بدون کیبورد هم دکمه ناوبری می‌گذارد",
      _se_kb is not None and "main" in _markup_cbs(_se_kb))


print("== جستجوی تقریبی کاربران با بخشی از نام (نسخه 1.3.1) ==")
with SessionLocal() as db:
    _su = User(telegram_id=777001, first_name="علی", last_name="رضایی",
               username="AliReza99", phone_number="09121112233")
    db.add(_su); db.flush()
    db.add(UserAccount(user_id=_su.id, username="vpnpartial1",
                       password_encrypted="", server_id=server_id, status="active"))
    db.commit(); _su_id = _su.id
def _found(q):
    return any(r["id"] == _su_id for r in admin_service.search_users(q))
check("جستجو با بخشی از نام فارسی نتیجه می‌دهد", _found("علی") and _found("رضا"))
check("جستجو با نام کاربری ناقص و با @ نتیجه می‌دهد",
      _found("alire") and _found("@AliReza"))
check("جستجو با نام کامل بدون فاصله نتیجه می‌دهد", _found("علیرضا"))
check("جستجو با بخشی از شماره موبایل و آیدی تلگرام نتیجه می‌دهد",
      _found("0912111") and _found("77700"))
check("جستجو با بخشی از یوزر OpenVPN نتیجه می‌دهد", _found("vpnpartial"))
_txt_upd = _NS(effective_user=_NS(id=111),
               message=_NS(text="zzznope99", reply_text=_AMock()))
_ctx = _NS(user_data={"state": {"kind": "adm_search_user"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_txt_upd, _ctx, _ctx.user_data["state"], "zzznope99"))
_fb_kb = _txt_upd.message.reply_text.call_args.kwargs.get("reply_markup")
check("نبود نتیجه: لیست کاربران برای انتخاب نشان داده می‌شود",
      "پیدا نشد" in str(_txt_upd.message.reply_text.call_args.args[0])
      and any(c.startswith("adm:user:") for c in _markup_cbs(_fb_kb)))
_txt_upd = _NS(effective_user=_NS(id=111),
               message=_NS(text="رضا", reply_text=_AMock()))
_ctx = _NS(user_data={"state": {"kind": "adm_search_user"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_txt_upd, _ctx, _ctx.user_data["state"], "رضا"))
_rs_kb = _txt_upd.message.reply_text.call_args.kwargs.get("reply_markup")
check("نتیجه جستجو به‌صورت دکمه قابل انتخاب است",
      f"adm:user:{_su_id}" in _markup_cbs(_rs_kb))


print("== تنظیم مدت/حجم اکانت تست از پنل مدیریت (نسخه 1.3.2) ==")
_tc = admin_service.get_test_config()
check("تنظیمات تست پیش‌فرض دارد (حجم مگابایتی/مدت ساعتی)",
      _tc.duration_hours >= 1 and _tc.volume_bytes == 500 * 1024 * 1024)
admin_service.update_test_config("duration_hours", 5)
admin_service.update_test_config("volume_mb", 250)
_tc = admin_service.get_test_config()
check("تغییر مدت به ساعت و حجم به مگابایت از سرویس اعمال شد",
      _tc.duration_hours == 5 and _tc.volume_bytes == 250 * 1024 * 1024)
_bad_h = ""
try:
    admin_service.update_test_config("duration_hours", 0)
except ValueError as e:
    _bad_h = str(e)
check("مدت صفر رد می‌شود", "ساعت" in _bad_h and admin_service.get_test_config().duration_hours == 5)
_upd, _q = _fake_cb("adm:testcfg", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:testcfg", 111))
_cfg_kb = _q.edit_message_text.call_args.kwargs.get("reply_markup")
_cfg_cbs = _markup_cbs(_cfg_kb)
_cfg_text = str(_q.edit_message_text.call_args.args[0])
check("پنل تنظیمات تست مدت/حجم/سرور را نشان می‌دهد",
      "ساعت" in _cfg_text and "مگابایت" in _cfg_text
      and "adm:testcfg_hours" in _cfg_cbs and "adm:testcfg_volume" in _cfg_cbs
      and "adm:testcfgsrvpick" in _cfg_cbs)
_upd, _q = _fake_cb("adm:testcfg_hours", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:testcfg_hours", 111))
_txt_upd = _NS(effective_user=_NS(id=111), message=_NS(text="3", reply_text=_AMock()))
_asyncio.run(_adm_h.handle_text(_txt_upd, _ctx, _ctx.user_data["state"], "3"))
check("مدیر مدت تست را به ساعت از پنل تنظیم کرد",
      admin_service.get_test_config().duration_hours == 3
      and "✅" in str(_txt_upd.message.reply_text.call_args.args[0]))
_upd, _q = _fake_cb("adm:testcfgsrvpick", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:testcfgsrvpick", 111))
_srv_kb = _q.edit_message_text.call_args.kwargs.get("reply_markup")
check("انتخاب سرور تست از لیست سرورها نمایش داده می‌شود",
      f"adm:testcfgsrv:{server_id}" in _markup_cbs(_srv_kb))
_upd, _q = _fake_cb(f"adm:testcfgsrv:{server_id}", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, f"adm:testcfgsrv:{server_id}", 111))
check("سرور تست تنظیم شد", admin_service.get_test_config().server_id == server_id)

admin_service.update_test_config("is_active", True)
admin_service.update_test_config("volume_mb", 100)
_cap = {}
_orig_ens = _usr_h.um.ensure_profile_and_limitation
_orig_cu = _usr_h.um.create_user
def _cap_ens(sid, pname, vol, validity="30d", rate_limit_mb=0):
    _cap["pname"] = pname; _cap["vol"] = vol; _cap["validity"] = validity
    return "vpn-test-prof"
_usr_h.um.ensure_profile_and_limitation = _cap_ens  # type: ignore
_usr_h.um.create_user = lambda *a, **k: a[1]  # type: ignore
with SessionLocal() as db:
    _tu = User(telegram_id=888001, first_name="Tester")
    db.add(_tu); db.commit(); _tu_id = _tu.id
_before = _dt.now(_tz.utc)
_tres = _usr_h._create_test_account_sync(_tu_id)
_after = _dt.now(_tz.utc)
_usr_h.um.ensure_profile_and_limitation = _orig_ens  # type: ignore
_usr_h.um.create_user = _orig_cu  # type: ignore
from datetime import timedelta as _td
check("اکانت تست با مدت/حجم تنظیم‌شده ساخته شد",
      _cap.get("validity") == "3h" and _cap.get("vol") == 100 * 1024 * 1024
      and "test-3h-100mb" in _cap.get("pname", "")
      and _before + _td(hours=3) - _td(seconds=5) <= _tres["expires_at"] <= _after + _td(hours=3, seconds=5))
admin_service.update_test_config("is_active", False)


print("== اتصال اکانت تست به پروفایل MikroTik (نسخه 1.3.3) ==")
admin_service.update_test_config("um_profile_name", "VIPTEST")
check("پروفایل متصل تست از سرویس ذخیره شد",
      admin_service.get_test_config().um_profile_name == "VIPTEST")
admin_service.update_test_config("um_profile_name", "-")
check("با «-» اتصال پروفایل تست حذف می‌شود",
      admin_service.get_test_config().um_profile_name is None)
admin_service.update_test_config("um_profile_name", "TESTPROF")
admin_service.update_test_config("is_active", True)
_cap2 = {}
_orig_list = _usr_h.um.list_um_profiles
_orig_ens2 = _usr_h.um.ensure_profile_and_limitation
_orig_cu2 = _usr_h.um.create_user
_usr_h.um.list_um_profiles = lambda sid: ["TESTPROF", "FREE1"]  # type: ignore
def _cap_ens2(*a, **k):
    _cap2["ensured"] = True
    return "should-not-be-used"
def _cap_create2(*a, **k):
    _cap2["args"] = a
    return a[1]
_usr_h.um.ensure_profile_and_limitation = _cap_ens2  # type: ignore
_usr_h.um.create_user = _cap_create2  # type: ignore
with SessionLocal() as db:
    _tu2 = User(telegram_id=888002, first_name="Tester2")
    db.add(_tu2); db.commit(); _tu2_id = _tu2.id
_tres2 = _usr_h._create_test_account_sync(_tu2_id)
check("تست با پروفایل انتخابی مدیر ساخته شد (بدون ساخت پروفایل خودکار)",
      len(_cap2.get("args") or ()) >= 5 and _cap2["args"][3] == "TESTPROF"
      and _cap2["args"][4] == 1 and not _cap2.get("ensured"))
_usr_h.um.list_um_profiles = lambda sid: ["OTHER"]  # type: ignore
_missing_prof = ""
with SessionLocal() as db:
    _tu3 = User(telegram_id=888003, first_name="Tester3")
    db.add(_tu3); db.commit(); _tu3_id = _tu3.id
try:
    _usr_h._create_test_account_sync(_tu3_id)
except ValueError as e:
    _missing_prof = str(e)
_usr_h.um.list_um_profiles = _orig_list  # type: ignore
_usr_h.um.ensure_profile_and_limitation = _orig_ens2  # type: ignore
_usr_h.um.create_user = _orig_cu2  # type: ignore
check("پروفایل ناموجود تست خطای واضح می‌دهد", "یافت نشد" in _missing_prof)
_upd, _q = _fake_cb("adm:testcfgprofiles", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_orig_list2 = _adm_h.um.list_um_profiles
_adm_h.um.list_um_profiles = lambda sid: ["TESTPROF", "FREE1"]  # type: ignore
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:testcfgprofiles", 111))
_pick_kb = _q.edit_message_text.call_args.kwargs.get("reply_markup")
check("انتخاب پروفایل تست از لیست پروفایل‌های سرور نمایش داده می‌شود",
      "adm:testcfgprofset:TESTPROF" in _markup_cbs(_pick_kb))
_upd, _q = _fake_cb("adm:testcfgprofset:TESTPROF", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:testcfgprofset:TESTPROF", 111))
_adm_h.um.list_um_profiles = _orig_list2  # type: ignore
check("مدیر پروفایل تست را از لیست انتخاب کرد",
      admin_service.get_test_config().um_profile_name == "TESTPROF"
      and "TESTPROF" in str(_q.edit_message_text.call_args.args[0]))
_upd, _q = _fake_cb("adm:testcfgprofmanual", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:testcfgprofmanual", 111))
_txt_upd = _NS(effective_user=_NS(id=111), message=_NS(text="MANUALPROF", reply_text=_AMock()))
_asyncio.run(_adm_h.handle_text(_txt_upd, _ctx, _ctx.user_data["state"], "MANUALPROF"))
check("نام پروفایل تست به‌صورت دستی هم قابل تنظیم است",
      admin_service.get_test_config().um_profile_name == "MANUALPROF")
admin_service.update_test_config("um_profile_name", "-")
admin_service.update_test_config("is_active", False)


print("== بازگرداندن دکمه تست رایگان در منوی اصلی (نسخه 1.3.4) ==")
from app.models import BotButton as _BB
with SessionLocal() as db:
    db.query(_BB).filter_by(action="test").delete()
    db.commit()
_kb_test = _common.build_main_keyboard(1002)
check("دکمه اکانت تست در منوی کاربر نمایش داده می‌شود",
      "test" in _markup_cbs(_kb_test))
with SessionLocal() as db:
    _row = db.query(_BB).filter_by(action="test").first()
    check("دکمه تست در دیتابیس بازسازی شد",
          _row is not None and _row.is_active and _row.role_scope == "all")


print("== نمایش قطعی دکمه تست برای کاربر خریدار (نسخه 1.3.5) ==")
admin_service.update_test_config("is_active", True)
with SessionLocal() as db:
    _trow = db.query(_BB).filter_by(action="test").first()
    _trow.is_active = False  # حتی با غیرفعال بودن ردیف دکمه در دیتابیس
    db.commit()
_kb_buy = _common.build_main_keyboard(1002)  # کاربر خریدار قدیمی
check("کاربر خریدار وقتی تست فعال است دکمه تست را می‌بیند",
      "test" in _markup_cbs(_kb_buy))
admin_service.update_test_config("is_active", False)
_kb_off = _common.build_main_keyboard(1002)
check("وقتی تست از پنل غیرفعال است دکمه اجباری اضافه نمی‌شود",
      "test" not in _markup_cbs(_kb_off))
with SessionLocal() as db:
    _trow = db.query(_BB).filter_by(action="test").first()
    _trow.is_active = True
    db.commit()


print("== حذف دکمه تعلیق/تغییر لوکیشن از اکانت کاربر (نسخه 1.3.6) ==")
_upd, _q = _fake_cb(f"acc:{_r_bound['account_id']}", tg=3004)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, f"acc:{_r_bound['account_id']}", 3004))
_acc_kb = _q.edit_message_text.call_args.kwargs.get("reply_markup")
_acc_cbs = _markup_cbs(_acc_kb)
check("دکمه‌های تعلیق و تغییر لوکیشن در صفحه اکانت کاربر نیستند",
      not any(c.startswith(("accsusp:", "accres:", "accloc:")) for c in _acc_cbs)
      and any(c.startswith("accfg:") for c in _acc_cbs)
      and any(c.startswith("renewacc:") for c in _acc_cbs))

print("== پشتیبان فروش اختصاصی هر کاربر + محدودسازی مدیران (نسخه 1.3.7) ==")
from app.models import PaymentReceipt as _PaymentReceipt
with SessionLocal() as db:
    _akbar_admin = Admin(telegram_id=2001, full_name="اکبر",
                         permissions=["users", "tickets", "receipts", "orders", "reports"],
                         is_super=False, is_active=True)
    _mostafa_admin = Admin(telegram_id=2002, full_name="مصطفی",
                           permissions=["users", "tickets", "receipts", "orders", "reports"],
                           is_super=False, is_active=True)
    db.add_all([_akbar_admin, _mostafa_admin]); db.flush()
    _akbar_id, _mostafa_id = _akbar_admin.id, _mostafa_admin.id
    db.add(User(telegram_id=2001, first_name="اکبر", username="akbar_vpn"))
    db.add(User(telegram_id=2002, first_name="مصطفی", username="mostafa_vpn"))
    _b_akbar = User(telegram_id=4101, first_name="خریداراکبر", username="buyer_akbar")
    _b_mostafa = User(telegram_id=4102, first_name="خریدارمصطفی", username="buyer_mostafa")
    db.add_all([_b_akbar, _b_mostafa]); db.commit()
    _buyer_akbar_id, _buyer_mostafa_id = _b_akbar.id, _b_mostafa.id

_ob_akbar = orders.create_order(_buyer_akbar_id, product_id, "card",
                                server_id=server_id, idempotency_key="support-akbar-1")
orders.mark_paid(_ob_akbar.id, paid_by=2001)
_ob_mostafa = orders.create_order(_buyer_mostafa_id, product_id, "card",
                                  server_id=server_id, idempotency_key="support-mostafa-1")
orders.mark_paid(_ob_mostafa.id, paid_by=2002)
with SessionLocal() as db:
    _ord_a = db.get(Order, _ob_akbar.id)
    _ord_m = db.get(Order, _ob_mostafa.id)
    _u_a = db.get(User, _buyer_akbar_id)
    _u_m = db.get(User, _buyer_mostafa_id)
    check("مدیر فروش روی سفارش و کاربر ثبت شد (اکبر/مصطفی)",
          _ord_a.support_admin_id == _akbar_id and _u_a.support_admin_id == _akbar_id
          and _ord_m.support_admin_id == _mostafa_id and _u_m.support_admin_id == _mostafa_id)

_sup_a = admin_service.get_support_contact(_buyer_akbar_id)
check("پشتیبان فروش کاربر اکبر همان اکبر است",
      _sup_a and _sup_a["display_name"] == "اکبر"
      and _sup_a["username"] == "akbar_vpn" and _sup_a["url"] == "https://t.me/akbar_vpn")
_check_scope = _adm_h._support_scope_id(2001) == _akbar_id and _adm_h._support_scope_id(111) is None
check("محدوده مدیر عادی خودش است و مدیر اصلی همه را می‌بیند", _check_scope)
_akbar_users = {u["id"] for u in admin_service.list_users(1, 50, _akbar_id)["items"]}
_mostafa_users = {u["id"] for u in admin_service.list_users(1, 50, _mostafa_id)["items"]}
check("هر مدیر فقط کاربران خودش را در لیست می‌بیند",
      _buyer_akbar_id in _akbar_users and _buyer_mostafa_id not in _akbar_users
      and _buyer_mostafa_id in _mostafa_users and _buyer_akbar_id not in _mostafa_users)
check("جستجوی مدیر عادی فقط کاربر خودش را برمی‌گرداند",
      any(u["id"] == _buyer_akbar_id for u in admin_service.search_users("buyer_akbar", support_admin_id=_akbar_id))
      and not admin_service.search_users("buyer_mostafa", support_admin_id=_akbar_id))
check("جزئیات کاربر مدیر دیگر برای مدیر عادی بسته است",
      admin_service.get_user_card(_buyer_mostafa_id, _akbar_id) is None
      and admin_service.get_user_card(_buyer_akbar_id, _akbar_id) is not None)
_akbar_orders = {o["id"] for o in admin_service.list_orders(support_admin_id=_akbar_id)}
check("فهرست سفارش مدیر عادی فقط سفارش کاربران خودش است",
      _ob_akbar.id in _akbar_orders and _ob_mostafa.id not in _akbar_orders)

_tk_akbar = admin_service.create_ticket(_buyer_akbar_id, "مشکل اکانت اکبر", "متن")
_tk_mostafa = admin_service.create_ticket(_buyer_mostafa_id, "مشکل اکانت مصطفی", "متن")
check("تیکت جدید خودکار به پشتیبان فروش همان کاربر تخصیص داده می‌شود",
      _tk_akbar["assigned_admin_id"] == _akbar_id
      and _tk_mostafa["assigned_admin_id"] == _mostafa_id)
check("اعلان تیکت فقط برای پشتیبان فروش همان کاربر است",
      admin_service.ticket_recipient_tg_ids(_tk_akbar["id"]) == [2001]
      and admin_service.ticket_recipient_tg_ids(_tk_mostafa["id"]) == [2002])
_akbar_tickets = {t["id"] for t in admin_service.list_open_tickets(support_admin_id=_akbar_id)}
check("مدیر عادی فقط تیکت‌های خودش را می‌بیند",
      _tk_akbar["id"] in _akbar_tickets and _tk_mostafa["id"] not in _akbar_tickets
      and admin_service.get_ticket(_tk_mostafa["id"], _akbar_id) is None)

_upd, _q = _fake_cb("support", tg=4101)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, "support", 4101))
_sup_text = str(_q.edit_message_text.call_args.args[0])
_sup_urls = [b.url for row in _q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
check("در بخش پشتیبانی کاربر، آیدی پشتیبان فروش خودش نمایش داده می‌شود",
      "اکبر" in _sup_text and "@akbar_vpn" in _sup_text
      and "https://t.me/akbar_vpn" in _sup_urls)
_upd, _q = _fake_cb(f"myticket:{_tk_akbar['id']}", tg=4101)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, f"myticket:{_tk_akbar['id']}", 4101))
check("داخل تیکت دکمه ارجاع به مدیر اصلی هست",
      f"ticket_escalate:{_tk_akbar['id']}" in _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"]))

_esc = admin_service.escalate_ticket(_tk_akbar["id"], _buyer_akbar_id)
check("با ارجاع کاربر، تیکت به مدیر اصلی می‌رسد",
      _esc["escalated"] and admin_service.ticket_recipient_tg_ids(_tk_akbar["id"]) == [111])
check("بعد از ارجاع، تیکت از فهرست مدیر فروش خارج و برای مدیر اصلی می‌ماند",
      _tk_akbar["id"] not in {t["id"] for t in admin_service.list_open_tickets(support_admin_id=_akbar_id)}
      and _tk_akbar["id"] in {t["id"] for t in admin_service.list_open_tickets()})

_upd, _q = _fake_cb(f"adm:ticket:{_tk_mostafa['id']}", tg=2001)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, f"adm:ticket:{_tk_mostafa['id']}", 2001))
check("مدیر عادی نمی‌تواند تیکت کاربر مدیر دیگر را باز کند",
      "متعلق به شما نیست" in str(_q.edit_message_text.call_args.args[0]))
_upd, _q = _fake_cb("adm:users", tg=2001)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:users", 2001))
_users_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
check("پنل مدیریت اکبر فقط کاربر اکبر را در لیست نشان می‌دهد",
      f"adm:user:{_buyer_akbar_id}" in _users_cbs
      and f"adm:user:{_buyer_mostafa_id}" not in _users_cbs)

# فروش با تأیید رسید توسط مدیر: همان مدیر پشتیبان کاربر می‌شود.
with SessionLocal() as db:
    _receipt_user = User(telegram_id=4103, first_name="خریداررسید", username="buyer_receipt")
    db.add(_receipt_user); db.flush(); _receipt_user_id = _receipt_user.id
    db.commit()
_receipt_order = orders.create_wallet_charge_order(_receipt_user_id, 50000)
with SessionLocal() as db:
    db.add(_PaymentReceipt(order_id=_receipt_order.id, user_id=_receipt_user_id,
                           photo_file_id="PHOTO-RECEIPT", status="pending"))
    db.commit()
    _receipt_id = db.query(_PaymentReceipt).filter_by(order_id=_receipt_order.id).first().id
_upd, _q = _fake_cb(f"receipt:{_receipt_id}:a", tg=2001)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h._review_receipt(_upd, _ctx, _receipt_id, "a", 2001))
with SessionLocal() as db:
    _ru = db.get(User, _receipt_user_id)
    _ro = db.get(Order, _receipt_order.id)
    _rp = db.get(_PaymentReceipt, _receipt_id)
    check("تأیید رسید توسط اکبر، او را پشتیبان فروش کاربر می‌کند",
          _ru.support_admin_id == _akbar_id and _ro.support_admin_id == _akbar_id
          and _rp.status == "approved" and _rp.reviewed_by == _akbar_id)

# کاربر قدیمی: پشتیبان از روی آخرین رسید تأییدشده شناخته می‌شود.
with SessionLocal() as db:
    _old_user = User(telegram_id=4104, first_name="کاربرقدیمی", username="old_buyer")
    db.add(_old_user); db.flush(); _old_user_id = _old_user.id
    db.commit()
_old_order = orders.create_wallet_charge_order(_old_user_id, 40000)
orders.mark_paid(_old_order.id)
with SessionLocal() as db:
    db.add(_PaymentReceipt(order_id=_old_order.id, user_id=_old_user_id,
                           photo_file_id="PHOTO-OLD", status="approved",
                           reviewed_by=_mostafa_id))
    db.commit()
_old_contact = admin_service.get_support_contact(_old_user_id)
check("پشتیبان کاربر قدیمی از رسید تأییدشده قبلی بازیابی می‌شود",
      _old_contact and _old_contact["telegram_id"] == 2002)

print("== انتخاب/ساخت خودکار پروفایل محصول جدید از روی مدت/حجم (نسخه 1.3.144) ==")
def _send_adm_text(_ctx, _text):
    _upd_t = _NS(effective_user=_NS(id=111),
                 message=_NS(text=_text, reply_text=_AMock()))
    _asyncio.run(_adm_h.handle_text(_upd_t, _ctx, _ctx.user_data.get("state") or {}, _text))
    return _upd_t


def _fill_prod_new(_ctx, _duration, _volume):
    _upd0, _q0 = _fake_cb("adm:prodnew", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd0, _ctx, "adm:prodnew", 111))
    _last = None
    for _val in (str(_duration), str(_volume)):
        _last = _send_adm_text(_ctx, _val)
    return _last


def _prod_by_name(_pname):
    return next((p for p in admin_service.list_products() if p.name == _pname), None)


_fake_detailed144 = [
    {"name": "VIP30", "validity": "30d", "validity_seconds": 30 * 86400,
     "starts_when": "first auth", "transfer_limit": 5 * 1024**3,
     "limitations": [{"name": "VIP30", "transfer_limit": 5 * 1024**3,
                      "rate_rx": "", "rate_tx": ""}]},
    {"name": "OTHER", "validity": "30d", "validity_seconds": 30 * 86400,
     "starts_when": "first auth", "transfer_limit": 100 * 1024**3,
     "limitations": [{"name": "OTHER", "transfer_limit": 100 * 1024**3,
                      "rate_rx": "", "rate_tx": ""}]},
]
_ens144 = []


def _fake_ensure144(_sid, _name, _vol, _validity="30d"):
    _ens144.append((_sid, _name, _vol, _validity))
    return _name


_orig_ld144 = _adm_h.um.list_um_profiles_detailed
_orig_ex144 = _adm_h.um.ensure_profile_exact
_orig_lp144 = _adm_h.um.list_um_profiles
_adm_h.um.list_um_profiles_detailed = lambda _sid: list(_fake_detailed144)  # type: ignore
_adm_h.um.ensure_profile_exact = _fake_ensure144  # type: ignore
_adm_h.um.list_um_profiles = lambda _sid: ["VIP30", "OTHER"]  # type: ignore
_rates144 = []
_orig_rates144 = _adm_h.um.ensure_profile_rates
_adm_h.um.ensure_profile_rates = lambda _sid, _n, *a, **k: (_rates144.append((_sid, _n)), {"profile": _n, "limitations": [_n], "changed": []})[1]  # type: ignore
try:
    _ctx_p1 = _NS(user_data={}, bot=_AMock())
    _last_p1 = _fill_prod_new(_ctx_p1, 1, 5)
    _ctx_p2 = _NS(user_data={}, bot=_AMock())
    _fill_prod_new(_ctx_p2, 2, 7)
    _ctx_p3 = _NS(user_data={}, bot=_AMock())
    _fill_prod_new(_ctx_p3, 3, 9)
finally:
    _adm_h.um.list_um_profiles_detailed = _orig_ld144  # type: ignore
    _adm_h.um.ensure_profile_exact = _orig_ex144  # type: ignore
    _adm_h.um.list_um_profiles = _orig_lp144  # type: ignore
    _adm_h.um.ensure_profile_rates = _orig_rates144  # type: ignore
_prod_listed = _prod_by_name("1 ماه - 5 گیگ")
check("بعد از حجم، پروفایل هم‌مدت/هم‌حجم موجود خودکار انتخاب می‌شود (بدون پرسیدن از مدیر)",
      _prod_listed is not None and _prod_listed.um_profile_name == "VIP30"
      and _prod_listed.price == 550000
      and not _ctx_p1.user_data.get("state")
      and any(c[1] == "VIP30" for c in _rates144)
      and "از لیست انتخاب کنید" not in str(_last_p1.message.reply_text.call_args.args[0]))
_prod_manual = _prod_by_name("2 ماه - 7 گیگ")
check("اگر پروفایل هم‌مشخصات در لیست نبود، توکنی ساخته و به محصول وصل می‌شود",
      _prod_manual is not None and _prod_manual.um_profile_name == "60d-7g"
      and any(c[1] == "60d-7g" and c[2] == 7 * 1024**3 and c[3] == "60d" for c in _ens144))
_prod_auto = _prod_by_name("3 ماه - 9 گیگ")
check("ساخت خودکار ربات محصول بدون پروفایل اختصاصی می‌سازد",
      _prod_auto is not None and _prod_auto.um_profile_name == "90d-9g")
for _pn in ("1 ماه - 5 گیگ", "2 ماه - 7 گیگ", "3 ماه - 9 گیگ"):
    _pp = _prod_by_name(_pn)
    if _pp:
        admin_service.delete_product(_pp.id)


print("== اکانت تست رایگان است و شماره کارت نمایش نمی‌دهد (نسخه 1.3.9) ==")
def _outgoing_texts(_q, *_bots):
    _parts = []
    _calls = list(_q.edit_message_text.call_args_list)
    for _b in ([getattr(_q, "bot", None)] + list(_bots)):
        if _b is not None:
            _calls += (list(_b.send_message.call_args_list)
                       + list(_b.send_document.call_args_list))
    for _call in _calls:
        for _v in list(_call.args) + list(_call.kwargs.values()):
            if isinstance(_v, bytes):
                _parts.append(_v.decode("utf-8", errors="ignore"))
            elif isinstance(_v, str):
                _parts.append(_v)
    return "\n".join(_parts)


admin_service.set_setting("card_number", "6037-SENTINEL-CARD")
admin_service.set_setting("card_holder", "SENTINEL-HOLDER")
admin_service.set_setting("card_note", "SENTINEL-NOTE")
admin_service.update_test_config("server_id", server_id)
admin_service.update_test_config("um_profile_name", "-")
admin_service.update_test_config("max_per_user", 1)
admin_service.update_test_config("is_active", True)
_orig_t_ens = _usr_h.um.ensure_profile_and_limitation
_orig_t_cu = _usr_h.um.create_user
_usr_h.um.ensure_profile_and_limitation = lambda *a, **k: "vpn-test-prof"  # type: ignore
_usr_h.um.create_user = lambda *a, **k: a[1]  # type: ignore
with SessionLocal() as db:
    db.add(User(telegram_id=888010, first_name="TesterFree"))
    db.add(User(telegram_id=888011, first_name="TesterInactive"))
    db.commit()
_upd, _q = _fake_cb("test", tg=888010)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, "test", 888010))
_free_out = _outgoing_texts(_q, _ctx.bot)
check("اکانت تست با پیام رایگان/بدون پرداخت و بدون شماره کارت تحویل داده می‌شود",
      "اکانت تست رایگان فعال شد (بدون پرداخت)" in _free_out
      and "SENTINEL-CARD" not in _free_out and "SENTINEL-HOLDER" not in _free_out
      and "SENTINEL-NOTE" not in _free_out and "شماره کارت" not in _free_out)
_upd, _q = _fake_cb("test", tg=888010)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, "test", 888010))
_used_out = _outgoing_texts(_q, _ctx.bot)
check("خطای استفاده مجدد از تست هم شماره کارت نمایش نمی‌دهد",
      "قبلاً از اکانت تست استفاده کرده‌اید" in _used_out
      and "نیازی به پرداخت نیست" in _used_out and "SENTINEL-CARD" not in _used_out)
admin_service.update_test_config("is_active", False)
_upd, _q = _fake_cb("test", tg=888011)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, "test", 888011))
_inactive_out = _outgoing_texts(_q, _ctx.bot)
check("خطای غیرفعال بودن تست هم شماره کارت نمایش نمی‌دهد",
      "اکانت تست در حال حاضر غیرفعال است" in _inactive_out
      and "SENTINEL-CARD" not in _inactive_out and "شماره کارت" not in _inactive_out)
# مدیر اصلی (111) از محدودیت تست معاف است: سقف ۱ بار و غیرفعال بودن تست برای
# کاربران عادی نباید جلوی ساخت تست خودش را بگیرد.
with SessionLocal() as db:
    _super_test_u = db.query(User).filter_by(telegram_id=111).first()
    if not _super_test_u:
        _super_test_u = User(telegram_id=111, first_name="MainAdmin")
        db.add(_super_test_u)
        db.commit()
    _super_test_uid = _super_test_u.id
    _super_test_before = db.query(UserAccount).filter(
        UserAccount.user_id == _super_test_uid, UserAccount.is_test.is_(True)).count()
_super_test_outs = []
for _i in range(2):
    _upd, _q = _fake_cb("test", tg=111)
    _ctx = _NS(user_data={}, bot=_AMock())
    _asyncio.run(_usr_h.handle_callback(_upd, _ctx, "test", 111))
    _super_test_outs.append(_outgoing_texts(_q, _ctx.bot))
with SessionLocal() as db:
    _super_test_after = db.query(UserAccount).filter(
        UserAccount.user_id == _super_test_uid, UserAccount.is_test.is_(True)).count()
check("ادمین اصلی بدون سقف دفعات اکانت تست می‌گیرد (دو بار پشت سر هم با سقف ۱)",
      all("اکانت تست رایگان فعال شد" in _o for _o in _super_test_outs)
      and _super_test_after == _super_test_before + 2)
with SessionLocal() as db:
    _tbtn = db.query(_BB).filter_by(action="test").first()
    _tbtn_was_active = bool(_tbtn and _tbtn.is_active)
    if _tbtn:
        _tbtn.is_active = False
        db.commit()
_kb_super_test = _common.build_main_keyboard(111)
_kb_normal_off = _common.build_main_keyboard(888011)
check("با غیرفعال بودن تست برای کاربران، دکمه تست فقط برای ادمین اصلی می‌ماند",
      "test" in _markup_cbs(_kb_super_test) and "test" not in _markup_cbs(_kb_normal_off))
with SessionLocal() as db:
    _tbtn = db.query(_BB).filter_by(action="test").first()
    if _tbtn:
        _tbtn.is_active = _tbtn_was_active
    db.query(UserAccount).filter(
        UserAccount.user_id == _super_test_uid, UserAccount.is_test.is_(True)).delete()
    db.commit()
_usr_h.um.ensure_profile_and_limitation = _orig_t_ens  # type: ignore
_usr_h.um.create_user = _orig_t_cu  # type: ignore
admin_service.set_setting("card_number", settings.card_number)
admin_service.set_setting("card_holder", settings.card_holder)
admin_service.set_setting("card_note", settings.card_note)

print("== ارسال کانفیگ تست با context.bot ــ سازگار با PTB 22 (نسخه 1.3.10) ==")
with open(os.path.join(os.path.dirname(__file__), "..", "app", "bot", "user_handlers.py"),
          encoding="utf-8") as _f:
    _uh_src = _f.read()
check("دیگر هیچ استفاده‌ای از callback_query.bot/q.bot در هندلر کاربر نیست",
      "callback_query.bot" not in _uh_src and "await q.bot" not in _uh_src)
admin_service.update_test_config("server_id", server_id)
admin_service.update_test_config("um_profile_name", "-")
admin_service.update_test_config("max_per_user", 2)
admin_service.update_test_config("is_active", True)
_orig_d_ens = _usr_h.um.ensure_profile_and_limitation
_orig_d_cu = _usr_h.um.create_user
_usr_h.um.ensure_profile_and_limitation = lambda *a, **k: "vpn-test-prof"  # type: ignore
_usr_h.um.create_user = lambda *a, **k: a[1]  # type: ignore
with SessionLocal() as db:
    db.add(User(telegram_id=888012, first_name="TesterCfg"))
    db.add(User(telegram_id=888013, first_name="TesterCfgFail"))
    db.commit()
# الف) بدون .bot روی callback_query (مثل PTB 22 واقعی): رمز + فایل کانفیگ باید برسد
_upd, _q = _fake_cb("test", tg=888012)
del _q.bot
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, "test", 888012))
_doc = _ctx.bot.send_document.call_args
_doc_bytes = _doc.kwargs.get("document") or b""
check("اکانت تست بدون callback_query.bot هم کانفیگ .ovpn می‌فرستد",
      _ctx.bot.send_message.await_count >= 1
      and _ctx.bot.send_document.await_count == 1
      and str(_doc.kwargs.get("filename", "")).endswith(".ovpn")
      and b"<auth-user-pass>" in _doc_bytes)
# ب) اگر ارسال فایل خطا بدهد، متن کانفیگ جایگزین می‌رسد و خطای عمومی رخ نمی‌دهد
_upd, _q = _fake_cb("test", tg=888013)
del _q.bot
_ctx = _NS(user_data={}, bot=_AMock())
_ctx.bot.send_document = _AMock(side_effect=Exception("boom"))
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, "test", 888013))
_msgs = [c.kwargs.get("text", "") for c in _ctx.bot.send_message.call_args_list]
check("با خطای ارسال فایل، متن کانفیگ تست به‌جای فایل برای کاربر فرستاده می‌شود",
      _ctx.bot.send_document.await_count == 1 and len(_msgs) >= 2
      and any("<auth-user-pass>" in _m for _m in _msgs))
# ج) صفحه معرفی دوستان هم بدون .bot کار می‌کند
_upd, _q = _fake_cb("referral", tg=888012)
del _q.bot
_ctx = _NS(user_data={}, bot=_AMock())
_ctx.bot.get_me = _AMock(return_value=_NS(username="TestBot"))
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, "referral", 888012))
check("صفحه معرفی دوستان بدون callback_query.bot لینک دعوت می‌سازد",
      "https://t.me/TestBot?start=ref_888012" in str(_q.edit_message_text.call_args.args[0]))
admin_service.update_test_config("is_active", False)
_usr_h.um.ensure_profile_and_limitation = _orig_d_ens  # type: ignore
_usr_h.um.create_user = _orig_d_cu  # type: ignore

print("== تحویل کانفیگ + یوزر/پسورد جدا به‌محض تأیید مدیر و در تست (نسخه 1.3.11) ==")
with open(os.path.join(os.path.dirname(__file__), "..", "app", "bot", "admin_handlers.py"),
          encoding="utf-8") as _f:
    _ah_src = _f.read()
check("هر دو هندلر (کاربر و مدیر) از تحویل مشترک deliver_account استفاده می‌کنند",
      "deliver_account" in _uh_src and "deliver_account" in _ah_src)
_da_res = {"username": "vpndeliver1", "password": "DelivPw9", "server_id": server_id,
           "server_name": "DE-1", "host": "127.0.0.1", "ovpn_port": 1194,
           "ovpn_proto": "tcp", "expires_at": _dt.now(_tz.utc)}
_da_bot = _AMock()
_da_sent = _asyncio.run(_common.deliver_account(_da_bot, 4242, _da_res, intro_text="INTRO-TEXT"))
_da_doc = _da_bot.send_document.call_args
check("deliver_account پیام تأیید + یوزر/پسورد جدا + فایل کانفیگ می‌فرستد",
      _da_sent == {"intro": True, "credentials": True, "document": True, "fallback_text": False}
      and _da_bot.send_message.await_count == 2
      and _da_bot.send_document.await_count == 1
      and _da_doc.kwargs.get("filename") == "vpndeliver1.ovpn"
      and b"<auth-user-pass>" in (_da_doc.kwargs.get("document") or b"")
      and b"vpndeliver1" in (_da_doc.kwargs.get("document") or b""))
_da_bot2 = _AMock()
_da_bot2.send_document = _AMock(side_effect=Exception("boom-doc"))
_da_sent2 = _asyncio.run(_common.deliver_account(_da_bot2, 4242, _da_res, intro_text="INTRO-TEXT"))
_da_msgs2 = [c.kwargs.get("text", "") for c in _da_bot2.send_message.call_args_list]
check("با خطای فایل، deliver_account متن کانفیگ را جایگزین می‌فرستد و بقیه ارسال‌ها انجام می‌شود",
      not _da_sent2["document"] and _da_sent2["credentials"] and _da_sent2["fallback_text"]
      and any("<auth-user-pass>" in _m and "vpndeliver1" in _m for _m in _da_msgs2))
# تأیید رسید کارت‌به‌کارت: به‌محض تأیید مدیر هر سه پیام برای کاربر می‌رود
with SessionLocal() as db:
    db.add(User(telegram_id=888015, first_name="BuyerApprove"))
    db.commit()
_da_uid = None
with SessionLocal() as db:
    _da_uid = db.query(User).filter_by(telegram_id=888015).first().id
_da_order = orders.create_order(_da_uid, product_id, "card", idempotency_key="v1311-approve")
with SessionLocal() as db:
    _da_rcpt = _PR(order_id=_da_order.id, user_id=_da_uid, photo_file_id="PH111", status="pending")
    db.add(_da_rcpt); db.commit(); _da_rcpt_id = _da_rcpt.id
_orig_da_prov = _adm_h.provision_order
_adm_h.provision_order = lambda oid: {  # type: ignore
    "username": "vpnapprove1", "password": "ApprPw123", "server_id": server_id,
    "server_name": "DE-1", "host": "127.0.0.1", "ovpn_port": 1194, "ovpn_proto": "tcp",
    "expires_at": _dt.now(_tz.utc), "volume_limit_bytes": 0, "concurrent_limit": 3}
_upd, _q = _fake_cb("receipt:0:a", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h._review_receipt(_upd, _ctx, _da_rcpt_id, "a", 111))
_da_texts = [(c.kwargs.get("text") or "", c.kwargs.get("parse_mode"))
             for c in _ctx.bot.send_message.call_args_list]
_da_doc2 = _ctx.bot.send_document.call_args
check("به‌محض تأیید مدیر، پیام تأیید + یوزر/پسورد جدا + کانفیگ برای کاربر ارسال می‌شود",
      any("پرداخت شما تایید شد" in t for t, _pm in _da_texts)
      and any(pm == "HTML" and "<code>vpnapprove1</code>" in t and "<code>ApprPw123</code>" in t
              for t, pm in _da_texts)
      and _ctx.bot.send_document.await_count == 1
      and _da_doc2.kwargs.get("filename") == "vpnapprove1.ovpn"
      and b"vpnapprove1" in (_da_doc2.kwargs.get("document") or b""))
# با خطای ارسال فایل در لحظه تأیید: رسید تأیید می‌شود و یوزر/پسورد + متن کانفیگ می‌رسد
_da_order2 = orders.create_order(_da_uid, product_id, "card", idempotency_key="v1311-approve2")
with SessionLocal() as db:
    _da_rcpt2 = _PR(order_id=_da_order2.id, user_id=_da_uid, photo_file_id="PH112", status="pending")
    db.add(_da_rcpt2); db.commit(); _da_rcpt2_id = _da_rcpt2.id
_upd, _q = _fake_cb("receipt:0:a", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_ctx.bot.send_document = _AMock(side_effect=Exception("boom-doc2"))
_asyncio.run(_adm_h._review_receipt(_upd, _ctx, _da_rcpt2_id, "a", 111))
_adm_h.provision_order = _orig_da_prov  # type: ignore
_da_texts2 = [(c.kwargs.get("text") or "", c.kwargs.get("parse_mode"))
              for c in _ctx.bot.send_message.call_args_list]
with SessionLocal() as db:
    _da_status = db.get(_PR, _da_rcpt2_id).status
check("خطای فایل هنگام تأیید، تأیید رسید و ارسال یوزر/پسورد را خراب نمی‌کند (متن کانفیگ جایگزین می‌رسد)",
      _da_status == "approved"
      and any(pm == "HTML" and "<code>vpnapprove1</code>" in t for t, pm in _da_texts2)
      and any("<auth-user-pass>" in t and "متن کانفیگ شما" in t for t, _pm in _da_texts2))

print("== نمایش مصرف (دانلود/آپلود/مجموع + باقی‌مانده) در صفحه اول کاربر (نسخه 1.3.12) ==")
_GIB = 1024 ** 3
_mp_now = _dt.now(_tz.utc)
with SessionLocal() as db:
    db.add(User(telegram_id=888020, first_name="MainPage"))
    db.commit()
    _mp_uid = db.query(User).filter_by(telegram_id=888020).first().id
    db.add_all([
        UserAccount(user_id=_mp_uid, username="vpnmain1", password_encrypted="x",
                    server_id=server_id, status="active",
                    expires_at=_mp_now + _td(days=2, hours=3, minutes=30),
                    volume_limit_bytes=10 * _GIB, download_used_bytes=_GIB,
                    upload_used_bytes=_GIB // 2, volume_used_bytes=_GIB + _GIB // 2),
        UserAccount(user_id=_mp_uid, username="vpnmaintest", password_encrypted="x",
                    server_id=server_id, status="active", expires_at=None,
                    volume_limit_bytes=0, download_used_bytes=0,
                    upload_used_bytes=0, volume_used_bytes=0, is_test=True),
        UserAccount(user_id=_mp_uid, username="vpnold1", password_encrypted="x",
                    server_id=server_id, status="expired",
                    expires_at=_mp_now - _td(days=1),
                    volume_limit_bytes=5 * _GIB, download_used_bytes=5 * _GIB,
                    upload_used_bytes=0, volume_used_bytes=5 * _GIB),
        UserAccount(user_id=_mp_uid, username="vpndisabled1", password_encrypted="x",
                    server_id=server_id, status="disabled",
                    volume_limit_bytes=0, download_used_bytes=_GIB,
                    upload_used_bytes=_GIB, volume_used_bytes=2 * _GIB),
    ])
    db.commit()
_mp_sum = _common.user_accounts_summary(888020)
check("صفحه اول: دانلود و آپلود جدا + مجموع دستی + حجم و مدت باقی‌مانده هر اکانت",
      "وضعیت مصرف اکانت‌های شما" in _mp_sum
      and "👤 vpnmain1 — فعال" in _mp_sum
      and "⬇️ دانلود: 1.0 GB" in _mp_sum and "⬆️ آپلود: 512.0 MB" in _mp_sum
      and "📊 مجموع (دانلود+آپلود): 1.5 GB از 10.0 GB" in _mp_sum
      and "📦 حجم باقی‌مانده: 8.5 GB" in _mp_sum
      and "⏳ مدت باقی‌مانده: 2 روز و 3 ساعت" in _mp_sum)
check("اکانت تست نامحدود در خلاصه صفحه اول درست نمایش داده می‌شود",
      "vpnmaintest (تست)" in _mp_sum and "⬇️ دانلود: 0 B" in _mp_sum
      and "(حجم نامحدود)" in _mp_sum and "⏳ مدت باقی‌مانده: نامحدود" in _mp_sum)
check("اکانت منقضی‌شده مدت باقی‌مانده صفر دارد و اکانت disabled نمایش داده نمی‌شود",
      "vpnold1" in _mp_sum and "منقضی شده (0 روز)" in _mp_sum
      and "📦 حجم باقی‌مانده: 0 B" in _mp_sum and "vpndisabled1" not in _mp_sum)
_upd, _q = _fake_cb("main", tg=888020)
_asyncio.run(_usr_h.show_main(_upd, 888020))
_mp_main = str(_q.edit_message_text.call_args.args[0])
check("صفحه اول ربات (show_main) خلاصه مصرف همه اکانت‌ها را نشان می‌دهد",
      "وضعیت مصرف اکانت‌های شما" in _mp_main and "vpnmain1" in _mp_main
      and "مجموع (دانلود+آپلود): 1.5 GB" in _mp_main and "vpnmaintest (تست)" in _mp_main)
# همگام‌سازی مصرف: دانلود/آپلود جدا از MikroTik ذخیره و جمع زده می‌شوند (آخر اجرا شود؛ روی همه اکانت‌های فعال دیگر اثر نمی‌گذارد)
from app.scheduler import jobs as _jobs
with SessionLocal() as db:
    db.add(User(telegram_id=888021, first_name="SyncDlUl"))
    db.commit()
    _sy_uid = db.query(User).filter_by(telegram_id=888021).first().id
    _sy_acc = UserAccount(user_id=_sy_uid, username="vpnsync1", password_encrypted="x",
                          server_id=server_id, status="active",
                          volume_limit_bytes=0, download_used_bytes=0,
                          upload_used_bytes=0, volume_used_bytes=0)
    db.add(_sy_acc); db.commit(); _sy_id = _sy_acc.id
_orig_stats = _jobs.um.get_user_stats
_orig_all_stats = _jobs.um.get_all_user_stats
_jobs.um.get_all_user_stats = lambda sid: (  # type: ignore
    {"vpnsync1": {"total-download": str(2 * _GIB), "total-upload": str(_GIB)}})
_jobs.sync_usage_job()
_jobs.um.get_all_user_stats = _orig_all_stats  # type: ignore
_jobs.um.get_user_stats = _orig_stats  # type: ignore
with SessionLocal() as db:
    _sy_row = db.get(UserAccount, _sy_id)
    check("sync مصرف دانلود و آپلود را جدا ذخیره می‌کند و مجموع = دانلود+آپلود است",
          _sy_row.download_used_bytes == 2 * _GIB and _sy_row.upload_used_bytes == _GIB
          and _sy_row.volume_used_bytes == 3 * _GIB)

print("== دیده‌شدن کاربران ایمپورت‌شده از MikroTik در جستجوی مدیر (نسخه 1.3.13) ==")
_orig_fetch = um.fetch_existing_users
um.fetch_existing_users = lambda sid: ([{"username": "vpnimported9", "disabled": False, "shared_users": 2},
                                        {"username": 445566, "disabled": True, "shared_users": 1}], [])  # type: ignore
_iu_imp = provisioning.import_server_users(server_id, 111)
um.fetch_existing_users = _orig_fetch  # type: ignore
with SessionLocal() as db:
    _iu_acc = db.query(UserAccount).filter_by(username="vpnimported9").first()
    _iu_id = _iu_acc.id if _iu_acc else None
    _iu_numeric = db.query(UserAccount).filter_by(username="445566").first()
check("اکانت ایمپورت‌شده بدون مالک در جستجوی اکانت‌های ایمپورت‌شده پیدا می‌شود",
      _iu_imp["imported"] == 2 and _iu_acc is not None and _iu_acc.user_id is None
      and any(a["id"] == _iu_id for a in admin_service.search_unclaimed_accounts("imported9"))
      and any(a["username"] == "445566" and a["status"] == "disabled"
              for a in admin_service.search_unclaimed_accounts("445566")))
check("اکانت بدون مالک در جستجوی کاربران تلگرام نیست و اکانت دارای مالک در ایمپورت‌ها نمی‌آید",
      admin_service.search_users("vpnimported9") == []
      and admin_service.search_unclaimed_accounts("vpnmain1") == [])
_iu_card = admin_service.get_account_card(_iu_id)
check("کارت اکانت ایمپورت‌شده بدون مالک باز می‌شود (مسیر ساخت کد Claim)",
      _iu_card is not None and _iu_card["user_id"] is None
      and _iu_card["username"] == "vpnimported9")


def _iu_search_reply(tg, text):
    _u, _q = _fake_cb("adm:usersearch", tg=tg)
    _c = _NS(user_data={}, bot=_AMock())
    _asyncio.run(_adm_h.handle_text(_u, _c, {"kind": "adm_search_user"}, text))
    _kb = _u.message.reply_text.call_args.kwargs.get("reply_markup")
    _btns = [b for row in _kb.inline_keyboard for b in row] if _kb else []
    return _btns


_iu_btns = _iu_search_reply(111, "vpnimported9")
check("در جستجوی مدیر اصلی، اکانت ایمپورت‌شده با دکمه ورود به اکانت نمایش داده می‌شود",
      any(b.callback_data == f"adm:acc:{_iu_id}" and "ایمپورت MikroTik" in b.text
          and "vpnimported9" in b.text for b in _iu_btns))
_iu_btns_mgr = _iu_search_reply(2001, "vpnimported9")
check("مدیر عادی (دارای پشتیبان فروش) اکانت‌های ایمپورت‌شده بدون مالک را در جستجو نمی‌بیند",
      all(b.callback_data != f"adm:acc:{_iu_id}" for b in _iu_btns_mgr))

print("== جستجوی اکانت قبلی توسط کاربر تازه‌وارد + قفل کانفیگ تا ۲ تمدید + مصرف در پنل مدیر (نسخه 1.3.14) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888030, first_name="Newcomer"))
    db.commit()
    _nc_uid = db.query(User).filter_by(telegram_id=888030).first().id
    _nc_acc1 = UserAccount(user_id=None, username="vpnfound1", password_encrypted="",
                           server_id=server_id, status="active", is_imported=True,
                           expires_at=_dt.now(_tz.utc) + _td(days=2, hours=3, minutes=30),
                           volume_limit_bytes=10 * 1024 ** 3,
                           download_used_bytes=1024 ** 3,
                           upload_used_bytes=512 * 1024 ** 2,
                           volume_used_bytes=1024 ** 3 + 512 * 1024 ** 2)
    _nc_acc2 = UserAccount(user_id=None, username="vpnfound2", password_encrypted="",
                           server_id=server_id, status="active", is_imported=True,
                           volume_limit_bytes=0)
    db.add_all([_nc_acc1, _nc_acc2]); db.commit()
    _nc_id1, _nc_id2 = _nc_acc1.id, _nc_acc2.id
# ب) کاربر تازه‌وارد با بخشی از نام کاربری اکانت قبلی‌اش را جستجو می‌کند
_upd, _q = _fake_cb("claim", tg=888030)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_text(_upd, _ctx, {"kind": "claim_username"}, "vpnfound"))
_nc_kb = _upd.message.reply_text.call_args.kwargs.get("reply_markup")
_nc_cbs = _markup_cbs(_nc_kb)
check("کاربر تازه‌وارد اکانت قبلی‌اش را با جستجو پیدا می‌کند",
      f"claimpick:{_nc_id1}" in _nc_cbs and f"claimpick:{_nc_id2}" in _nc_cbs)
# پ) انتخاب اکانت آن را ثبت می‌کند؛ ثبت دوباره توسط دیگری ممکن نیست
_upd, _q = _fake_cb(f"claimpick:{_nc_id1}", tg=888030)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, f"claimpick:{_nc_id1}", 888030))
_nc_claim_txt = str(_q.edit_message_text.call_args.args[0])
_nc_again = ""
try:
    provisioning.claim_unclaimed_account(_nc_uid, _nc_id1)
except ValueError as e:
    _nc_again = str(e)
with SessionLocal() as db:
    _nc_row = db.get(UserAccount, _nc_id1)
    check("اکانت با جستجو ثبت شد (بدون کانفیگ/رمز تا ۲ تمدید) و ثبت مجدد آن رد می‌شود",
          "به حساب شما ثبت شد" in _nc_claim_txt and "۲ تمدید" in _nc_claim_txt
          and _nc_row.user_id == _nc_uid and _nc_row.is_imported and "ثبت شده" in _nc_again)
# ت) جزئیات اکانت قفل‌شده: دکمه کانفیگ نیست، دکمه تمدید هست + یادداشت قفل
_upd, _q = _fake_cb(f"acc:{_nc_id1}", tg=888030)
_asyncio.run(_usr_h._show_account_detail(_upd, 888030, _nc_id1))
_nc_detail = str(_q.edit_message_text.call_args.args[0])
_nc_dcbs = _markup_cbs(_q.edit_message_text.call_args.kwargs.get("reply_markup"))
check("اکانت قفل‌شده در جزئیات: بدون دکمه کانفیگ، فقط تمدید + توضیح قفل",
      "کانفیگ و رمز عبور پس از تمدید دوم" in _nc_detail
      and f"renewacc:{_nc_id1}" in _nc_dcbs and f"accfg:{_nc_id1}" not in _nc_dcbs)
# ث) حتی با زدن مستقیم کانفیگ هم چیزی فرستاده نمی‌شود
_upd, _q = _fake_cb(f"accfg:{_nc_id1}", tg=888030)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, f"accfg:{_nc_id1}", 888030))
check("دریافت کانفیگ اکانت قفل‌شده مسدود است و هیچ فایلی ارسال نمی‌شود",
      "پس از تمدید دوم" in str(_q.edit_message_text.call_args.args[0])
      and _ctx.bot.send_document.await_count == 0)
# ج) مصرف دانلود/آپلود در کارت کاربر و صفحه اکانتِ پنل مدیریت هم نمایش داده می‌شود
_upd, _q = _fake_cb(f"adm:user:{_nc_uid}")
_asyncio.run(_adm_h._show_user_card(_upd, 111, _nc_uid))
_nc_ucard = str(_q.edit_message_text.call_args.args[0])
_upd2, _q2 = _fake_cb(f"adm:acc:{_nc_id1}")
_asyncio.run(_adm_h._show_account_admin(_upd2, 111, _nc_id1))
_nc_acard = str(_q2.edit_message_text.call_args.args[0])
check("پنل مدیریت: مصرف دانلود/آپلود/مجموع و باقی‌مانده در کارت کاربر و صفحه اکانت نمایش داده می‌شود",
      all(s in _nc_ucard for s in ("⬇️ دانلود: 1.0 GB", "⬆️ آپلود: 512.0 MB",
                                   "📊 مجموع: 1.5 GB از 10.0 GB", "📦 باقی‌مانده حجم: 8.5 GB",
                                   "⏳ مدت باقی‌مانده: 2 روز و 3 ساعت"))
      and "⬇️ دانلود: 1.0 GB" in _nc_acard and "⬆️ آپلود: 512.0 MB" in _nc_acard
      and "حجم باقی‌مانده: 8.5 GB" in _nc_acard)
# د) تحویل با قفل: deliver_account فقط پیام تأیید می‌فرستد
_nc_bot = _AMock()
_nc_sent = _asyncio.run(_common.deliver_account(
    _nc_bot, 888030, {"username": "vpnfound1", "password": "Whatever1", "server_id": server_id,
                      "host": "127.0.0.1", "ovpn_port": 1194, "ovpn_proto": "tcp"},
    intro_text="INTRO-ONLY", with_credentials=False))
check("با قفل تحویل، فقط پیام تأیید می‌رود (نه یوزر/پسورد، نه کانفیگ)",
      _nc_sent["intro"] and not _nc_sent["credentials"] and not _nc_sent["document"]
      and _nc_bot.send_message.await_count == 1 and _nc_bot.send_document.await_count == 0)
# هـ) تمدید اول: شمارنده ۱ می‌شود و هنوز قفل است و رمز دست نخورده
_nc_pw_calls = []
_orig_nc_renew = um.renew_user
_orig_nc_setpw = um.set_user_password
_orig_nc_ens = um.ensure_profile_and_limitation
_orig_nc_getpw = um.get_user_password
um.renew_user = lambda *a, **k: None  # type: ignore
um.set_user_password = lambda sid, uname, pw: _nc_pw_calls.append((uname, pw))  # type: ignore
um.get_user_password = lambda sid, uname: "FoundOldPw1"  # type: ignore
um.ensure_profile_and_limitation = lambda *a, **k: "vpn-profile"  # type: ignore
_nc_o1 = orders.create_order(_nc_uid, product_id, "wallet", server_id=server_id,
                             account_id=_nc_id1, idempotency_key="v114-renew1")
orders.mark_paid(_nc_o1.id)
_nc_r1 = provisioning.provision_order(_nc_o1.id)
with SessionLocal() as db:
    _nc_after1 = db.get(UserAccount, _nc_id1)
    check("تمدید اول اکانت ایمپورت‌شده: شمارنده ۱، هنوز قفل، رمز فعلی از سرور خوانده و ذخیره شد (عوض نشد)",
          _nc_r1["renewals_count"] == 1 and _common.credentials_locked(_nc_r1)
          and _nc_after1.renewals_count == 1
          and decrypt(_nc_after1.password_encrypted) == "FoundOldPw1"
          and _nc_pw_calls == [])
# و) تمدید دوم: قفل باز می‌شود و کانفیگ/رمز با همان رمز فعلی (خوانده‌شده از سرور) تحویل‌پذیر است
_nc_o2 = orders.create_order(_nc_uid, product_id, "wallet", server_id=server_id,
                             account_id=_nc_id1, idempotency_key="v114-renew2")
orders.mark_paid(_nc_o2.id)
_nc_r2 = provisioning.provision_order(_nc_o2.id)
um.renew_user = _orig_nc_renew  # type: ignore
um.set_user_password = _orig_nc_setpw  # type: ignore
um.get_user_password = _orig_nc_getpw  # type: ignore
um.ensure_profile_and_limitation = _orig_nc_ens  # type: ignore
with SessionLocal() as db:
    _nc_after2 = db.get(UserAccount, _nc_id1)
    check("تمدید دوم: رمز کاربر عوض نشد (روی سرور ست نشد)، قفل باز شد و یوزر/پسورد+کانفیگ با همان رمز فعلی قابل تحویل است",
          _nc_r2["renewals_count"] == 2 and not _common.credentials_locked(_nc_r2)
          and _nc_r2["password"] == "FoundOldPw1"
          and decrypt(_nc_after2.password_encrypted) == "FoundOldPw1"
          and _nc_pw_calls == [] and _nc_r2.get("usage_zeroed"))
_upd, _q = _fake_cb(f"acc:{_nc_id1}", tg=888030)
_asyncio.run(_usr_h._show_account_detail(_upd, 888030, _nc_id1))
check("بعد از ۲ تمدید دکمه دریافت کانفیگ در جزئیات اکانت ظاهر می‌شود",
      f"accfg:{_nc_id1}" in _markup_cbs(_q.edit_message_text.call_args.kwargs.get("reply_markup")))

print("== قفل کانفیگ برای هر اکانت پیدا‌شده با جستجو در ربات (نسخه 1.3.15) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888031, first_name="OldOwner"))
    db.add(User(telegram_id=888032, first_name="Searcher"))
    db.commit()
    _sc_a_uid = db.query(User).filter_by(telegram_id=888031).first().id
    _sc_b_uid = db.query(User).filter_by(telegram_id=888032).first().id
    _sc_acc = UserAccount(user_id=_sc_a_uid, username="vpnclaimed1",
                          password_encrypted=encrypt("OldPw12345"),
                          server_id=server_id, status="active",
                          expires_at=_dt.now(_tz.utc) + _td(days=2, hours=3, minutes=30),
                          volume_limit_bytes=10 * 1024 ** 3,
                          download_used_bytes=1024 ** 3,
                          upload_used_bytes=512 * 1024 ** 2,
                          volume_used_bytes=1024 ** 3 + 512 * 1024 ** 2)
    db.add(_sc_acc); db.commit(); _sc_id = _sc_acc.id
# الف) کاربر جستجوکننده اکانتِ مالک دیگر را پیدا می‌کند؛ مالک فعلی اکانت خودش را در جستجو نمی‌بیند
_upd, _q = _fake_cb("claim", tg=888032)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_text(_upd, _ctx, {"kind": "claim_username"}, "vpnclaimed"))
_sc_cbs = _markup_cbs(_upd.message.reply_text.call_args.kwargs.get("reply_markup"))
check("هر اکانت پیدا‌شده با جستجو (حتی دارای مالک دیگر) قابل انتخاب است، اکانت خود کاربر نه",
      f"claimpick:{_sc_id}" in _sc_cbs
      and any(r["account_id"] == _sc_id
              for r in admin_service.search_accounts_for_claim("vpnclaimed", 888032))
      and admin_service.search_accounts_for_claim("vpnclaimed", 888031) == [])
# ب) ثبت با جستجو: مالک عوض می‌شود، قفل فعال، رمز ذخیره‌شده دست‌نخورده
_upd, _q = _fake_cb(f"claimpick:{_sc_id}", tg=888032)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, f"claimpick:{_sc_id}", 888032))
with SessionLocal() as db:
    _sc_row = db.get(UserAccount, _sc_id)
    _sc_card = admin_service.get_account_card(_sc_id)
    check("اکانت با جستجو به کاربر جدید ثبت و کانفیگ/رمز تا ۲ تمدید قفل شد",
          _sc_row.user_id == _sc_b_uid and _sc_row.search_claimed
          and _sc_row.renewals_count == 0
          and decrypt(_sc_row.password_encrypted) == "OldPw12345"
          and _common.credentials_locked(_sc_card))
# پ) جزئیات + دریافت مستقیم کانفیگ برای کاربر جدید مسدود است (با اینکه رمز در DB هست)
_upd, _q = _fake_cb(f"acc:{_sc_id}", tg=888032)
_asyncio.run(_usr_h._show_account_detail(_upd, 888032, _sc_id))
_sc_dcbs = _markup_cbs(_q.edit_message_text.call_args.kwargs.get("reply_markup"))
_upd, _q = _fake_cb(f"accfg:{_sc_id}", tg=888032)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx, f"accfg:{_sc_id}", 888032))
check("کاربر جدید نه دکمه کانفیگ می‌بیند نه با زدن مستقیم فایل می‌گیرد (فقط تمدید)",
      f"accfg:{_sc_id}" not in _sc_dcbs and f"renewacc:{_sc_id}" in _sc_dcbs
      and "پس از تمدید دوم" in str(_q.edit_message_text.call_args.args[0])
      and _ctx.bot.send_document.await_count == 0)
# ت) تمدید اول: هنوز قفل، رمز عوض نشده؛ تمدید دوم: قفل باز
_sc_pw_calls = []
_orig_sc_renew = um.renew_user
_orig_sc_setpw = um.set_user_password
_orig_sc_ens = um.ensure_profile_and_limitation
um.renew_user = lambda *a, **k: None  # type: ignore
um.set_user_password = lambda sid, uname, pw: _sc_pw_calls.append((uname, pw))  # type: ignore
um.ensure_profile_and_limitation = lambda *a, **k: "vpn-profile"  # type: ignore
_sc_o1 = orders.create_order(_sc_b_uid, product_id, "wallet", server_id=server_id,
                             account_id=_sc_id, idempotency_key="v115-renew1")
orders.mark_paid(_sc_o1.id)
_sc_r1 = provisioning.provision_order(_sc_o1.id)
_sc_o2 = orders.create_order(_sc_b_uid, product_id, "wallet", server_id=server_id,
                             account_id=_sc_id, idempotency_key="v115-renew2")
orders.mark_paid(_sc_o2.id)
_sc_r2 = provisioning.provision_order(_sc_o2.id)
um.renew_user = _orig_sc_renew  # type: ignore
um.set_user_password = _orig_sc_setpw  # type: ignore
um.ensure_profile_and_limitation = _orig_sc_ens  # type: ignore
with SessionLocal() as db:
    _sc_after = db.get(UserAccount, _sc_id)
    check("تا تمدید دوم قفل است؛ بعد از آن کانفیگ/رمز تحویل داده می‌شود (رمز قبلی سالم)",
          _sc_r1["renewals_count"] == 1 and _common.credentials_locked(_sc_r1)
          and _sc_r2["renewals_count"] == 2 and not _common.credentials_locked(_sc_r2)
          and decrypt(_sc_after.password_encrypted) == "OldPw12345" and _sc_pw_calls == [])
_upd, _q = _fake_cb(f"acc:{_sc_id}", tg=888032)
_asyncio.run(_usr_h._show_account_detail(_upd, 888032, _sc_id))
check("بعد از ۲ تمدید، دکمه کانفیگ اکانت پیدا‌شده با جستجو ظاهر می‌شود",
      f"accfg:{_sc_id}" in _markup_cbs(_q.edit_message_text.call_args.kwargs.get("reply_markup"))
      and admin_service.search_accounts_for_claim("vpnclaimed", 888032) == [])

print("== تاریخ هجری شمسی در همه نمایش‌های ربات (نسخه 1.3.16) ==")
check("تبدیل میلادی به هجری شمسی برای تاریخ‌های معلوم درست است",
      _common.gregorian_to_jalali(2024, 3, 20) == (1403, 1, 1)
      and _common.gregorian_to_jalali(2025, 3, 21) == (1404, 1, 1)
      and _common.gregorian_to_jalali(2026, 3, 21) == (1405, 1, 1)
      and _common.gregorian_to_jalali(2026, 12, 25) == (1405, 10, 4)
      and _common.gregorian_to_jalali(2024, 2, 29) == (1402, 12, 10)
      and _common.gregorian_to_jalali(2000, 1, 1) == (1378, 10, 11))
_jdt = _dt(2026, 12, 25, 8, 30, 15, tzinfo=_tz.utc)
check("fmt_dt تاریخ را شمسی و ساعت را به وقت ایران با ثانیه نشان می‌دهد",
      _common.fmt_dt(_jdt) == "1405/10/04 12:00:15"
      and _common.fmt_dt(_jdt, False) == "1405/10/04 12:00:15"
      and _common.fmt_dt(_jdt, False, with_seconds=False) == "1405/10/04 12:00"
      and _common.fmt_dt(_jdt, True) == "1405/10/04"
      and _common.fmt_dt(None) == "—")
check("متن تاریخ امروز شمسی با نام ماه و ساعت ایران ساخته می‌شود",
      _common.jalali_today_text(_dt(2026, 12, 25, tzinfo=_tz.utc))
      == "4 دی 1405، ساعت 03:30:00 (به وقت ایران)"
      and _common.jalali_today_text(_dt(2026, 3, 21, tzinfo=_tz.utc))
      == "1 فروردین 1405، ساعت 03:30:00 (به وقت ایران)")
_upd, _q = _fake_cb("main", tg=888020)
_asyncio.run(_usr_h.show_main(_upd, 888020))
_jmain = str(_q.edit_message_text.call_args.args[0])
check("پایین صفحه اول ربات تاریخ امروز شمسی درج شده است",
      "📅 تاریخ امروز:" in _jmain
      and _jmain.index("📅 تاریخ امروز:") > _jmain.index("وضعیت مصرف اکانت‌های شما")
      and any(_mn in _jmain for _mn in
              ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
               "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")))
check("تاریخ‌های خروجی Excel (گزارش‌ها) هم شمسی و به وقت ایران‌اند",
      export_svc._fmt_dt(_jdt) == "1405/10/04 12:00:15" and export_svc._fmt_dt(None) == "")
with open(os.path.join(os.path.dirname(__file__), "..", "app", "scheduler", "jobs.py"),
          encoding="utf-8") as _f:
    _jobs_src = _f.read()
check("یادآوری انقضای سرویس تاریخ را شمسی نشان می‌دهد",
      "_fmt_dt_jalali(expires_at)" in _jobs_src and "expires_at.strftime" not in _jobs_src)

print("== نمایش درست مصرف صفر (0 از سقف، نه نامحدود) (نسخه 1.3.17) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888040, first_name="ZeroUsed"))
    db.commit()
    _zu_uid = db.query(User).filter_by(telegram_id=888040).first().id
    _zu_acc = UserAccount(user_id=_zu_uid, username="vpdzero1", password_encrypted="x",
                          server_id=server_id, status="active",
                          expires_at=_dt.now(_tz.utc) + _td(days=30),
                          volume_limit_bytes=30 * 1024 ** 3, volume_used_bytes=0,
                          download_used_bytes=0, upload_used_bytes=0)
    db.add(_zu_acc); db.commit(); _zu_id = _zu_acc.id
_upd, _q = _fake_cb(f"acc:{_zu_id}", tg=888040)
_asyncio.run(_usr_h._show_account_detail(_upd, 888040, _zu_id))
_zu_detail = str(_q.edit_message_text.call_args.args[0])
check("جزئیات اکانت کاربر: مصرف صفر «0 B از 30.0 GB» است نه نامحدود",
      "مجموع (دانلود+آپلود): 0 B از 30.0 GB" in _zu_detail and "مصرف: نامحدود" not in _zu_detail)
_zu_admin = _adm_h._acc_admin_text(admin_service.get_account_card(_zu_id))
check("صفحه اکانت مدیر: مصرف صفر «0 B از 30.0 GB» است نه نامحدود",
      "مصرف: 0 B از 30.0 GB" in _zu_admin and "مصرف: نامحدود" not in _zu_admin)

print("== دکمه «🏠 شروع مجدد» در پایین صفحه اول کاربران (نسخه 1.3.18) ==")
_kb_main_nav = _common.build_main_keyboard(1002)
_main_cbs = _markup_cbs(_kb_main_nav)
_main_labels = [b.text for row in _kb_main_nav.inline_keyboard for b in row]
check("صفحه اول کاربر دکمه «🏠 شروع مجدد» (main) را دقیقاً یک‌بار در آخرین ردیف دارد",
      _main_cbs.count("main") == 1 and "🏠 شروع مجدد" in _main_labels
      and _kb_main_nav.inline_keyboard[-1][0].callback_data == "main"
      and _kb_main_nav.inline_keyboard[-1][0].text == "🏠 شروع مجدد")
_upd, _q = _fake_cb("main", tg=888020)
_asyncio.run(_usr_h.show_main(_upd, 888020))
_main_show_kb = _q.edit_message_text.call_args.kwargs.get("reply_markup")
check("دکمه شروع مجدد در کیبورد صفحه اولِ نمایش‌داده‌شده (show_main) هم هست",
      _markup_cbs(_main_show_kb).count("main") == 1)
with SessionLocal() as db:
    db.add(_BB(parent="main", label="🏠 شروع مجدد", action="main",
               role_scope="all", sort=99, is_active=True))
    db.commit()
_kb_main_dup = _common.build_main_keyboard(1002)
check("اگر دکمه main در منوی پویا باشد، دکمه شروع مجدد دوباره اضافه نمی‌شود",
      _markup_cbs(_kb_main_dup).count("main") == 1)
with SessionLocal() as db:
    db.query(_BB).filter_by(action="main").delete()
    db.commit()

print("== ساعت به وقت ایران کنار تاریخ، تا ثانیه (نسخه 1.3.19) ==")
check("تبدیل به وقت ایران مرز نیمه‌شب را درست جابه‌جا می‌کند (UTC 21:30 = ایران 01:00 فردا)",
      _common.fmt_dt(_dt(2026, 12, 25, 21, 30, tzinfo=_tz.utc)) == "1405/10/05 01:00:00"
      and _common.jalali_today_text(_dt(2026, 12, 25, 21, 30, tzinfo=_tz.utc))
      == "5 دی 1405، ساعت 01:00:00 (به وقت ایران)")
check("datetime بدون تایم‌زون مثل UTC ذخیره‌شده تفسیر و به وقت ایران نمایش داده می‌شود",
      _common.fmt_dt(_dt(2026, 12, 25, 8, 30, 15)) == "1405/10/04 12:00:15")
_upd, _q = _fake_cb("main", tg=888020)
_asyncio.run(_usr_h.show_main(_upd, 888020))
_now_main = str(_q.edit_message_text.call_args.args[0])
check("پایین صفحه اول کنار تاریخ، ساعت ایران با ثانیه درج شده است",
      bool(_re.search(r"ساعت \d\d:\d\d:\d\d \(به وقت ایران\)", _now_main)))

print("== جزئیات کامل اکانت کاربر هنگام انتخاب اکانت (نسخه 1.3.20) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888050, first_name="DetailFull"))
    db.commit()
    _df_uid = db.query(User).filter_by(telegram_id=888050).first().id
    _df_exp = _dt.now(_tz.utc) + _td(days=30)
    _df_acc = UserAccount(user_id=_df_uid, username="vpndetail1", password_encrypted="x",
                          server_id=server_id, status="active",
                          created_at=_dt(2026, 12, 20, 8, 30, 15, tzinfo=_tz.utc),
                          expires_at=_df_exp,
                          volume_limit_bytes=30 * _GIB, volume_used_bytes=3 * _GIB,
                          download_used_bytes=2 * _GIB, upload_used_bytes=_GIB)
    db.add(_df_acc); db.commit(); _df_id = _df_acc.id
_upd, _q = _fake_cb(f"acc:{_df_id}", tg=888050)
_asyncio.run(_usr_h._show_account_detail(_upd, 888050, _df_id))
_df_detail = str(_q.edit_message_text.call_args.args[0])
check("جزئیات اکانت: شروع و انقضا با تاریخ شمسی و ساعت ایران نمایش داده می‌شود",
      "📅 شروع: 1405/09/29 12:00:15" in _df_detail
      and f"📅 انقضا: {_common.fmt_dt(_df_exp)}" in _df_detail)
check("جزئیات اکانت: دانلود، آپلود، مجموع، حجم باقی‌مانده و مدت باقی‌مانده نمایش داده می‌شود",
      "⬇️ دانلود: 2.0 GB" in _df_detail and "⬆️ آپلود: 1.0 GB" in _df_detail
      and "📊 مجموع (دانلود+آپلود): 3.0 GB از 30.0 GB" in _df_detail
      and "📦 حجم باقی‌مانده: 27.0 GB" in _df_detail
      and "⏳ مدت باقی‌مانده:" in _df_detail)
_df_admin = _adm_h._acc_admin_text(admin_service.get_account_card(_df_id))
check("صفحه اکانت مدیر هم تاریخ شروع را نشان می‌دهد",
      "📅 شروع: 1405/09/29 12:00:15" in _df_admin)
with SessionLocal() as db:
    _unlim_id = db.query(UserAccount).filter_by(username="vpnmaintest").first().id
_upd, _q = _fake_cb(f"acc:{_unlim_id}", tg=888020)
_asyncio.run(_usr_h._show_account_detail(_upd, 888020, _unlim_id))
_unlim_detail = str(_q.edit_message_text.call_args.args[0])
check("اکانت نامحدود در جزئیات: مجموع «حجم نامحدود» و باقی‌مانده «نامحدود» است",
      "(حجم نامحدود)" in _unlim_detail and "📦 حجم باقی‌مانده: نامحدود" in _unlim_detail)

print("== اصلاح shared-users اکانت‌های قبلی روی MikroTik (نسخه 1.3.21) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888060, first_name="RepairConc"))
    db.commit()
    _rc_uid = db.query(User).filter_by(telegram_id=888060).first().id
    db.add_all([
        UserAccount(user_id=_rc_uid, username="vpnrepair1", password_encrypted="x",
                    server_id=server_id, status="active", concurrent_limit=3),
        UserAccount(user_id=_rc_uid, username="vpnrepair2", password_encrypted="x",
                    server_id=server_id, status="active", concurrent_limit=3),
        UserAccount(user_id=_rc_uid, username="vpnrepair3", password_encrypted="x",
                    server_id=server_id, status="active", concurrent_limit=0),
    ])
    db.commit()
    _rc3_id = db.query(UserAccount).filter_by(username="vpnrepair3").first().id
_rc_set_calls = []
_orig_fetch_rc = provisioning.um.fetch_existing_users
_orig_set_rc = provisioning.um.set_concurrent_limit
provisioning.um.fetch_existing_users = lambda sid: ([
    {"source": "user-manager", "username": "vpnrepair1", "shared_users": "1"},
    {"source": "user-manager", "username": "vpnrepair2", "shared_users": "3"},
    {"source": "user-manager", "username": "vpnrepair3", "shared_users": "1"},
], [])
provisioning.um.set_concurrent_limit = (
    lambda sid, uname, n: _rc_set_calls.append((sid, uname, n)))
_rc_result = provisioning.repair_concurrent_limits()
provisioning.um.fetch_existing_users = _orig_fetch_rc
provisioning.um.set_concurrent_limit = _orig_set_rc
check("اصلاح اکانت قبلی: فقط یوزرهای با shared-users اشتباه روی ۳ ست می‌شوند",
      sorted(_rc_set_calls) == [(server_id, "vpnrepair1", 3), (server_id, "vpnrepair3", 3)]
      and _rc_result["fixed"] == 2)
with SessionLocal() as db:
    check("مقدار نامعتبر concurrent_limit دیتابیس هم به ۳ نرمال می‌شود",
          db.get(UserAccount, _rc3_id).concurrent_limit == 3)
with open(os.path.join(os.path.dirname(__file__), "..", "app", "scheduler", "jobs.py"),
          encoding="utf-8") as _f:
    _jobs_src2 = _f.read()
check("اصلاح اکانت‌های قبلی در سینک روزانه ساعت ۲۴ اجرا می‌شود (نه هنگام استارت)",
      "def repair_concurrent_job" in _jobs_src2
      and 'id="daily_mikrotik_sync"' in _jobs_src2 and "daily_mikrotik_sync_job" in _jobs_src2
      and "next_run_time=_now()" not in _jobs_src2.split("def start_scheduler")[1])

print("== قانون shared-users: ربات‌ساز=3، تست=1، تمدید هر پلن=3 (نسخه 1.3.22) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888061, first_name="SharedRule"))
    db.commit()
    _sr_uid = db.query(User).filter_by(telegram_id=888061).first().id
    db.add_all([
        UserAccount(user_id=_sr_uid, username="vpnskiptest", password_encrypted="x",
                    server_id=server_id, status="active", concurrent_limit=1, is_test=True),
        UserAccount(user_id=_sr_uid, username="vpnskipimp", password_encrypted="x",
                    server_id=server_id, status="active", concurrent_limit=2, is_imported=True),
        UserAccount(user_id=_sr_uid, username="vpnfixbot", password_encrypted="x",
                    server_id=server_id, status="active", concurrent_limit=3),
    ])
    db.commit()
_sr_calls = []
_orig_fetch_sr = provisioning.um.fetch_existing_users
_orig_set_sr = provisioning.um.set_concurrent_limit
provisioning.um.fetch_existing_users = lambda sid: ([
    {"source": "user-manager", "username": "vpnskiptest", "shared_users": "3"},
    {"source": "user-manager", "username": "vpnskipimp", "shared_users": "1"},
    {"source": "user-manager", "username": "vpnfixbot", "shared_users": "1"},
], [])
provisioning.um.set_concurrent_limit = lambda sid, uname, n: _sr_calls.append((sid, uname, n))
provisioning.repair_concurrent_limits()
provisioning.um.fetch_existing_users = _orig_fetch_sr
provisioning.um.set_concurrent_limit = _orig_set_sr
check("اصلاح دوره‌ای فقط ربات‌سازها را ۳ می‌کند؛ تست و ایمپورت‌شده‌ها دست نمی‌خورند",
      _sr_calls == [(server_id, "vpnfixbot", 3)])
_one_prod = admin_service.create_product({
    "name": "پلن یک‌کاربره", "price": 1000, "duration_days": 30, "volume_bytes": 0,
    "concurrent_connections": 1})
with SessionLocal() as db:
    _sr_imp = UserAccount(user_id=_sr_uid, username="vpnrenewimp", password_encrypted="x",
                          server_id=server_id, status="active", concurrent_limit=1,
                          is_imported=True,
                          expires_at=_dt.now(_tz.utc) + _td(days=5))
    db.add(_sr_imp); db.commit(); _sr_imp_id = _sr_imp.id
_sr_renew_args = []
_sr_create_args = []
_orig_ens_sr = provisioning.um.ensure_profile_and_limitation
_orig_ren_sr = provisioning.um.renew_user
_orig_cre_sr = provisioning.um.create_user
provisioning.um.ensure_profile_and_limitation = lambda *a, **k: "PROF1"
provisioning.um.renew_user = lambda *a, **k: _sr_renew_args.append(a)
provisioning.um.create_user = lambda *a, **k: _sr_create_args.append(a) or a[1]
_o_sr_new = orders.create_order(_u4_id, _one_prod.id, "card", server_id=server_id,
                                idempotency_key="v1322-create")
_r_sr_new = provisioning.provision_order(_o_sr_new.id)
_o_sr_ren = orders.create_order(_u4_id, _one_prod.id, "card", server_id=server_id,
                                account_id=_sr_imp_id, idempotency_key="v1322-renew")
provisioning.provision_order(_o_sr_ren.id)
provisioning.um.ensure_profile_and_limitation = _orig_ens_sr
provisioning.um.renew_user = _orig_ren_sr
provisioning.um.create_user = _orig_cre_sr
with SessionLocal() as db:
    _sr_imp_db = db.get(UserAccount, _sr_imp_id)
check("خرید جدید و تمدید اکانت ایمپورت‌شده به هر پلنی shared-users=3 می‌شوند",
      len(_sr_create_args) == 1 and _sr_create_args[0][4] == 3
      and _r_sr_new["concurrent_limit"] == 3
      and len(_sr_renew_args) == 1 and _sr_renew_args[0][3] == 3
      and _sr_imp_db.concurrent_limit == 3)

print("== تمدید پولی اکانت تست: خروج از حالت تست و shared-users=3 (نسخه 1.3.23) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888062, first_name="TestRenew"))
    db.commit()
    _tr_uid = db.query(User).filter_by(telegram_id=888062).first().id
    _tr_acc = UserAccount(user_id=_tr_uid, username="vpntestrenew", password_encrypted="x",
                          server_id=server_id, status="expired", concurrent_limit=1,
                          is_test=True, product_id=None,
                          expires_at=_dt.now(_tz.utc) - _td(days=1))
    db.add(_tr_acc); db.commit(); _tr_id = _tr_acc.id
_tr_renew_args = []
_orig_ens_tr = provisioning.um.ensure_profile_and_limitation
_orig_ren_tr = provisioning.um.renew_user
provisioning.um.ensure_profile_and_limitation = lambda *a, **k: "PROF1"
provisioning.um.renew_user = lambda *a, **k: _tr_renew_args.append(a)
_o_tr = orders.create_order(_u4_id, _one_prod.id, "card", server_id=server_id,
                            account_id=_tr_id, idempotency_key="v1323-test-renew")
provisioning.provision_order(_o_tr.id)
provisioning.um.ensure_profile_and_limitation = _orig_ens_tr
provisioning.um.renew_user = _orig_ren_tr
with SessionLocal() as db:
    _tr_db = db.get(UserAccount, _tr_id)
check("اکانت تستِ تمام‌شده با پلن پولی تمدید شود shared=3 می‌شود و دیگر تست نیست",
      len(_tr_renew_args) == 1 and _tr_renew_args[0][3] == 3
      and _tr_db.concurrent_limit == 3 and _tr_db.is_test is False
      and _tr_db.status == "active")
with SessionLocal() as db:
    _cv_acc = UserAccount(user_id=_tr_uid, username="vpnconverted", password_encrypted="x",
                          server_id=server_id, status="active", concurrent_limit=1,
                          is_test=True, product_id=_one_prod.id)
    db.add(_cv_acc); db.commit(); _cv_id = _cv_acc.id
_cv_calls = []
_orig_fetch_cv = provisioning.um.fetch_existing_users
_orig_set_cv = provisioning.um.set_concurrent_limit
provisioning.um.fetch_existing_users = lambda sid: ([
    {"source": "user-manager", "username": "vpnconverted", "shared_users": "1"}], [])
provisioning.um.set_concurrent_limit = lambda sid, uname, n: _cv_calls.append((sid, uname, n))
provisioning.repair_concurrent_limits()
provisioning.um.fetch_existing_users = _orig_fetch_cv
provisioning.um.set_concurrent_limit = _orig_set_cv
with SessionLocal() as db:
    _cv_db = db.get(UserAccount, _cv_id)
check("تستِ قبلاً با پلن پولی تمدیدشده هم در اصلاح دوره‌ای ۳ می‌شود و تست نمی‌ماند",
      _cv_calls == [(server_id, "vpnconverted", 3)]
      and _cv_db.concurrent_limit == 3 and _cv_db.is_test is False)

print("== مصرف یوزرهای ساخته‌شده در MikroTik (ایمپورت‌شده) درست خوانده شود (نسخه 1.3.24) ==")
class _StatsApi:
    def __call__(self, path, **kw):
        if path == "/user-manager/user/print":
            yield {"name": "30G-0515", "shared-users": "1", ".id": "*42"}
            yield {"name": "vpnbotstat", "shared-users": "3", ".id": "*7"}
        elif path == "/user-manager/user/monitor":
            if kw.get(".id") == "*42":
                yield {"total-download": "4.7GiB", "total-upload": "986.6MiB",
                       "active-sessions": "1"}
            elif kw.get(".id") == "*7":
                yield {"total-download": "2048", "total-upload": "1024"}
            else:
                yield {}
        elif path == "/ppp/secret/print":
            yield {"name": "ppponly1", ".id": "*9"}
        elif path == "/ppp/secret/monitor":
            if kw.get(".id") == "*9":
                yield {"bytes-out": "4096", "bytes-in": "1024", "uptime": "1h"}
            else:
                yield {}
        else:
            yield {}
@_cm
def _stats_get_api(sid):
    yield _StatsApi()
_orig_api_124 = um.get_api
um.get_api = _stats_get_api  # type: ignore
_stats_imp = um.get_user_stats(server_id, "30G-0515")
_stats_ppp = um.get_user_stats(server_id, "ppponly1")
_all_124 = um.get_all_user_stats(server_id)
um.get_api = _orig_api_124  # type: ignore
check("مانیتور UM با .id خوانده می‌شود و مقادیر انسانی GiB/MiB به بایت تبدیل می‌شوند",
      _stats_imp["total-download"] == round(4.7 * 1024 ** 3)
      and _stats_imp["total-upload"] == round(986.6 * 1024 ** 2))
check("یوزر فقط PPP هم آمار سشن می‌گیرد و در آمار گروهی سرور هست",
      _stats_ppp == {"total-download": 4096, "total-upload": 1024, "_session_only": True}
      and _all_124["30G-0515"]["total-download"] == round(4.7 * 1024 ** 3)
      and _all_124["ppponly1"]["_session_only"] is True)
with SessionLocal() as db:
    _imp124 = UserAccount(user_id=None, username="30G-0515", password_encrypted="",
                          server_id=server_id, status="active", concurrent_limit=1,
                          volume_limit_bytes=0, download_used_bytes=0,
                          upload_used_bytes=0, volume_used_bytes=0, is_imported=True)
    _ppp124 = UserAccount(user_id=None, username="ppponly1", password_encrypted="",
                          server_id=server_id, status="active", concurrent_limit=1,
                          volume_limit_bytes=0, download_used_bytes=5 * _GIB,
                          upload_used_bytes=_GIB, volume_used_bytes=6 * _GIB,
                          is_imported=True)
    db.add_all([_imp124, _ppp124]); db.commit()
    _imp124_id, _ppp124_id = _imp124.id, _ppp124.id
_orig_all_124 = _jobs.um.get_all_user_stats
_jobs.um.get_all_user_stats = lambda sid: {  # type: ignore
    "30G-0515": {"total-download": 2 * _GIB, "total-upload": _GIB},
    "ppponly1": {"total-download": 2 * _GIB, "total-upload": 512 * 1024 * 1024,
                 "_session_only": True}}
_jobs.sync_usage_job()
_jobs.um.get_all_user_stats = _orig_all_124  # type: ignore
with SessionLocal() as db:
    _imp124_db = db.get(UserAccount, _imp124_id)
    _ppp124_db = db.get(UserAccount, _ppp124_id)
check("سینک مصرف، یوزر ایمپورت‌شده 30G-0515 را از MikroTik پر می‌کند (نه صفر)",
      _imp124_db.download_used_bytes == 2 * _GIB
      and _imp124_db.upload_used_bytes == _GIB
      and _imp124_db.volume_used_bytes == 3 * _GIB)
check("آمار سشن PPP مقدار ذخیره‌شده قبلی را کمتر نمی‌کند",
      _ppp124_db.download_used_bytes == 5 * _GIB
      and _ppp124_db.upload_used_bytes == _GIB
      and _ppp124_db.volume_used_bytes == 6 * _GIB)
with open(os.path.join(os.path.dirname(__file__), "..", "app", "scheduler", "jobs.py"),
          encoding="utf-8") as _f:
    _jobs_src3 = _f.read()
check("سینک مصرف فقط ساعت ۰۰:۰۰ روزانه اجرا می‌شود (نه هنگام استارت/هر ۱۵ دقیقه)",
      'id="daily_mikrotik_sync"' in _jobs_src3
      and "CronTrigger(hour=0, minute=0" in _jobs_src3
      and 'id="sync"' not in _jobs_src3)

print("== محدودیت حجم یوزرهای MikroTik از روی پروفایلشان خوانده شود (نسخه 1.3.25) ==")
class _LimitApi:
    def __call__(self, path, **kw):
        if path == "/user-manager/limitation/print":
            yield {"name": "30G-lim", "transfer-limit": "30G"}
            yield {"name": "split-lim", "download-limit": "2G", "upload-limit": "1G"}
            yield {"name": "free-lim", "transfer-limit": "0B"}
        elif path == "/user-manager/profile-limitation/print":
            yield {"profile": "30G-prof", "limitation": "30G-lim"}
            yield {"profile": "split-prof", "limitation": "split-lim"}
            yield {"profile": "free-prof", "limitation": "free-lim"}
        elif path == "/user-manager/user-profile/print":
            yield {"user": "30G-0515", "profile": "30G-prof", "state": "running-active"}
            yield {"user": "splituser", "profile": "split-prof", "state": "running-active"}
            yield {"user": "freeuser", "profile": "free-prof", "state": "running-active"}
        else:
            yield {}
@_cm
def _limit_get_api(sid):
    yield _LimitApi()
_orig_api_125 = um.get_api
um.get_api = _limit_get_api  # type: ignore
_vol_limits = um.get_all_volume_limits(server_id)
um.get_api = _orig_api_125  # type: ignore
check("محدودیت حجم از پروفایل خوانده می‌شود (transfer-limit و دانلود+آپلود)",
      _vol_limits == {"30G-0515": 30 * 1024 ** 3, "splituser": 3 * 1024 ** 3,
                      "freeuser": 0})
_orig_fetch_125 = provisioning.um.fetch_existing_users
_orig_limits_125 = provisioning.um.get_all_volume_limits
provisioning.um.fetch_existing_users = lambda sid: ([  # type: ignore
    {"source": "user-manager", "username": "30G-0516", "disabled": False,
     "shared_users": "1"}], [])
provisioning.um.get_all_volume_limits = lambda sid: {"30G-0516": 30 * _GIB}  # type: ignore
_imp125 = provisioning.import_server_users(server_id, 111)
provisioning.um.fetch_existing_users = _orig_fetch_125  # type: ignore
provisioning.um.get_all_volume_limits = _orig_limits_125  # type: ignore
with SessionLocal() as db:
    _imp125_acc = db.query(UserAccount).filter_by(username="30G-0516").first()
check("هنگام Import محدودیت حجم یوزر از پروفایلش ذخیره می‌شود",
      _imp125["imported"] == 1 and _imp125_acc is not None
      and _imp125_acc.volume_limit_bytes == 30 * _GIB)
_orig_stats_125 = _jobs.um.get_all_user_stats
_jobs.um.get_all_user_stats = lambda sid: {}  # type: ignore
_jobs.um.get_all_volume_limits = lambda sid: {"30G-0515": 30 * _GIB}  # type: ignore
_jobs.sync_usage_job()
_jobs.um.get_all_user_stats = _orig_stats_125  # type: ignore
_jobs.um.get_all_volume_limits = _orig_limits_125  # type: ignore
with SessionLocal() as db:
    check("سینک دوره‌ای محدودیت حجم اکانت ایمپورت‌شده موجود را هم از پروفایل پر می‌کند",
          db.get(UserAccount, _imp124_id).volume_limit_bytes == 30 * _GIB)

print("== درخواست تأیید هویت مدیر برای باز کردن قفل کانفیگ (نسخه 1.3.26) ==")
from app.models import IdentityVerificationRequest as _IVR
with SessionLocal() as db:
    db.add(User(telegram_id=888070, first_name="IdvUser", support_admin_id=_akbar_id))
    db.commit()
    _idv_uid = db.query(User).filter_by(telegram_id=888070).first().id
    _idv_acc = UserAccount(user_id=None, username="vpnidv1", password_encrypted="",
                           server_id=server_id, status="active", is_imported=True,
                           volume_limit_bytes=30 * _GIB)
    db.add(_idv_acc); db.commit(); _idv_id = _idv_acc.id
provisioning.claim_unclaimed_account(_idv_uid, _idv_id)
_upd, _q = _fake_cb(f"acc:{_idv_id}", tg=888070)
_asyncio.run(_usr_h._show_account_detail(_upd, 888070, _idv_id))
_idv_kb = _q.edit_message_text.call_args.kwargs.get("reply_markup")
check("اکانت قفل‌شده دکمه «درخواست تأیید هویت» دارد",
      f"idvreq:{_idv_id}" in _markup_cbs(_idv_kb))
_upd, _q = _fake_cb(f"idvreq:{_idv_id}", tg=888070)
_ctx_idv = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx_idv, f"idvreq:{_idv_id}", 888070))
_idv_sent_text = str(_q.edit_message_text.call_args.args[0])
_idv_pend = provisioning.get_pending_identity_request(_idv_id)
_idv_chat_ids = {c.kwargs.get("chat_id") for c in _ctx_idv.bot.send_message.call_args_list}
_idv_has_btn = any(f"adm:idvok:{_idv_pend['id']}" in _markup_cbs(c.kwargs.get("reply_markup"))
                   for c in _ctx_idv.bot.send_message.call_args_list) if _idv_pend else False
check("درخواست برای پشتیبان اکانت و مدیر اصلی ارسال می‌شود (با دکمه تأیید)",
      "برای مدیر ارسال شد" in _idv_sent_text and _idv_pend is not None
      and 2001 in _idv_chat_ids and 111 in _idv_chat_ids and _idv_has_btn)
_upd, _q = _fake_cb(f"idvreq:{_idv_id}", tg=888070)
_ctx_idv2 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx_idv2, f"idvreq:{_idv_id}", 888070))
check("ثبت دوباره درخواست تکراری نمی‌سازد و منتظر بررسی می‌ماند",
      "قبلاً ارسال شده" in str(_q.edit_message_text.call_args.args[0])
      and len([r for r in provisioning.list_pending_identity_requests()
               if r["account_id"] == _idv_id]) == 1)
_idv_perm_err = ""
try:
    provisioning.review_identity_request(_idv_pend["id"], 2002, True)
except PermissionError as e:
    _idv_perm_err = str(e)
check("مدیر نامربوط نمی‌تواند درخواست را تأیید کند",
      "مجاز" in _idv_perm_err
      and provisioning.get_pending_identity_request(_idv_id) is not None)
_idv_pw_calls = []
_orig_spw = provisioning.um.set_user_password
_orig_sgpw = provisioning.um.get_user_password
provisioning.um.set_user_password = lambda sid, uname, pw: _idv_pw_calls.append((sid, uname, pw))  # type: ignore
provisioning.um.get_user_password = lambda *a: None  # type: ignore
_upd, _q = _fake_cb(f"adm:idvok:{_idv_pend['id']}", tg=2001)
_ctx_idv3 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx_idv3, f"adm:idvok:{_idv_pend['id']}", 2001))
provisioning.um.set_user_password = _orig_spw  # type: ignore
provisioning.um.get_user_password = _orig_sgpw  # type: ignore
with SessionLocal() as db:
    _idv_db = db.get(UserAccount, _idv_id)
    _idv_pw_ok = bool(_idv_db.password_encrypted) and decrypt(_idv_db.password_encrypted) == _idv_pw_calls[0][2]
check("تأیید پشتیبان: رمز تازه ست و ذخیره شد، قفل باز شد، درخواست بسته شد",
      len(_idv_pw_calls) == 1 and _idv_pw_calls[0][1] == "vpnidv1" and _idv_pw_ok
      and _idv_db.identity_verified is True
      and not _common.credentials_locked(admin_service.get_account_card(_idv_id))
      and provisioning.get_pending_identity_request(_idv_id) is None)
with SessionLocal() as db:
    db.add(User(telegram_id=888071, first_name="IdvUser2", support_admin_id=_akbar_id))
    db.commit()
    _idv2_uid = db.query(User).filter_by(telegram_id=888071).first().id
    _idv2_acc = UserAccount(user_id=None, username="vpnidv2", password_encrypted="",
                            server_id=server_id, status="active", is_imported=True)
    db.add(_idv2_acc); db.commit(); _idv2_id = _idv2_acc.id
provisioning.claim_unclaimed_account(_idv2_uid, _idv2_id)
_req2, _created2 = provisioning.create_identity_request(_idv2_id, _idv2_uid)
_rev2 = provisioning.review_identity_request(_req2["id"], 111, False)
with SessionLocal() as db:
    _idv2_db = db.get(UserAccount, _idv2_id)
    _req2_db = db.get(_IVR, _req2["id"])
check("رد درخواست توسط مدیر اصلی: قفل با همان ۲ تمدید می‌ماند",
      _created2 and _rev2["status"] == "rejected" and _req2_db.status == "rejected"
      and _idv2_db.identity_verified is False
      and _common.credentials_locked(admin_service.get_account_card(_idv2_id)))

print("== شماره کارت قابل کپی + دکمه کپی شماره کارت (نسخه 1.3.28) ==")
_card_no = _common.card_number_value()
_card_text = _common.card_payment_lines(250000)
check("شماره کارت داخل <code> است تا با ضربه روی خودش کپی شود",
      f"<code>{_card_no}</code>" in _card_text and "برای کپی" in _card_text)
_card_btn = _common.card_copy_button()
_card_btn_ok = (getattr(getattr(_card_btn, "copy_text", None), "text", None) == _card_no
                or getattr(_card_btn, "callback_data", None) == "copycard")
check("دکمه «کپی شماره کارت» واقعی است (copy_text یا fallback کال‌بک)",
      _card_btn.text == "📋 کپی شماره کارت" and _card_btn_ok)
_card_kb = _common.card_copy_keyboard("wallet", 888010)
_card_flat = [b for row in _card_kb.inline_keyboard for b in row]
check("کیبورد پیام پرداخت دکمه کپی شماره کارت و بازگشت دارد",
      any((getattr(getattr(b, "copy_text", None), "text", None) == _card_no
           or getattr(b, "callback_data", None) == "copycard") for b in _card_flat)
      and any(getattr(b, "callback_data", None) == "wallet" for b in _card_flat))
_upd, _q = _fake_cb("copycard", tg=888010)
_ctx_copy = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd, _ctx_copy, "copycard", 888010))
_copy_call = _ctx_copy.bot.send_message.call_args
check("fallback دکمه کپی، شماره را در پیام قابل‌کپی HTML می‌فرستد",
      _copy_call is not None and _copy_call.kwargs.get("parse_mode") == "HTML"
      and f"<code>{_card_no}</code>" in str(_copy_call.kwargs.get("text", "")))

print("== ماندن مدیر در صفحه رسیدها بعد از قبول/رد هر رسید (نسخه 1.3.29) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888080, first_name="ReceiptStay"))
    db.commit()
    _stay_uid = db.query(User).filter_by(telegram_id=888080).first().id
_stay_rcpts = []
for _amt in (60000, 70000):
    _so = orders.create_wallet_charge_order(_stay_uid, _amt)
    with SessionLocal() as db:
        db.add(_PR(order_id=_so.id, user_id=_stay_uid,
                   photo_file_id="PH-STAY", status="pending"))
        db.commit()
        _stay_rcpts.append(db.query(_PR).filter_by(order_id=_so.id).first().id)
_upd, _q = _fake_cb(f"receipt:{_stay_rcpts[0]}:a", tg=111)
_ctx_stay = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h._review_receipt(_upd, _ctx_stay, _stay_rcpts[0], "a", 111))
_stay_text = str(_q.edit_message_text.call_args.args[0])
_stay_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs.get("reply_markup"))
check("بعد از تأیید یک رسید، مدیر در صفحه رسیدها می‌ماند و رسید بعدی همان‌جاست",
      "کیف پول شارژ شد" in _stay_text
      and f"receipt:{_stay_rcpts[1]}:a" in _stay_cbs
      and f"receipt:{_stay_rcpts[0]}:a" not in _stay_cbs)
_upd, _q = _fake_cb(f"receipt:{_stay_rcpts[1]}:r", tg=111)
_ctx_stay2 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h._review_receipt(_upd, _ctx_stay2, _stay_rcpts[1], "r", 111))
_stay_text2 = str(_q.edit_message_text.call_args.args[0])
_stay_cbs2 = _markup_cbs(_q.edit_message_text.call_args.kwargs.get("reply_markup"))
check("بعد از رد رسید هم در همان صفحه می‌ماند و رسید ردشده از لیست حذف شده است",
      "رد شد" in _stay_text2 and f"receipt:{_stay_rcpts[1]}:r" not in _stay_cbs2)

print("== دکمه دریافت کانفیگ در صفحه اکانت پنل مدیریت (نسخه 1.3.30) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888090, first_name="AdminCfg"))
    db.commit()
    _ac_uid = db.query(User).filter_by(telegram_id=888090).first().id
    _ac_acc = UserAccount(user_id=_ac_uid, username="vpnadm1",
                          password_encrypted=encrypt("AdmPw123"),
                          server_id=server_id, status="active",
                          expires_at=_dt.now(_tz.utc) + _td(days=30))
    db.add(_ac_acc); db.commit(); _ac_id = _ac_acc.id
_ac_text = _adm_h._acc_admin_text(admin_service.get_account_card(_ac_id))
check("صفحه اکانت مدیر: یوزر و پسورد به‌صورت قابل‌کپی (<code>) نمایش داده می‌شوند",
      "<code>vpnadm1</code>" in _ac_text and "<code>AdmPw123</code>" in _ac_text)
_upd, _q = _fake_cb(f"adm:acc:{_ac_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), f"adm:acc:{_ac_id}", 111))
_ac_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs.get("reply_markup"))
check("صفحه اکانت مدیر دکمه «دریافت کانفیگ» دارد و با HTML رندر می‌شود",
      f"adm:accfg:{_ac_id}" in _ac_cbs
      and _q.edit_message_text.call_args.kwargs.get("parse_mode") == "HTML")
_upd, _q = _fake_cb(f"adm:accfg:{_ac_id}", tg=111)
_ctx_ac = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx_ac, f"adm:accfg:{_ac_id}", 111))
_ac_doc = _ctx_ac.bot.send_document.call_args
check("با زدن دکمه دریافت کانفیگ، فایل .ovpn اکانت برای مدیر ارسال می‌شود",
      _ctx_ac.bot.send_document.await_count == 1
      and _ac_doc is not None
      and _ac_doc.kwargs.get("filename") == "vpnadm1.ovpn"
      and b"vpnadm1" in (_ac_doc.kwargs.get("document") or b"")
      and b"AdmPw123" in (_ac_doc.kwargs.get("document") or b""))
_upd, _q = _fake_cb(f"adm:accfg:{_ac_id}", tg=2001)
_ctx_ac2 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx_ac2, f"adm:accfg:{_ac_id}", 2001))
check("مدیر پشتیبانِ نامربوط نمی‌تواند کانفیگ اکانت را دریافت کند",
      _ctx_ac2.bot.send_document.await_count == 0
      and "یافت نشد" in str(_q.edit_message_text.call_args.args[0]))
with SessionLocal() as db:
    db.add(UserAccount(user_id=None, username="vpnadmimp", password_encrypted="",
                       server_id=server_id, status="active",
                       expires_at=_dt.now(_tz.utc) + _td(days=30)))
    db.commit()
    _ac_imp_id = db.query(UserAccount).filter_by(username="vpnadmimp").first().id
_upd, _q = _fake_cb(f"adm:acc:{_ac_imp_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), f"adm:acc:{_ac_imp_id}", 111))
_ac_imp_text = str(_q.edit_message_text.call_args.args[0])
_ac_imp_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs.get("reply_markup"))
check("اکانت ایمپورت‌شده بدون پسورد ذخیره‌شده: پسورد «ذخیره نشده» است و دکمه کانفیگ ندارد",
      "در سیستم ذخیره نشده است" in _ac_imp_text and f"adm:accfg:{_ac_imp_id}" not in _ac_imp_cbs)

print("== پاک‌شدن سابقه چت مدیر و باز شدن مستقیم پنل مدیریت (نسخه 1.3.31) ==")
_common._TRACKED_MSG_IDS.pop(111, None)
_common._TRACKED_MSG_IDS.pop(888090, None)
_common.track_sent_message(111, _NS(message_id=9001))
_common.track_sent_message(111, _NS(message_id=9002))
_common.track_sent_message(888090, _NS(message_id=9003))
check("فقط پیام‌های چت مدیر ردیابی می‌شوند (کاربر عادی نه)",
      _common.tracked_message_ids(111) == [9001, 9002]
      and _common.tracked_message_ids(888090) == [])
_upd, _q = _fake_cb("admin", tg=111)
_q.message.message_id = 9002
_ctx_clean = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx_clean, "admin", 111))
_clean_deleted = sorted(c.kwargs.get("message_id")
                         for c in _ctx_clean.bot.delete_message.call_args_list)
check("با ورود به پنل مدیریت، پیام‌های قبلی چت مدیر پاک می‌شوند و پیام جاری پنل می‌ماند",
      _clean_deleted == [9001]
      and "پنل مدیریت" in str(_q.edit_message_text.call_args.args[0])
      and _common.tracked_message_ids(111) == [9002])
_common.track_sent_message(111, _NS(message_id=9101))
_start_admin_upd = _NS(
    message=_NS(text="/start", message_id=9200, reply_text=_AMock()),
    callback_query=None,
    effective_user=_NS(id=111, first_name="Admin", last_name="", username="admin"),
    effective_chat=_NS(id=111))
_start_admin_ctx = _NS(user_data={"stale": 1}, bot=_AMock())
_asyncio.run(_main_h.start(_start_admin_upd, _start_admin_ctx))
_start_deleted = sorted(c.kwargs.get("message_id")
                        for c in _start_admin_ctx.bot.delete_message.call_args_list)
_start_sent = str(_start_admin_ctx.bot.send_message.call_args.kwargs.get("text", ""))
check("/start مدیر: خود پیام start و سابقه قبلی پاک و مستقیم پنل مدیریت اجرا می‌شود",
      _start_deleted == [9002, 9101, 9200]
      and "پنل مدیریت" in _start_sent
      and _start_admin_upd.message.reply_text.await_count == 0
      and _start_admin_ctx.user_data.get("stale") is None)
_txt_admin_upd = _NS(
    message=_NS(text="متن ورودی پنل", message_id=9301, reply_text=_AMock()),
    effective_user=_NS(id=111),
    effective_chat=_NS(id=111))
_txt_admin_ctx = _NS(user_data={"state": {"kind": "adm_unknown_test"}}, bot=_AMock())
_asyncio.run(_main_h.text_handler(_txt_admin_upd, _txt_admin_ctx))
check("پیام ورودی مدیر در فلوهای پنل هم بعد از پردازش از سابقه چت پاک می‌شود",
      [c.kwargs.get("message_id") for c in _txt_admin_ctx.bot.delete_message.call_args_list] == [9301])

print("== نصب‌کننده یک‌دستوری install.sh (نسخه 1.3.32) ==")
_inst_path = os.path.join(os.path.dirname(__file__), "..", "install.sh")
with open(_inst_path, encoding="utf-8") as _f:
    _inst_src = _f.read()
import subprocess as _sp
_inst_syntax_ok = _sp.run(["bash", "-n", _inst_path], capture_output=True).returncode == 0
check("install.sh سینتکس معتبر bash دارد و قابل اجراست",
      _inst_syntax_ok and os.access(_inst_path, os.X_OK) and _inst_src.startswith("#!/usr/bin/env bash"))
check("install.sh: پیشنیازها، venv و وابستگی‌ها خودکار نصب می‌شوند",
      all(s in _inst_src for s in (
          "apt-get update", "python3-venv", "openssh-server",
          "-m venv", "pip install -r", "requirements.txt", "app.init_db")))
check("install.sh: .env تعاملی/پایدار و کلید Fernet خودکار تولید می‌شود",
      all(s in _inst_src for s in (
          "TELEGRAM_BOT_TOKEN", "SUPER_ADMIN_IDS", "urlsafe_b64encode(os.urandom(32))",
          "chmod 600"))
      and '[ -f "$ENV_FILE" ] || cp' in _inst_src)
check("install.sh در حین نصب فقط توکن و آیدی مدیر اصلی را می‌پرسد (سرور/کارت از پنل ربات)",
      'ask_value "Telegram bot token from @BotFather: "' in _inst_src
      and 'ask_value "Super admin Telegram numeric ID (comma-separated): "' in _inst_src
      and "شماره کارت بانکی (اختیاری" not in _inst_src
      and "نام صاحب کارت (اختیاری" not in _inst_src
      and "آی‌پی/هاست MikroTik پیش‌فرض" not in _inst_src
      and "رمز MikroTik: " not in _inst_src
      and "configured later inside the bot admin panel" in _inst_src)
check("install.sh توکن/آیدی نامعتبر را در حالت تعاملی دوباره می‌پرسد",
      'while ! [[ "$TOKEN_CUR" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]]; do' in _inst_src
      and 'while ! [[ "$SUPER_CUR" =~ ^[0-9]+(,[0-9]+)*$ ]]; do' in _inst_src)
check("install.sh: حالت systemd و fallback ‏supervisor برای کانتینر MikroTik دارد",
      all(s in _inst_src for s in (
          "/run/systemd/system", "systemctl daemon-reload", "vpn-bot.service",
          "supervisord", "supervisorctl", "run-bot.sh", "Start on Boot")))
check("install.sh: بدون clone هم با curl مستقیم از گیت‌هاب قابل اجراست",
      "OPENVPN-SALE-BOT-2.git" in _inst_src and "git clone" in _inst_src)
with open(os.path.join(os.path.dirname(__file__), "..", "README.md"), encoding="utf-8") as _f:
    _readme_src = _f.read()
check("README گیت‌هاب: روش ۱ (با Clone) و روش ۲ (بدون Clone) جدا از هم نوشته شده‌اند",
      "#### روش ۱) نصب با Clone" in _readme_src
      and "#### روش ۲) نصب بدون Clone" in _readme_src
      and "#### هر دو روش چه کار می‌کنند؟" in _readme_src)
check("README: توضیحات نسخه‌ها بالای README نیست؛ هر نسخه در Release و CHANGELOG خودش آمده است",
      "نسخه فعلی:" not in _readme_src
      and "Release جدا برای هر نسخه در گیت‌هاب (۱.۳.۳۵)" not in _readme_src
      and "حذف /start از سابقه چت مدیر (۱.۳.۳۳)" not in _readme_src
      and "توضیح تغییرات هر نسخه در Release خودش" in _readme_src)
check("README: تاریخچه آپدیت‌ها و قابلیت‌های قدیمی حذف شده و بعد از معرفی پروژه مستقیم نصب می‌آید",
      "چه چیزی پیاده‌سازی و تست شده است" not in _readme_src
      and "معماری محدودیت‌ها روی MikroTik" not in _readme_src
      and "فاز ۲ — پیاده‌سازی شد" not in _readme_src
      and "آپدیت ۱.۱ — رفع ایرادها" not in _readme_src
      and "آپدیت ۱.۲ — پروفایل MikroTik" not in _readme_src
      and "## ۱) نصب و اجرا" in _readme_src
      and _readme_src.index("## ۱) نصب و اجرا") < _readme_src.index("#### روش ۱) نصب با Clone"))

print("== ساخت خودکار GitHub Release جدا برای هر نسخه (نسخه 1.3.35) ==")
_repo_root = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
with open(os.path.join(_repo_root, ".github/workflows/release.yml"), encoding="utf-8") as _f:
    _rel_wf_src = _f.read()
with open(os.path.join(_repo_root, ".github/workflows/backfill-releases.yml"), encoding="utf-8") as _f:
    _backfill_wf_src = _f.read()
_ghrel_script_path = os.path.join(_repo_root, "scripts/github_releases.sh")
with open(_ghrel_script_path, encoding="utf-8") as _f:
    _ghrel_src = _f.read()
check("اسکریپت ساخت Release گیت‌هاب سینتکس معتبر bash دارد و قابل اجراست",
      _sp.run(["bash", "-n", _ghrel_script_path], capture_output=True).returncode == 0
      and os.access(_ghrel_script_path, os.X_OK))
check("ورک‌فلو انتشار: با پوش هر تگ نسخه، یک GitHub Release جدا ساخته می‌شود",
      all(s in _rel_wf_src for s in (
          "tags:", '"v*.*.*"', "workflow_dispatch:", "contents: write",
          "actions/checkout@v4", "github_releases.sh one", "github_releases.sh all")))
check("ورک‌فلو Backfill: نسخه‌های قبلی بدون Release هم دانه‌دانه ساخته می‌شوند",
      all(s in _backfill_wf_src for s in (
          ".github/workflows/release.yml", "scripts/github_releases.sh",
          "github_releases.sh all", "contents: write")))
check("اسکریپت Release: Release موجود را رد می‌کند و یادداشت را از CHANGELOG همان تگ می‌گیرد",
      all(s in _ghrel_src for s in (
          "release_exists", "--verify-tag", "--notes-file",
          'git show "${tag}:CHANGELOG.md"')))
_rel_notes = _sp.run(["bash", _ghrel_script_path, "extract", "v1.3.34"],
                     cwd=_repo_root, capture_output=True, text=True)
check("یادداشت Release هر نسخه از بخش خودش در CHANGELOG استخراج می‌شود",
      _rel_notes.returncode == 0
      and "مستندات نصب گیت‌هاب" in _rel_notes.stdout
      and "حذف پیام‌های" not in _rel_notes.stdout)

print("== مهاجرت جدول تأیید هویت روی دیتابیس قدیمی؛ پنل مدیریت نباید خطا بدهد (نسخه 1.3.27) ==")
from sqlalchemy import inspect as _sa_inspect, text as _sa_text
from app.database import engine as _mig_engine, _ensure_added_columns as _ensure_cols
with _mig_engine.begin() as _conn:
    _conn.execute(_sa_text("DROP TABLE IF EXISTS identity_verification_requests"))
check("سناریوی دیتابیس قدیمی بدون جدول جدید بازسازی شد",
      "identity_verification_requests" not in _sa_inspect(_mig_engine).get_table_names())
_ensure_cols()
check("مهاجرت خودکار جدول غایب را می‌سازد و خواندن درخواست‌های در انتظار خطا نمی‌دهد",
      "identity_verification_requests" in _sa_inspect(_mig_engine).get_table_names()
      and provisioning.list_pending_identity_requests() == [])
_upd, _q = _fake_cb("admin", tg=111)
_ctx_home = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx_home, "admin", 111))
check("بعد از مهاجرت، صفحه اصلی پنل مدیریت بدون خطا باز می‌شود",
      "پنل مدیریت" in str(_q.edit_message_text.call_args.args[0]))

print("== بکاپ روزانه: ساعت از پنل + ارسال فقط به کانال + بازگردانی (نسخه 1.3.40) ==")
from app.scheduler import jobs as _jobs_bp
from pathlib import Path as _Path_bp
check("پارس ساعت بکاپ: 3:5 به 03:05 نرمال می‌شود و نامعتبر رد می‌شود",
      admin_service.parse_backup_time("3:5") == "03:05"
      and admin_service.parse_backup_time("99:99") is None
      and admin_service.parse_backup_time("abc") is None)
admin_service.set_backup_time("4:30")
check("ساعت بکاپ در تنظیمات ذخیره و خوانده می‌شود", admin_service.get_backup_time() == "04:30")
_rec_bp = _jobs_bp.backup_job()
check("بکاپ فوری فایل رمزنگاری‌شده تاریخ‌دار می‌سازد",
      _rec_bp["status"] == "ok" and _rec_bp["filename"].startswith("backup_")
      and _rec_bp["filename"].endswith(".db.enc")
      and (_Path_bp(_rec_bp["path"]) / _rec_bp["filename"]).is_file())
_staged_bp = _jobs_bp.decrypt_backup_to_staged(_Path_bp(_rec_bp["path"]) / _rec_bp["filename"])
check("رمزگشایی بکاپ: هدر SQLite معتبر است", _staged_bp.read_bytes()[:16] == b"SQLite format 3\x00")
# ارسال فقط به کانال
admin_service.set_backup_channel_id("-100123456789")
_sent_bot = _NS(send_document=_AMock(return_value=_NS(message_id=7)))
check("بکاپ به کانال مقصد ارسال می‌شود",
      _asyncio.run(_jobs_bp.send_backup_to_channel(_sent_bot, _rec_bp)) is True
      and _sent_bot.send_document.call_args.kwargs["chat_id"] == "-100123456789"
      and _sent_bot.send_document.call_args.kwargs["filename"] == _rec_bp["filename"])
admin_service.set_backup_channel_id("")
check("بدون کانال مقصد، بکاپ جایی ارسال نمی‌شود",
      _asyncio.run(_jobs_bp.send_backup_to_channel(_sent_bot, _rec_bp)) is False
      and _sent_bot.send_document.await_count == 1)
# ثبت جاب روزانه روی JobQueue با ساعت تنظیمات
class _FakeJob:
    def __init__(self, name, time_):
        self.name, self.time, self.removed = name, time_, False
    def schedule_removal(self):
        self.removed = True
class _FakeJQ:
    def __init__(self):
        self.jobs = []
    def get_jobs_by_name(self, name):
        return [j for j in self.jobs if j.name == name]
    def run_daily(self, fn, time=None, name=None):
        _j = _FakeJob(name, time)
        self.jobs.append(_j)
        return _j
admin_service.set_backup_time("02:15")
_jq_bp = _FakeJQ()
_jobs_bp.schedule_daily_backup(_jq_bp)
_jobs_bp.schedule_daily_backup(_jq_bp)
check("جاب روزانه بکاپ با ساعت پنل ثبت و هنگام تغییر ساعت قبلی حذف می‌شود",
      len(_jq_bp.jobs) == 2 and _jq_bp.jobs[0].removed is True
      and _jq_bp.jobs[1].time.hour == 2 and _jq_bp.jobs[1].time.minute == 15
      and _jq_bp.jobs[1].time.tzinfo is not None)
# صفحه بکاپ در پنل
_upd, _q = _fake_cb("adm:backup", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:backup", 111))
_cbs_bp = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
check("صفحه بکاپ: دکمه ساعت، اتصال کانال و بازگردانی دارد",
      "adm:backuptime" in _cbs_bp and "adm:backupchannel" in _cbs_bp
      and any(c.startswith("adm:backuprestore:") for c in _cbs_bp)
      and "02:15" in str(_q.edit_message_text.call_args.args[0]))
# ساعت نامعتبر از پنل رد می‌شود
_txt_bp = _NS(effective_user=_NS(id=111), message=_NS(text="99:99", reply_text=_AMock()))
_ctx_bp = _NS(user_data={"state": {"kind": "adm_backup_time"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_txt_bp, _ctx_bp, _ctx_bp.user_data["state"], "99:99"))
check("ساعت نامعتبر از پنل رد می‌شود و قبلی می‌ماند",
      admin_service.get_backup_time() == "02:15"
      and "⚠️" in str(_txt_bp.message.reply_text.call_args.args[0]))
# ساعت معتبر از پنل + reschedule
_txt_bp2 = _NS(effective_user=_NS(id=111), message=_NS(text="5:45", reply_text=_AMock()))
_ctx_bp2 = _NS(user_data={"state": {"kind": "adm_backup_time"}}, bot=_AMock(),
               application=_NS(job_queue=_jq_bp))
_asyncio.run(_adm_h.handle_text(_txt_bp2, _ctx_bp2, _ctx_bp2.user_data["state"], "5:45"))
check("ساعت معتبر از پنل ذخیره و جاب روزانه دوباره ثبت می‌شود",
      admin_service.get_backup_time() == "05:45" and _jq_bp.jobs[-1].time.hour == 5)
# اتصال کانال با فوروارد پیام کانال
_fwd_msg = _NS(forward_origin=_NS(chat=_NS(id=-100999888777, type="channel",
                                            title="BackupChan", username=None)),
              forward_from_chat=None, reply_text=_AMock())
_upd_bp = _NS(effective_user=_NS(id=111), effective_message=_fwd_msg, message=_fwd_msg)
_ctx_bp3 = _NS(user_data={"state": {"kind": "adm_backup_channel"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_upd_bp, _ctx_bp3, _ctx_bp3.user_data["state"], "متن فوروارد"))
check("فوروارد پیام کانال، همان کانال را مقصد بکاپ می‌کند",
      admin_service.get_backup_channel_id() == "-100999888777")
# لینک دعوت رد می‌شود
_txt_bp3 = _NS(effective_user=_NS(id=111),
               message=_NS(text="https://t.me/+AbCdEf123", reply_text=_AMock(),
                           forward_origin=None, forward_from_chat=None))
_ctx_bp4 = _NS(user_data={"state": {"kind": "adm_backup_channel"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_txt_bp3, _ctx_bp4, _ctx_bp4.user_data["state"], "https://t.me/+AbCdEf123"))
check("لینک دعوت کانال مستقیم رد می‌شود (قابل ارسال با API نیست)",
      admin_service.get_backup_channel_id() == "-100999888777"
      and "لینک دعوت" in str(_txt_bp3.message.reply_text.call_args.args[0]))
# صفحه تأیید بازگردانی
_upd, _q = _fake_cb(f"adm:backuprestore:{_rec_bp['id']}", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, f"adm:backuprestore:{_rec_bp['id']}", 111))
check("بازگردانی صفحه تأیید با دکمه انجام دارد",
      f"adm:backuprestoreok:{_rec_bp['id']}" in _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"]))
# اعمال بازگردانی روی یک دیتابیس کپی (بدون دست‌کاری دیتابیس تست جاری)
import sqlite3 as _sqlite3_bp
_tgt_bp = _Path_bp(_tmp) / "restore_target.db"
_orig_url_bp = _jobs_bp.settings.database_url
try:
    _jobs_bp.settings.database_url = f"sqlite:///{_tgt_bp}"
    _jobs_bp.apply_restored_backup(_staged_bp)
finally:
    _jobs_bp.settings.database_url = _orig_url_bp
_conn_bp = _sqlite3_bp.connect(str(_tgt_bp))
_n_users_bp = _conn_bp.execute("SELECT count(*) FROM users").fetchone()[0]
_conn_bp.close()
_staged_bp.unlink(missing_ok=True)
check("بازگردانی: فایل خام روی دیتابیس مقصد اعمال می‌شود و جدول‌ها سالم‌اند",
      _tgt_bp.is_file() and _n_users_bp >= 1
      and len(admin_service.list_backups(1)) == 1)

print("== ساعت بکاپ با عدد ساده + دکمه ارسال/تغییر لینک کانال بکاپ (نسخه 1.3.41) ==")
check("ساعت بکاپ با عدد ساده: «12» می‌شود 12:00 و ارقام فارسی هم قبول است",
      admin_service.parse_backup_time("12") == "12:00"
      and admin_service.parse_backup_time("22") == "22:00"
      and admin_service.parse_backup_time("8") == "08:00"
      and admin_service.parse_backup_time("22‏") == "22:00"
      and admin_service.parse_backup_time("‏22") == "22:00"
      and admin_service.parse_backup_time("".join(chr(0xFF10 + _d) for _d in (2, 2))) == "22:00"
      and admin_service.parse_backup_time("22：00") == "22:00"
      and admin_service.parse_backup_time("22.") == "22:00"
      and admin_service.parse_backup_time("۱۲") == "12:00"
      and admin_service.parse_backup_time("۱۲:۳۰") == "12:30"
      and admin_service.parse_backup_time("1") == "01:00"
      and admin_service.parse_backup_time("24") == "00:00"
      and admin_service.parse_backup_time("24:00") == "00:00"
      and admin_service.parse_backup_time("24:30") is None
      and admin_service.parse_backup_time("12:60") is None)
_txt_bp4 = _NS(effective_user=_NS(id=111), message=_NS(text="12", reply_text=_AMock()))
_ctx_bp5 = _NS(user_data={"state": {"kind": "adm_backup_time"}}, bot=_AMock(),
               application=_NS(job_queue=_jq_bp))
_asyncio.run(_adm_h.handle_text(_txt_bp4, _ctx_bp5, _ctx_bp5.user_data["state"], "12"))
check("از پنل فقط «12» فرستاده شود ساعت 12:00 ذخیره می‌شود",
      admin_service.get_backup_time() == "12:00")
_txt_bp5b = _NS(effective_user=_NS(id=111), message=_NS(text="8", reply_text=_AMock()))
_ctx_bp5b = _NS(user_data={"state": {"kind": "adm_backup_time"}}, bot=_AMock(),
                application=_NS(job_queue=_jq_bp))
_asyncio.run(_adm_h.handle_text(_txt_bp5b, _ctx_bp5b, _ctx_bp5b.user_data["state"], "8"))
check("از پنل فقط «8» (۲۴ساعته بدون دقیقه) فرستاده شود ساعت 08:00 ذخیره می‌شود",
      admin_service.get_backup_time() == "08:00")
_txt_bp5c = _NS(effective_user=_NS(id=111), message=_NS(text="22‏", reply_text=_AMock()))
_ctx_bp5c = _NS(user_data={"state": {"kind": "adm_backup_time"}}, bot=_AMock(),
                application=_NS(job_queue=_jq_bp))
_asyncio.run(_adm_h.handle_text(_txt_bp5c, _ctx_bp5c, _ctx_bp5c.user_data["state"], "22‏"))
check("از پنل «22» با نویسه نامرئی انتهای پیام هم ساعت 22:00 ذخیره می‌شود",
      admin_service.get_backup_time() == "22:00")
_upd, _q = _fake_cb("adm:backup", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:backup", 111))
_pm_bp = _q.edit_message_text.call_args.kwargs["reply_markup"]
_cbs_bp2 = _markup_cbs(_pm_bp)
_btn_texts_bp = [b.text for row in _pm_bp.inline_keyboard for b in row]
check("صفحه بکاپ یک دکمه واحد بکاپ سریع+ارسال و دکمه تغییر لینک کانال دارد",
      "adm:backupnow" in _cbs_bp2 and "adm:backuplatest" not in _cbs_bp2
      and "adm:backupchannel" in _cbs_bp2
      and any("بکاپ سریع و ارسال به کانال" in t for t in _btn_texts_bp)
      and any("تغییر لینک کانال بکاپ" in t for t in _btn_texts_bp))
admin_service.set_backup_channel_id("-100111222333")
_upd, _q = _fake_cb("adm:backuplatest", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:backuplatest", 111))
check("دکمه «ارسال بکاپ به کانال» فایل را فقط به کانال می‌فرستد",
      _ctx.bot.send_document.await_count >= 1
      and _ctx.bot.send_document.call_args.kwargs["chat_id"] == "-100111222333"
      and "به کانال ارسال شد" in str(_q.edit_message_text.call_args.args[0]))

print("== ساعت ۱ تا ۲۴ + دکمه بکاپ سریع و ارسال خودکار (نسخه 1.3.44) ==")
check("پیش‌فرض ارسال خودکار بکاپ روزانه روشن است", admin_service.get_backup_auto_send() is True)
admin_service.set_backup_channel_id("-100111222333")
_sent_auto = _NS(send_document=_AMock(return_value=_NS(message_id=9)))
admin_service.set_backup_auto_send(False)
_asyncio.run(_jobs_bp.daily_backup_callback(_NS(bot=_sent_auto)))
check("ارسال خودکار خاموش: بکاپ روزانه ساخته می‌شود ولی به کانال فرستاده نمی‌شود",
      _sent_auto.send_document.await_count == 0)
admin_service.set_backup_auto_send(True)
_asyncio.run(_jobs_bp.daily_backup_callback(_NS(bot=_sent_auto)))
check("ارسال خودکار روشن: بکاپ روزانه به کانال فرستاده می‌شود",
      _sent_auto.send_document.await_count >= 1
      and _sent_auto.send_document.call_args.kwargs["chat_id"] == "-100111222333")
_upd, _q = _fake_cb("adm:backupauto", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:backupauto", 111))
check("دکمه «ارسال خودکار» در پنل آن را خاموش می‌کند",
      admin_service.get_backup_auto_send() is False
      and "adm:backupauto" in _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"]))
_upd, _q = _fake_cb("adm:backupauto", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:backupauto", 111))
check("دکمه «ارسال خودکار» دوباره آن را روشن می‌کند",
      admin_service.get_backup_auto_send() is True)
_upd, _q = _fake_cb("adm:backup", tg=111)
_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:backup", 111))
_pm_bp2 = _q.edit_message_text.call_args.kwargs["reply_markup"]
check("صفحه بکاپ دکمه بکاپ سریع و ارسال خودکار دارد",
      "adm:backupauto" in _markup_cbs(_pm_bp2)
      and any("بکاپ سریع" in b.text for row in _pm_bp2.inline_keyboard for b in row)
      and "ارسال خودکار روزانه: روشن" in str(_q.edit_message_text.call_args.args[0]))

print("== پاک‌سازی سابقه چت مدیر با «شروع مجدد» و «پنل مدیریت»؛ فقط برای مدیرها (نسخه 1.3.46) ==")
_common._TRACKED_MSG_IDS.pop(111, None)
_common.track_sent_message(111, _NS(message_id=9401))
_common.track_sent_message(111, _NS(message_id=9402))
_upd, _q = _fake_cb("main", tg=111)
_q.message.message_id = 9402
_ctx_rs = _NS(user_data={"stale": 1}, bot=_AMock())
_asyncio.run(_main_h.button(_upd, _ctx_rs))
_rs_deleted = sorted(c.kwargs.get("message_id") for c in _ctx_rs.bot.delete_message.call_args_list)
check("مدیر با «شروع مجدد»: اول سابقه پاک، بعد مستقیم پنل مدیریت اجرا می‌شود",
      _rs_deleted == [9401]
      and _common.tracked_message_ids(111) == [9402]
      and "پنل مدیریت" in str(_q.edit_message_text.call_args.args[0])
      and _ctx_rs.user_data == {})
_common.track_sent_message(111, _NS(message_id=9501))
_common.track_sent_message(111, _NS(message_id=9502))
_upd, _q = _fake_cb("admin", tg=111)
_q.message.message_id = 9502
_ctx_rs2 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_main_h.button(_upd, _ctx_rs2))
_rs2_deleted = sorted(c.kwargs.get("message_id") for c in _ctx_rs2.bot.delete_message.call_args_list)
check("مدیر با «پنل مدیریت»: اول سابقه پاک، بعد پنل اجرا می‌شود",
      _rs2_deleted == [9402, 9501]
      and _common.tracked_message_ids(111) == [9502]
      and "پنل مدیریت" in str(_q.edit_message_text.call_args.args[0]))
_common._TRACKED_MSG_IDS[888090] = [9601]
_upd, _q = _fake_cb("main", tg=888090)
_q.message.message_id = 9601
_ctx_rs3 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_main_h.button(_upd, _ctx_rs3))
check("کاربر عادی با «شروع مجدد»: سابقه چتش پاک نمی‌شود (فقط مدیرها)",
      _ctx_rs3.bot.delete_message.await_count == 0
      and _common.tracked_message_ids(888090) == [9601])
_common._TRACKED_MSG_IDS.pop(888090, None)
_common._TRACKED_MSG_IDS.pop(111, None)
admin_service.set_setting("admin_msg_ids:111", "[9701]")
_rs_keep_bot = _AMock()
_asyncio.run(_common.clear_admin_chat_history(_rs_keep_bot, 111, keep_message_id=9702))
check("پیام جاری پنل حتی اگر قبلاً ردیابی نشده باشد برای پاک‌سازی بعدی نگه داشته می‌شود",
      [c.kwargs.get("message_id") for c in _rs_keep_bot.delete_message.call_args_list] == [9701]
      and _common.tracked_message_ids(111) == [9702])
_common._TRACKED_MSG_IDS.pop(111, None)

print("== کارکردن دکمه بازگشت/پنل مدیریت روی پیام غیرقابل ویرایش (نسخه 1.3.47) ==")
from telegram.error import BadRequest as _BR_e
def _bad_request_e():
    try:
        return _BR_e("message can't be edited")
    except Exception:  # noqa: BLE001
        _e = object.__new__(_BR_e)
        Exception.__init__(_e, "message can't be edited")
        return _e
_common._TRACKED_MSG_IDS.pop(111, None)
_msg_e = _NS(chat=_NS(id=111), message_id=9801,
             reply_text=_AMock(return_value=_NS(message_id=9802)))
_q_e = _NS(message=_msg_e, from_user=_NS(id=111),
           edit_message_text=_AMock(side_effect=_bad_request_e()))
_asyncio.run(_common.safe_edit(_q_e, "متن پنل تست", reply_markup=_adm_h.back_only("admin")))
check("ویرایش ناممکن: safe_edit پیام تازه می‌فرستد و آن را ردیابی می‌کند",
      _msg_e.reply_text.await_count == 1
      and _msg_e.reply_text.call_args.args[0] == "متن پنل تست"
      and 9802 in _common.tracked_message_ids(111))
_upd, _q = _fake_cb("admin", tg=111)
_q.message.message_id = 9901
_q.message.reply_text = _AMock(return_value=_NS(message_id=9902))
_q.edit_message_text = _AMock(side_effect=_bad_request_e())
_ctx_e = _NS(user_data={}, bot=_AMock())
_asyncio.run(_main_h.button(_upd, _ctx_e))
check("دکمه پنل مدیریت روی پیام غیرقابل ویرایش: پنل با پیام تازه باز می‌شود",
      _q.message.reply_text.await_count == 1
      and "پنل مدیریت" in str(_q.message.reply_text.call_args.args[0])
      and 9902 in _common.tracked_message_ids(111))
_common._TRACKED_MSG_IDS.pop(111, None)

print("== خواندن رمز فعلی از MikroTik و نمایش یوزر/پسورد + کانفیگ (نسخه 1.3.49) ==")
from app.services import provisioning as _prov_pw
_pw_get_calls = []
_pw_set_calls = []
_pw_state = {"value": None}
_orig_get_pw = _prov_pw.um.get_user_password
_orig_set_pw2 = _prov_pw.um.set_user_password
def _fake_get_pw(server_id, username):
    _pw_get_calls.append((server_id, username))
    return _pw_state["value"]
def _fake_set_pw_spy(server_id, username, password):
    _pw_set_calls.append((server_id, username, password))
_prov_pw.um.get_user_password = _fake_get_pw
_prov_pw.um.set_user_password = _fake_set_pw_spy
try:
    with SessionLocal() as db:
        db.add(UserAccount(user_id=None, username="vpnadmimp2", password_encrypted="",
                           server_id=server_id, status="active",
                           expires_at=_dt.now(_tz.utc) + _td(days=30)))
        db.commit()
        _ac_imp2_id = db.query(UserAccount).filter_by(username="vpnadmimp2").first().id
    _upd, _q = _fake_cb(f"adm:accpwset:{_ac_imp2_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), f"adm:accpwset:{_ac_imp2_id}", 111))
    _card_none = admin_service.get_account_card(_ac_imp2_id, _adm_h._support_scope_id(111))
    check("رمز از MikroTik خوانده نشد: خطا نشان داده می‌شود، رمز جدید ست و ذخیره نمی‌شود",
          "خوانده نشد" in str(_q.edit_message_text.call_args.args[0])
          and _pw_set_calls == [] and _card_none["password"] == "")
    _pw_state["value"] = "ExistingPw123"
    _upd, _q = _fake_cb(f"adm:acc:{_ac_imp_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), f"adm:acc:{_ac_imp_id}", 111))
    _pm_pw = _q.edit_message_text.call_args.kwargs["reply_markup"]
    _cbs_pw = _markup_cbs(_pm_pw)
    check("بازشدن صفحه اکانت بدون رمز هیچ خواندن زنده‌ای ندارد: پسورد از دیتابیس است و دکمه خواندن دستی رمز حاضر است (نسخه 1.3.179)",
          f"adm:accpwset:{_ac_imp_id}" in _cbs_pw and f"adm:accfg:{_ac_imp_id}" not in _cbs_pw
          and "ExistingPw123" not in str(_q.edit_message_text.call_args.args[0])
          and _pw_set_calls == [])
    _pw_get_calls.clear()
    _upd2, _q2 = _fake_cb(f"adm:accpwset:{_ac_imp_id}", tg=2001)
    _asyncio.run(_adm_h.handle_callback(_upd2, _NS(user_data={}, bot=_AMock()), f"adm:accpwset:{_ac_imp_id}", 2001))
    check("خواندن رمز از سرور فقط برای مدیر اصلی است",
          _pw_get_calls == [] and _pw_set_calls == []
          and "فقط برای مدیر اصلی" in str(_q2.edit_message_text.call_args.args[0]))
    _upd, _q = _fake_cb(f"adm:accpwset:{_ac_imp_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), f"adm:accpwset:{_ac_imp_id}", 111))
    _card_pw = admin_service.get_account_card(_ac_imp_id, _adm_h._support_scope_id(111))
    _txt_pw = str(_q.edit_message_text.call_args.args[0])
    _cbs_pw2 = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    check("با دکمه دستی: رمز فعلی از MikroTik خوانده و در صفحه نشان داده می‌شود (رمز جدید ست نشد)",
          _pw_get_calls == [(server_id, "vpnadmimp")] and _pw_set_calls == []
          and _card_pw["password"] == "ExistingPw123" and "ExistingPw123" in _txt_pw)
    check("بعد از خواندن رمز دکمه دریافت کانفیگ فعال می‌شود",
          f"adm:accfg:{_ac_imp_id}" in _cbs_pw2 and f"adm:accpwset:{_ac_imp_id}" not in _cbs_pw2)
    _res_pw = _prov_pw.admin_account_config_result(_ac_imp_id)
    check("کانفیگ اکانت ایمپورت‌شده با رمز خوانده‌شده از سرور ساخته می‌شود",
          _res_pw["password"] == "ExistingPw123")
finally:
    _prov_pw.um.get_user_password = _orig_get_pw
    _prov_pw.um.set_user_password = _orig_set_pw2

print("== نمایش همه اطلاعات اکانت از همان پیام اول جستجو (نسخه 1.3.50) ==")
check("تعداد روزهای مانده: بدون انقضا نامحدود، گذشته صفر، ۳۶ ساعت گردبه‌بالا دو روز",
      _common.remaining_days(None) is None
      and _common.remaining_days(_dt.now(_tz.utc) - _td(days=1)) == 0
      and _common.remaining_days(_dt.now(_tz.utc) + _td(hours=36)) == 2)
from app.services import provisioning as _prov_auto
_auto_get = []
_auto_set = []
_orig_get_auto = _prov_auto.um.get_user_password
_orig_set_auto = _prov_auto.um.set_user_password
def _fake_get_auto(server_id, username):
    _auto_get.append((server_id, username))
    return "AutoPw999"
def _fake_set_auto(server_id, username, password):
    _auto_set.append((server_id, username, password))
_prov_auto.um.get_user_password = _fake_get_auto
_prov_auto.um.set_user_password = _fake_set_auto
try:
    with SessionLocal() as db:
        db.add(UserAccount(user_id=None, username="vpnadmimp3", password_encrypted="",
                           server_id=server_id, status="active",
                           expires_at=_dt.now(_tz.utc) + _td(days=30)))
        db.commit()
        _ac_imp3_id = db.query(UserAccount).filter_by(username="vpnadmimp3").first().id
        db.add(UserAccount(user_id=None, username="vpnadmimp4", password_encrypted="",
                           server_id=server_id, status="active",
                           expires_at=_dt.now(_tz.utc) + _td(days=30)))
        db.commit()
        _ac_imp4_id = db.query(UserAccount).filter_by(username="vpnadmimp4").first().id
    _upd, _q = _fake_cb(f"adm:acc:{_ac_imp3_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), f"adm:acc:{_ac_imp3_id}", 111))
    _txt_auto = str(_q.edit_message_text.call_args.args[0])
    _cbs_auto = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    check("از همان پیام اول جستجو: اطلاعات اکانت از دیتابیس حاضر است و رمز خودکار از سرور خوانده نمی‌شود؛ دکمه خواندن دستی رمز هست (نسخه 1.3.179)",
          _auto_get == [] and _auto_set == []
          and "vpnadmimp3" in _txt_auto and "AutoPw999" not in _txt_auto
          and "📅 شروع:" in _txt_auto and "انقضا:" in _txt_auto
          and "دانلود:" in _txt_auto and "آپلود:" in _txt_auto and "مصرف:" in _txt_auto
          and "حجم باقی‌مانده:" in _txt_auto
          and "روزهای باقی‌مانده از سرویس" not in _txt_auto and "📊 مصرف:" in _txt_auto
          and "📅 انقضا:" in _txt_auto
          and f"adm:accpwset:{_ac_imp3_id}" in _cbs_auto and f"adm:accfg:{_ac_imp3_id}" not in _cbs_auto)
    _auto_get.clear()
    _upd, _q = _fake_cb(f"adm:acc:{_ac_imp4_id}", tg=2001)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), f"adm:acc:{_ac_imp4_id}", 2001))
    check("هنگام نمایش کارت هیچ رمز خواندنی از سرور انجام نمی‌شود (نه مدیر اصلی نه پشتیبان؛ نسخه 1.3.179)",
          _auto_get == [] and _auto_set == [])
finally:
    _prov_auto.um.get_user_password = _orig_get_auto
    _prov_auto.um.set_user_password = _orig_set_auto

print("== بازگشت از پنل مدیریت به منوی کاربری + ماندگاری پاک‌سازی سابقه (نسخه 1.3.51) ==")
_home_text_rs, _home_kb_rs = _adm_h._admin_home_content(111)
_home_cbs_rs = [b.callback_data for row in _home_kb_rs.inline_keyboard for b in row]
check("دکمه بازگشت پنل مدیریت به منوی کاربری (خرید/تست) می‌رود، شروع مجدد به پنل",
      "usermain" in _home_cbs_rs and "main" in _home_cbs_rs)
_common._TRACKED_MSG_IDS.pop(111, None)
admin_service.set_setting("admin_msg_ids:111", "[]")
_common.track_sent_message(111, _NS(message_id=9951))
_common.track_sent_message(111, _NS(message_id=9952))
_upd, _q = _fake_cb("usermain", tg=111)
_q.message.message_id = 9952
_ctx_rs4 = _NS(user_data={"stale": 1}, bot=_AMock())
_asyncio.run(_main_h.button(_upd, _ctx_rs4))
_rs4_deleted = sorted(c.kwargs.get("message_id") for c in _ctx_rs4.bot.delete_message.call_args_list)
check("مدیر با دکمه بازگشت پنل: سابقه پاک و منوی کاربری (خرید/تست) اجرا می‌شود",
      _rs4_deleted == [9951] and _ctx_rs4.user_data == {}
      and "تاریخ امروز" in str(_q.edit_message_text.call_args.args[0]))
_common._TRACKED_MSG_IDS.pop(111, None)
admin_service.set_setting("admin_msg_ids:111", "[9961, 9962]")
_rs_keep_bot2 = _AMock()
_asyncio.run(_common.clear_admin_chat_history(_rs_keep_bot2, 111, keep_message_id=9962))
import json as _json_rs
check("بعد از شروع مجدد ربات هم سابقه از دیتابیس خوانده و پاک می‌شود (پیام انقضا بالای پنل نمی‌ماند)",
      [c.kwargs.get("message_id") for c in _rs_keep_bot2.delete_message.call_args_list] == [9961]
      and _json_rs.loads(admin_service.get_setting("admin_msg_ids:111")) == [9962]
      and _common.tracked_message_ids(111) == [9962])
check("پیام‌های یادآوری انقضا هم ردیابی می‌شوند تا بالای پنل نمانند",
      "track_sent_message" in open("app/scheduler/jobs.py", encoding="utf-8").read())
_common._TRACKED_MSG_IDS.pop(111, None)
admin_service.set_setting("admin_msg_ids:111", "[]")

print("== خواندن انقضای اکانت ایمپورت‌شده از user-profile و نمایش شمسی (نسخه 1.3.52) ==")
_p1_exp = um._parse_ros_datetime("2026-01-15 12:00:00")
_p2_exp = um._parse_ros_datetime("jan/15/2026 12:00:00")
check("تاریخ انقضای MikroTik: ISO و فرمت RouterOS هر دو به UTC تبدیل می‌شوند",
      _p1_exp is not None and _p1_exp.hour == 8 and _p2_exp == _p1_exp)
from contextlib import contextmanager as _cm_exp
def _fake_api_exp(path, **_kw):
    if path == "/user-manager/user-profile/print":
        return iter([
            {"user": "expuser1", "state": "suspended", "valid-till": "2026-01-20 00:00:00"},
            {"user": "expuser1", "state": "running-active", "valid-till": "2026-02-01 00:00:00"},
            {"user": "expuser2", "state": "inactive", "expires-at": "feb/03/2026"},
        ])
    return iter([])
@_cm_exp
def _fake_get_api_exp(_sid):
    yield _fake_api_exp
_orig_get_api_exp = um.get_api
um.get_api = _fake_get_api_exp
try:
    _exps_all = um.get_all_expiries(server_id)
finally:
    um.get_api = _orig_get_api_exp
check("انقضا از user-profile خوانده و ردیف running-active ترجیح داده می‌شود",
      _common.fmt_dt(_exps_all.get("expuser1")) == _common.fmt_dt(um._parse_ros_datetime("2026-02-01 00:00:00"))
      and "expuser2" in _exps_all)
from app.services import provisioning as _prov_exp
_exp_dt = um._parse_ros_datetime("2026-03-01 00:00:00")
_orig_fetch_exp = _prov_exp.um.fetch_existing_users
_orig_limits_exp = _prov_exp.um.get_all_volume_limits
_orig_expiries_exp = _prov_exp.um.get_all_expiries
_orig_starts_exp = _prov_exp.um.get_all_starts
_prov_exp.um.fetch_existing_users = lambda _sid: ([{"source": "user-manager", "username": "vpnadmimp6",
                                                    "disabled": False, "shared_users": 1}], [])
_prov_exp.um.get_all_volume_limits = lambda _sid: {}
_prov_exp.um.get_all_expiries = lambda _sid: {"vpnadmimp6": _exp_dt}
_prov_exp.um.get_all_starts = lambda _sid: {"vpnadmimp6": um._parse_ros_datetime("2026-01-30 00:00:00")}
try:
    _res_exp = _prov_exp.import_server_users(server_id, actor_id=111)
finally:
    _prov_exp.um.fetch_existing_users = _orig_fetch_exp
    _prov_exp.um.get_all_volume_limits = _orig_limits_exp
    _prov_exp.um.get_all_expiries = _orig_expiries_exp
    _prov_exp.um.get_all_starts = _orig_starts_exp
with SessionLocal() as db:
    _acc6_exp = db.query(UserAccount).filter_by(username="vpnadmimp6").first()
check("ایمپورت از MikroTik: تاریخ انقضای user-profile در اکانت ذخیره می‌شود",
      _res_exp["imported"] == 1 and _acc6_exp is not None
      and _prov_exp._aware(_acc6_exp.expires_at) == _exp_dt)
with SessionLocal() as db:
    db.add(UserAccount(user_id=None, username="vpnadmimp7", password_encrypted="",
                       server_id=server_id, status="active",
                       expires_at=_dt.now(_tz.utc) + _td(days=30)))
    db.commit()
    db.query(UserAccount).filter_by(username="vpnadmimp7").first().expires_at = None
    db.commit()
    _ac_imp7_id = db.query(UserAccount).filter_by(username="vpnadmimp7").first().id
_exp_calls = []
_orig_getexp = _prov_exp.um.get_user_expiry
_orig_getstart_exp = _prov_exp.um.get_user_start
_orig_getpw_exp = _prov_exp.um.get_user_password
def _fake_getexp(_sid, _uname):
    _exp_calls.append((_sid, _uname))
    return _exp_dt
_prov_exp.um.get_user_expiry = _fake_getexp
_prov_exp.um.get_user_start = lambda _sid, _uname: um._parse_ros_datetime("2026-01-30 00:00:00")
_prov_exp.um.get_user_password = lambda *_a: None
try:
    _upd, _q = _fake_cb(f"adm:acc:{_ac_imp7_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), f"adm:acc:{_ac_imp7_id}", 111))
finally:
    _prov_exp.um.get_user_expiry = _orig_getexp
    _prov_exp.um.get_user_start = _orig_getstart_exp
    _prov_exp.um.get_user_password = _orig_getpw_exp
check("با بازشدن اکانت ایمپورت‌شده هیچ خواندن زنده‌ای از سرور نیست: انقضا فقط از سینک روزانه ساعت ۲۴ می‌آید (نسخه 1.3.179)",
      _exp_calls == []
      and _common.fmt_dt(_exp_dt) not in str(_q.edit_message_text.call_args.args[0]))

print("== خواندن end-time هر کاربر از user-profile یوزر منیجر (نسخه 1.3.53) ==")
check("end-time اولویت اول دارد و unlimited/not-yet-running انقضا حساب نمی‌شوند",
      um._row_expiry({"end-time": "2026-02-20 10:00:00",
                      "valid-till": "2026-01-01 00:00:00"})
      == um._parse_ros_datetime("2026-02-20 10:00:00")
      and um._parse_ros_datetime("unlimited") is None
      and um._parse_ros_datetime("not-yet-running") is None)
def _fake_api_et(path, **_kw):
    if path == "/user-manager/user-profile/print":
        return iter([
            {"user": "expuser3", "state": "used", "end-time": "2026-01-10 00:00:00"},
            {"user": "expuser3", "state": "running-active", "end-time": "2026-03-05 00:00:00"},
            {"user": "expuser4", "state": "used", "end-time": "2026-02-10 00:00:00"},
            {"user": "expuser4", "state": "running", "end-time": "2026-04-15 00:00:00"},
            {"user": "expuser5", "state": "running-active", "end-time": "unlimited"},
            {"user": 98765, "state": "running-active", "end-time": "2026-05-01 00:00:00"},
        ])
    return iter([])
@_cm_exp
def _fake_get_api_et(_sid):
    yield _fake_api_et
_orig_get_api_et = um.get_api
um.get_api = _fake_get_api_et
try:
    _ets = um.get_all_expiries(server_id)
    _et_one3 = um.get_user_expiry(server_id, "expuser3")
    _et_one5 = um.get_user_expiry(server_id, "expuser5")
finally:
    um.get_api = _orig_get_api_et
check("end-time هر کاربر از user-profile خوانده می‌شود؛ running-active/running بر used مقدم است",
      _common.fmt_dt(_ets.get("expuser3")) == _common.fmt_dt(um._parse_ros_datetime("2026-03-05 00:00:00"))
      and _common.fmt_dt(_ets.get("expuser4")) == _common.fmt_dt(um._parse_ros_datetime("2026-04-15 00:00:00"))
      and "98765" in _ets
      and _common.fmt_dt(_et_one3) == _common.fmt_dt(um._parse_ros_datetime("2026-03-05 00:00:00")))
check("کاربر unlimited در نقشه انقضا نمی‌آید",
      "expuser5" not in _ets and _et_one5 is None)

print("== اصلاح تاریخ شروع اکانت MikroTik: end-time منهای validity (نسخه 1.3.54) ==")
check("مدت اعتبار پروفایل UM خوانده می‌شود: 30d و 1w2d؛ unlimited/0 یعنی بدون مدت",
      um._parse_ros_duration("30d") == _td(days=30)
      and um._parse_ros_duration("1w2d") == _td(days=9)
      and um._parse_ros_duration("unlimited") is None
      and um._parse_ros_duration("0") is None)
def _fake_api_st(path, **_kw):
    if path == "/user-manager/profile/print":
        return iter([{"name": "monthly", "validity": "30d"},
                     {"name": "weekly", "validity": "7d"}])
    if path == "/user-manager/user-profile/print":
        return iter([
            {"user": "startuser1", "state": "running-active", "profile": "monthly",
             "end-time": "2026-03-31 00:00:00"},
            {"user": "startuser2", "state": "running-active", "profile": "weekly",
             "end-time": "2026-03-08 00:00:00"},
            {"user": "startuser3", "state": "running-active", "profile": "goneprof",
             "end-time": "2026-03-31 00:00:00"},
        ])
    return iter([])
@_cm_exp
def _fake_get_api_st(_sid):
    yield _fake_api_st
_orig_get_api_st = um.get_api
um.get_api = _fake_get_api_st
try:
    _sts = um.get_all_starts(server_id)
    _st_one1 = um.get_user_start(server_id, "startuser1")
    _exps_st = um.get_all_expiries(server_id)
finally:
    um.get_api = _orig_get_api_st
check("شروع هر کاربر = end-time منهای validity پروفایلش؛ پروفایل ۳۰روزه دقیقاً ۳۰ روز قبل از انقضا",
      _common.fmt_dt(_sts.get("startuser1")) == _common.fmt_dt(um._parse_ros_datetime("2026-03-01 00:00:00"))
      and _common.fmt_dt(_sts.get("startuser2")) == _common.fmt_dt(um._parse_ros_datetime("2026-03-01 00:00:00"))
      and _common.fmt_dt(_st_one1) == _common.fmt_dt(_sts.get("startuser1"))
      and _common.fmt_dt(_exps_st.get("startuser1")) == _common.fmt_dt(um._parse_ros_datetime("2026-03-31 00:00:00")))
check("validity پروفایل پیدا نشود، شروع ۳۰ روز قبل از انقضا حساب می‌شود",
      _common.fmt_dt(_sts.get("startuser3")) == _common.fmt_dt(um._parse_ros_datetime("2026-03-01 00:00:00")))
with SessionLocal() as db:
    _acc6_st = db.query(UserAccount).filter_by(username="vpnadmimp6").first()
check("هنگام Import، تاریخ شروع از سرور (end-time منهای validity) در اکانت ذخیره می‌شود نه تاریخ ایمپورت",
      _acc6_st is not None
      and _prov_exp._aware(_acc6_st.created_at) == um._parse_ros_datetime("2026-01-30 00:00:00"))
with SessionLocal() as db:
    db.add(UserAccount(user_id=None, username="vpnadmimp9", password_encrypted="",
                       server_id=server_id, status="active", is_imported=True))
    db.commit()
    _ac_imp9 = db.query(UserAccount).filter_by(username="vpnadmimp9").first()
    _ac_imp9_id9 = _ac_imp9.id
    _imp9_created_before = _prov_exp._aware(_ac_imp9.created_at)
_exp9 = um._parse_ros_datetime("2026-04-30 00:00:00")
_start9 = um._parse_ros_datetime("2026-03-31 00:00:00")
_orig_ge9 = _prov_exp.um.get_user_expiry
_orig_gs9 = _prov_exp.um.get_user_start
_prov_exp.um.get_user_expiry = lambda _sid, _uname: _exp9
_prov_exp.um.get_user_start = lambda _sid, _uname: _start9
try:
    _r9 = _prov_exp.refresh_account_expiry_from_server(_ac_imp9_id9)
finally:
    _prov_exp.um.get_user_expiry = _orig_ge9
    _prov_exp.um.get_user_start = _orig_gs9
with SessionLocal() as db:
    _acc9 = db.get(UserAccount, _ac_imp9_id9)
check("رفرش انقضا از سرور، شروع اکانت ایمپورت‌شده را هم اصلاح می‌کند (۳۰ روز قبل از انقضا)",
      _r9 == _exp9 and _prov_exp._aware(_acc9.expires_at) == _exp9
      and _prov_exp._aware(_acc9.created_at) == _start9
      and _imp9_created_before != _start9)

print("== مرتب‌سازی پیام اکانت پنل مدیریت (نسخه 1.3.55) ==")
_acc55 = {
    "username": "30G-0515", "password": "p3en", "has_password": True,
    "owner_telegram_id": None, "support_admin": None,
    "status": "active", "server_name": "ایران",
    "created_at": um._parse_ros_datetime("2026-12-24 21:12:50"),
    "expires_at": um._parse_ros_datetime("2027-01-23 21:12:50"),
    "volume_used_bytes": 3 * 1024 ** 3, "volume_limit_bytes": 30 * 1024 ** 3,
    "download_used_bytes": int(2.8 * 1024 ** 3),
    "upload_used_bytes": int(222.3 * 1024 ** 2),
    "concurrent_limit": 1, "is_extra": False, "is_test": False, "user_id": None,
}
_txt55 = _adm_h._acc_admin_text(_acc55)
check("خط اضافی «روزهای باقی‌مانده از سرویس» از پیام اکانت پنل مدیریت حذف شده است",
      "روزهای باقی‌مانده از سرویس" not in _txt55)
check("کنار مصرف آیکون تاریخ آمده و مدت باقی‌مانده پایین پیام (بعد از نوع) است",
      "📊 مصرف:" in _txt55
      and _txt55.index("⏳ مدت باقی‌مانده:") > _txt55.index("نوع:")
      and _txt55.index("⏳ مدت باقی‌مانده:") > _txt55.index("حجم باقی‌مانده:"))

print("== آیکون متناسب پشت هر مورد پیام اکانت (نسخه 1.3.56) ==")
_acc56 = dict(_acc55)
_acc56["support_admin"] = {"display_name": "پشتیبان تست"}
_txt56 = _adm_h._acc_admin_text(_acc56)
check("پشت هر مورد پیام اکانت یک آیکون متناسب است (مالک/پشتیبان/وضعیت/سرور/انقضا/مصرف/نوع)",
      all(_s56 in _txt56 for _s56 in (
          "👤 مالک تلگرام:", "🛟 پشتیبان فروش مالک:", "🟢 وضعیت: فعال",
          "🖥️ سرور:", "📅 شروع:", "📅 انقضا:", "📊 مصرف:",
          "⬇️ دانلود:", "⬆️ آپلود:", "📦 حجم باقی‌مانده:",
          "🔗 اتصال همزمان مجاز:", "🏷️ نوع:", "⏳ مدت باقی‌مانده:")))
check("آیکون تاریخ پشت انقضاست نه مصرف و آیکون وضعیت با وضعیت اکانت عوض می‌شود",
      "📅 مصرف:" not in _txt56
      and "🔴 وضعیت:" in _adm_h._acc_admin_text({**_acc56, "status": "disabled"})
      and "⏰ وضعیت:" in _adm_h._acc_admin_text({**_acc56, "status": "expired"}))

print("== حذف عنوان مرحله ورود آموزش (نسخه 1.3.57) ==")
_tut57 = admin_service.create_tutorial("android", "عنوان تست فهرست", "بدنه آموزش متنی تست",
                                       media_type="text")
_upd, _q = _fake_cb("tut:android", tg=1002)
_asyncio.run(_usr_h._show_tutorials_list(_upd, _NS(user_data={}, bot=_AMock()), "android"))
_list57_txt = str(_q.edit_message_text.call_args.args[0])
check("بعد از انتخاب سیستم‌عامل عنوان مرحله ورود نمایش داده نمی‌شود و آموزش مستقیم می‌آید",
      "آموزش‌های اندروید" not in _list57_txt
      and _list57_txt == "بدنه آموزش متنی تست"
      and f"tutshow:{_tut57.id}" not in str(_q.edit_message_text.call_args.kwargs["reply_markup"]))
_upd, _q = _fake_cb(f"tutshow:{_tut57.id}", tg=1002)
_tut57_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h._show_tutorial(_upd, _tut57_ctx, _tut57.id))
check("عنوان بالای متن خود آموزش نمایش داده نمی‌شود و فقط بدنه آموزش می‌آید",
      str(_q.edit_message_text.call_args.args[0]) == "بدنه آموزش متنی تست")
admin_service.delete_tutorial(_tut57.id)
_tut57v = admin_service.create_tutorial("android", "عنوان تست ویدئو", "بدنه ویدئو",
                                        media_type="video", file_id="VID57")
_upd, _q = _fake_cb(f"tutshow:{_tut57v.id}", tg=1002)
del _q.bot
_tut57v_ctx = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h._show_tutorial(_upd, _tut57v_ctx, _tut57v.id))
check("در آموزش ویدئویی هم عنوان بالای کپشن نیست و کپشن همان بدنه آموزش است",
      "عنوان تست ویدئو" not in str(_q.edit_message_text.call_args.args[0])
      and _tut57v_ctx.bot.send_video.call_args.kwargs["caption"] == "بدنه ویدئو")
admin_service.delete_tutorial(_tut57v.id)

print("== حذف مرحله عنوان از ثبت آموزش جدید (نسخه 1.3.58) ==")
_upd, _q = _fake_cb("adm:tutnew:android")
_ctx58 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx58, "adm:tutnew:android", 111))
check("ثبت آموزش جدید مستقیم با متن آموزش شروع می‌شود (بدون مرحله عنوان)",
      _ctx58.user_data["state"]["step"] == 0
      and _ctx58.user_data["state"]["buf"] == {}
      and str(_q.edit_message_text.call_args.args[0]) == "📘 متن/توضیح آموزش را ارسال کنید:")
_upd.message.reply_text = _AMock()
_asyncio.run(_adm_h.handle_text(_upd, _ctx58, _ctx58.user_data["state"],
                                "آموزش اتصال اندروید\nخط دوم بدنه آموزش"))
check("متن آموزش در مرحله اول فلو ذخیره و مرحله ویدئو فعال می‌شود",
      _ctx58.user_data["state"]["step"] == 1
      and _ctx58.user_data["state"]["buf"].get("text", "").startswith("آموزش اتصال اندروید"))
_asyncio.run(_adm_h.handle_text(_upd, _ctx58, _ctx58.user_data["state"], "-"))
_asyncio.run(_adm_h.handle_text(_upd, _ctx58, _ctx58.user_data["state"], "-"))
_tut58 = next((t for t in admin_service.list_tutorials("android")
               if t["text"].startswith("آموزش اتصال اندروید")), None)
check("آموزش بدون مرحله عنوان ساخته شد و عنوانش از خط اول متن آمد",
      _tut58 is not None and _tut58["title"] == "آموزش اتصال اندروید"
      and _tut58["media_type"] == "text" and "state" not in _ctx58.user_data)
if _tut58:
    admin_service.delete_tutorial(_tut58["id"])

print("== حذف اکانت برای مدیر اصلی (نسخه 1.3.59) ==")
_calls59 = []
def _fake_api_del(path, **_kw):
    _calls59.append((path, _kw))
    if path == "/user-manager/user/print":
        return iter([{"name": "todel59", ".id": "*7"}])
    if path == "/ppp/secret/print":
        return iter([{"name": "todel59", ".id": "*9"}, {"name": "other59", ".id": "*10"}])
    return iter([])
@_cm_exp
def _fake_get_api_del(_sid):
    yield _fake_api_del
_orig_get_api_del = um.get_api
um.get_api = _fake_get_api_del
try:
    um.delete_user(server_id, "todel59")
finally:
    um.get_api = _orig_get_api_del
check("حذف از MikroTik: کاربر UM و PPP Secret هم‌نام حذف می‌شوند، بقیه دست نمی‌خورند",
      ("/user-manager/user/remove", {".id": "*7"}) in _calls59
      and ("/ppp/secret/remove", {".id": "*9"}) in _calls59
      and ("/ppp/secret/remove", {".id": "*10"}) not in _calls59)
with SessionLocal() as db:
    db.add(UserAccount(user_id=None, username="todelacc59", password_encrypted="",
                       server_id=server_id, status="active", is_imported=True))
    db.commit()
    _ac_del59 = db.query(UserAccount).filter_by(username="todelacc59").first().id
_del_calls59 = []
_orig_del59 = _prov_exp.um.delete_user
_orig_ge59 = _prov_exp.um.get_user_expiry
_orig_gs59 = _prov_exp.um.get_user_start
_orig_gp59 = _prov_exp.um.get_user_password
_prov_exp.um.delete_user = lambda _sid, _uname: _del_calls59.append((_sid, _uname))
_prov_exp.um.get_user_expiry = lambda *a: None
_prov_exp.um.get_user_start = lambda *a: None
_prov_exp.um.get_user_password = lambda *a: None
try:
    _upd, _q = _fake_cb(f"adm:accdelok:{_ac_del59}", tg=2001)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:accdelok:{_ac_del59}", 2001))
    _sup_del_txt = str(_q.edit_message_text.call_args.args[0])
    with SessionLocal() as db:
        _still59 = db.get(UserAccount, _ac_del59) is not None
    _upd, _q = _fake_cb(f"adm:acc:{_ac_del59}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:acc:{_ac_del59}", 111))
    _page59_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    _upd, _q = _fake_cb(f"adm:accdel:{_ac_del59}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:accdel:{_ac_del59}", 111))
    _confirm59_txt = str(_q.edit_message_text.call_args.args[0])
    _confirm59_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    _upd, _q = _fake_cb(f"adm:accdelok:{_ac_del59}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:accdelok:{_ac_del59}", 111))
    _done59_txt = str(_q.edit_message_text.call_args.args[0])
finally:
    _prov_exp.um.delete_user = _orig_del59
    _prov_exp.um.get_user_expiry = _orig_ge59
    _prov_exp.um.get_user_start = _orig_gs59
    _prov_exp.um.get_user_password = _orig_gp59
with SessionLocal() as db:
    _gone59 = db.get(UserAccount, _ac_del59) is None
check("حذف اکانت فقط مدیر اصلی: پشتیبان رد می‌شود، مدیر اصلی با تأیید حذف می‌کند و اکانت از دیتابیس و MikroTik می‌رود",
      "فقط برای مدیر اصلی" in _sup_del_txt and _still59
      and f"adm:accdel:{_ac_del59}" in _page59_cbs
      and "قابل برگشت نیست" in _confirm59_txt
      and f"adm:accdelok:{_ac_del59}" in _confirm59_cbs
      and "حذف شد" in _done59_txt and _gone59
      and _del_calls59 == [(server_id, "todelacc59")])
with SessionLocal() as db:
    db.add(UserAccount(user_id=None, username="todelacc59b", password_encrypted="",
                       server_id=server_id, status="active", is_imported=True))
    db.commit()
    _ac_del59b = db.query(UserAccount).filter_by(username="todelacc59b").first().id
def _raise_del59(_sid, _uname):
    raise _prov_exp.MikroTikClientError("سرور در دسترس نیست")
_prov_exp.um.delete_user = _raise_del59
try:
    _upd, _q = _fake_cb(f"adm:accdelok:{_ac_del59b}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:accdelok:{_ac_del59b}", 111))
    _fail59_txt = str(_q.edit_message_text.call_args.args[0])
finally:
    _prov_exp.um.delete_user = _orig_del59
with SessionLocal() as db:
    _acc59b = db.get(UserAccount, _ac_del59b)
    _keep59 = _acc59b is not None
    if _acc59b:
        db.delete(_acc59b)
        db.commit()
check("خطای MikroTik هنگام حذف: اکانت در دیتابیس می‌ماند و پیام خطا نشان داده می‌شود",
      "حذف اکانت انجام نشد" in _fail59_txt and _keep59)

print("== حذف اکانت کاربر از کارت کاربر برای مدیر اصلی (نسخه 1.3.60) ==")
with SessionLocal() as db:
    _u60 = User(telegram_id=889901, first_name="کاربر حذف تست")
    db.add(_u60)
    db.commit()
    _u60_id = _u60.id
    db.add(UserAccount(user_id=_u60_id, username="useracc60", password_encrypted="",
                       server_id=server_id, status="active"))
    db.commit()
    _acc60 = db.query(UserAccount).filter_by(username="useracc60").first().id
_upd, _q = _fake_cb(f"adm:user:{_u60_id}", tg=111)
_asyncio.run(_adm_h._show_user_card(_upd, 111, _u60_id))
_cbs60_super = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
_upd, _q = _fake_cb(f"adm:user:{_u60_id}", tg=2001)
_asyncio.run(_adm_h._show_user_card(_upd, 2001, _u60_id))
_cbs60_sup = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
check("کنار اکانت کاربر در کارت کاربر دکمه حذف هست و فقط مدیر اصلی آن را می‌بیند",
      f"adm:accdel:{_acc60}" in _cbs60_super and f"adm:acc:{_acc60}" in _cbs60_super
      and f"adm:accdel:{_acc60}" not in _cbs60_sup)
_del_calls60 = []
_orig_del60 = _prov_exp.um.delete_user
_prov_exp.um.delete_user = lambda _sid, _uname: _del_calls60.append((_sid, _uname))
try:
    _res60 = _prov_exp.delete_account_for_admin(_acc60, 111)
finally:
    _prov_exp.um.delete_user = _orig_del60
with SessionLocal() as db:
    _gone60 = db.get(UserAccount, _acc60) is None
check("حذف اکانت کاربر: از MikroTik حذف و مالک برای بازگشت به کارت کاربر برگردانده می‌شود",
      _res60["user_id"] == _u60_id and _res60["username"] == "useracc60" and _gone60
      and _del_calls60 == [(server_id, "useracc60")])

print("== ماندن در فهرست بعد از هر حذف برای حذف پشت سر هم (نسخه 1.3.61) ==")
with SessionLocal() as db:
    _u61 = User(telegram_id=889902, first_name="کاربر حذف پیاپی")
    db.add(_u61)
    db.commit()
    _u61_id = _u61.id
    db.add(UserAccount(user_id=_u61_id, username="useracc61a", password_encrypted="",
                       server_id=server_id, status="active"))
    db.add(UserAccount(user_id=_u61_id, username="useracc61b", password_encrypted="",
                       server_id=server_id, status="active"))
    db.commit()
    _acc61a = db.query(UserAccount).filter_by(username="useracc61a").first().id
    _acc61b = db.query(UserAccount).filter_by(username="useracc61b").first().id
_del_calls61 = []
_orig_del61 = _prov_exp.um.delete_user
_prov_exp.um.delete_user = lambda _sid, _uname: _del_calls61.append((_sid, _uname))
try:
    _upd, _q = _fake_cb(f"adm:accdelok:{_acc61a}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:accdelok:{_acc61a}", 111))
    _after61_txt = str(_q.edit_message_text.call_args.args[0])
    _after61_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
finally:
    _prov_exp.um.delete_user = _orig_del61
with SessionLocal() as db:
    _gone61a = db.get(UserAccount, _acc61a) is None
    _acc61b_row = db.get(UserAccount, _acc61b)
    if _acc61b_row:
        db.delete(_acc61b_row)
        db.commit()
check("بعد از حذف، هیچ پیام موفقیتی نمی‌آید و مستقیم فهرست اکانت‌های کاربر با دکمه حذف بعدی می‌آید",
      "👤 کاربر:" in _after61_txt and "حذف شد" not in _after61_txt
      and "👤 اکانت‌ها:" in _after61_txt
      and f"adm:accdel:{_acc61b}" in _after61_cbs
      and f"adm:accdel:{_acc61a}" not in _after61_cbs
      and _gone61a and _del_calls61 == [(server_id, "useracc61a")])

print("== فهرست اکانت‌های هر محصول و حذف از همان فهرست (نسخه 1.3.63) ==")
_prod63 = admin_service.create_product({"name": "محصول اکانت‌ها تست", "price": 1000,
                                        "duration_days": 30, "volume_bytes": 0})
with SessionLocal() as db:
    _u63 = User(telegram_id=889903, first_name="کاربر محصول تست")
    db.add(_u63)
    db.commit()
    _u63_id = _u63.id
    db.add(UserAccount(user_id=_u63_id, username="prodacc63a", password_encrypted="",
                       server_id=server_id, product_id=_prod63.id, status="active"))
    db.add(UserAccount(user_id=None, username="prodacc63b", password_encrypted="",
                       server_id=server_id, product_id=_prod63.id, status="active"))
    db.add(UserAccount(user_id=None, username="otherprod63", password_encrypted="",
                       server_id=server_id, product_id=None, status="active"))
    db.commit()
    _acc63a = db.query(UserAccount).filter_by(username="prodacc63a").first().id
    _acc63b = db.query(UserAccount).filter_by(username="prodacc63b").first().id
    _acc63c = db.query(UserAccount).filter_by(username="otherprod63").first().id
_upd, _q = _fake_cb(f"adm:prod:{_prod63.id}", tg=111)
_asyncio.run(_adm_h._show_product_detail(_upd, 111, _prod63.id))
_detail63_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
_upd, _q = _fake_cb(f"adm:prodaccs:{_prod63.id}:1", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    f"adm:prodaccs:{_prod63.id}:1", 111))
_list63_txt = str(_q.edit_message_text.call_args.args[0])
_list63_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
_upd, _q = _fake_cb(f"adm:prodaccs:{_prod63.id}:1", tg=2001)
_asyncio.run(_adm_h._show_product_accounts_admin(_upd, 2001, _prod63.id, 1))
_list63_sup_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
check("از صفحه محصول فهرست همه اکانت‌هایش باز می‌شود و دکمه حذف فقط مدیر اصلی دارد",
      f"adm:prodaccs:{_prod63.id}:1" in _detail63_cbs
      and "prodacc63a" in _list63_txt and "prodacc63b" in _list63_txt
      and "otherprod63" not in _list63_txt
      and f"adm:prodaccdel:{_acc63a}:{_prod63.id}:1" in _list63_cbs
      and not any(c.startswith("adm:prodaccdel:") for c in _list63_sup_cbs))
_del_calls63 = []
_orig_del63 = _prov_exp.um.delete_user
_prov_exp.um.delete_user = lambda _sid, _uname: _del_calls63.append((_sid, _uname))
try:
    _upd, _q = _fake_cb(f"adm:prodaccdel:{_acc63a}:{_prod63.id}:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:prodaccdel:{_acc63a}:{_prod63.id}:1", 111))
    _confirm63_txt = str(_q.edit_message_text.call_args.args[0])
    _confirm63_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    _upd, _q = _fake_cb(f"adm:prodaccdelok:{_acc63a}:{_prod63.id}:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:prodaccdelok:{_acc63a}:{_prod63.id}:1", 111))
    _after63_txt = str(_q.edit_message_text.call_args.args[0])
    _after63_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
finally:
    _prov_exp.um.delete_user = _orig_del63
with SessionLocal() as db:
    _gone63a = db.get(UserAccount, _acc63a) is None
    for _clean_id in (_acc63b, _acc63c):
        _clean_row = db.get(UserAccount, _clean_id)
        if _clean_row:
            db.delete(_clean_row)
    db.commit()
admin_service.delete_product(_prod63.id)
check("حذف از فهرست محصول: با تأیید حذف می‌شود و مستقیم همان فهرست (با اکانت بعدی) می‌آید",
      "قابل برگشت نیست" in _confirm63_txt
      and f"adm:prodaccdelok:{_acc63a}:{_prod63.id}:1" in _confirm63_cbs
      and "prodacc63a" not in _after63_txt and "prodacc63b" in _after63_txt
      and f"adm:prodaccdel:{_acc63b}:{_prod63.id}:1" in _after63_cbs
      and _gone63a and _del_calls63 == [(server_id, "prodacc63a")])

print("== حذف سفارش برای مدیر اصلی (نسخه 1.3.64) ==")
from app.models import Payment as _Payment64
_prod64 = admin_service.create_product({"name": "محصول سفارش تست", "price": 2000,
                                        "duration_days": 30, "volume_bytes": 0})
with SessionLocal() as db:
    _u64 = User(telegram_id=889904, first_name="کاربر سفارش تست")
    db.add(_u64)
    db.commit()
    _u64_id = _u64.id
    _o64a = Order(user_id=_u64_id, product_id=_prod64.id, amount=2000,
                  payment_method="card", status="completed")
    db.add(_o64a)
    db.commit()
    _o64a_id = _o64a.id
    db.add(UserAccount(user_id=_u64_id, username="ordacc64", password_encrypted="",
                       server_id=server_id, product_id=_prod64.id,
                       order_id=_o64a_id, status="active"))
    db.add(_Payment64(order_id=_o64a_id, method="card", amount=2000, status="paid"))
    db.add(Commission(order_id=_o64a_id, type="seller", rate=1.0, amount=100))
    _o64b = Order(user_id=_u64_id, product_id=_prod64.id, amount=2000,
                  payment_method="wallet", status="pending")
    db.add(_o64b)
    db.commit()
    _o64b_id = _o64b.id
    _acc64 = db.query(UserAccount).filter_by(username="ordacc64").first().id
_upd, _q = _fake_cb(f"adm:prod:{_prod64.id}", tg=111)
_asyncio.run(_adm_h._show_product_detail(_upd, 111, _prod64.id))
_detail64_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
_upd, _q = _fake_cb(f"adm:prodords:{_prod64.id}:1", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    f"adm:prodords:{_prod64.id}:1", 111))
_plist64_txt = str(_q.edit_message_text.call_args.args[0])
_plist64_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
_upd, _q = _fake_cb(f"adm:prodords:{_prod64.id}:1", tg=2001)
_asyncio.run(_adm_h._show_product_orders_admin(_upd, 2001, _prod64.id, 1))
_plist64_sup_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
check("سفارش‌های هر محصول در صفحه خودش می‌آیند و دکمه حذف سفارش فقط مدیر اصلی دارد",
      f"adm:prodords:{_prod64.id}:1" in _detail64_cbs
      and f"#{_o64a_id} —" in _plist64_txt and f"#{_o64b_id} —" in _plist64_txt
      and f"adm:prodorddel:{_o64a_id}:{_prod64.id}:1" in _plist64_cbs
      and not any(c.startswith("adm:prodorddel:") for c in _plist64_sup_cbs))
_upd, _q = _fake_cb(f"adm:prodorddelok:{_o64a_id}:{_prod64.id}:1", tg=2001)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    f"adm:prodorddelok:{_o64a_id}:{_prod64.id}:1", 2001))
_sup64_txt = str(_q.edit_message_text.call_args.args[0])
with SessionLocal() as db:
    _still64a = db.get(Order, _o64a_id) is not None
_upd, _q = _fake_cb(f"adm:prodorddel:{_o64a_id}:{_prod64.id}:1", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    f"adm:prodorddel:{_o64a_id}:{_prod64.id}:1", 111))
_confirm64_txt = str(_q.edit_message_text.call_args.args[0])
_confirm64_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
_upd, _q = _fake_cb(f"adm:prodorddelok:{_o64a_id}:{_prod64.id}:1", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    f"adm:prodorddelok:{_o64a_id}:{_prod64.id}:1", 111))
_after64_txt = str(_q.edit_message_text.call_args.args[0])
with SessionLocal() as db:
    _gone64a = db.get(Order, _o64a_id) is None
    _pay64 = db.query(_Payment64).filter_by(order_id=_o64a_id).count()
    _com64 = db.query(Commission).filter_by(order_id=_o64a_id).count()
    _acc64_row = db.get(UserAccount, _acc64)
_upd, _q = _fake_cb("adm:orders", tg=111)
_asyncio.run(_adm_h._show_orders_admin(_upd, 111, "all"))
_olist64_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
_upd, _q = _fake_cb(f"adm:orddelok:{_o64b_id}:all", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    f"adm:orddelok:{_o64b_id}:all", 111))
_after64b_txt = str(_q.edit_message_text.call_args.args[0])
with SessionLocal() as db:
    _gone64b = db.get(Order, _o64b_id) is None
    _acc64_row2 = db.get(UserAccount, _acc64)
    if _acc64_row2:
        db.delete(_acc64_row2)
    db.commit()
_prod64_del = admin_service.delete_product(_prod64.id)
check("حذف سفارش فقط مدیر اصلی با تأیید؛ وابسته‌ها پاک، اکانت می‌ماند و محصول بعدش قابل حذف می‌شود",
      "فقط برای مدیر اصلی" in _sup64_txt and _still64a
      and "حذف سفارش" in _confirm64_txt
      and f"adm:prodorddelok:{_o64a_id}:{_prod64.id}:1" in _confirm64_cbs
      and f"#{_o64a_id} —" not in _after64_txt and f"#{_o64b_id} —" in _after64_txt
      and _gone64a and _pay64 == 0 and _com64 == 0
      and _acc64_row is not None and _acc64_row.order_id is None
      and f"adm:orddel:{_o64b_id}:all" in _olist64_cbs
      and _gone64b and f"#{_o64b_id} —" not in _after64b_txt
      and _prod64_del is True and admin_service.get_product(_prod64.id) is None)

print("== پاک‌شدن سابقه چت برای همه مدیران در هر مرحله‌ای (نسخه‌های 1.3.65 و 1.3.100) ==")
admin_service.set_setting("admin_msg_ids:2001", "[]")
_common._TRACKED_MSG_IDS[2001] = [8101, 8102]
_upd, _q = _fake_cb("main", tg=2001)
_q.message.message_id = 8102
_ctx65 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_bot_main.button(_upd, _ctx65))
check("پشتیبان هم با «شروع مجدد» اول سابقه چتش پاک می‌شود (جز پیام جاری) بعد پنل را می‌گیرد",
      _ctx65.bot.delete_message.await_count == 1
      and _common.tracked_message_ids(2001) == [8102]
      and "پنل مدیریت" in str(_q.edit_message_text.call_args.args[0]))
_common._TRACKED_MSG_IDS.pop(2001, None)
def _text_upd65(_txt, _mid, _tg):
    return _NS(callback_query=None, effective_user=_NS(id=_tg),
                effective_chat=_NS(id=_tg),
                message=_NS(text=_txt, message_id=_mid, reply_text=_AMock()))
_common._TRACKED_MSG_IDS.pop(111, None)
admin_service.set_setting("admin_msg_ids:111", "[]")
_common._TRACKED_MSG_IDS[111] = [8201, 8202]
_ctx65b = _NS(user_data={"state": {"kind": "adm_tut_new", "os": "android",
                                   "step": 0, "buf": {}}}, bot=_AMock())
_asyncio.run(_bot_main.text_handler(_text_upd65("🏠 شروع مجدد", 8203, 111), _ctx65b))
_deleted65 = sorted(c.kwargs.get("message_id")
                    for c in _ctx65b.bot.delete_message.call_args_list)
check("مدیر اصلی وسط مرحله متنی با «شروع مجدد»: اول سابقه و مرحله پاک، بعد پنل اجرا می‌شود",
      _deleted65 == [8201, 8202, 8203] and _ctx65b.user_data == {}
      and _ctx65b.bot.send_message.await_count >= 1)
admin_service.set_setting("admin_msg_ids:111", "[]")
_common._TRACKED_MSG_IDS[111] = [8301]
_ctx65c = _NS(user_data={}, bot=_AMock())
_asyncio.run(_bot_main.text_handler(_text_upd65("🛠 پنل مدیریت", 8302, 111), _ctx65c))
_deleted65c = sorted(c.kwargs.get("message_id")
                     for c in _ctx65c.bot.delete_message.call_args_list)
check("مدیر اصلی بدون مرحله هم با «پنل مدیریت»: اول سابقه پاک، بعد پنل اجرا می‌شود",
      _deleted65c == [8301, 8302]
      and _ctx65c.bot.send_message.await_count >= 1)
_ctx65d = _NS(user_data={}, bot=_AMock())
_asyncio.run(_bot_main.text_handler(_text_upd65("🏠 شروع مجدد", 8401, 888090), _ctx65d))
check("کاربر عادی با متن «شروع مجدد» هیچ پاک‌سازی یا پنلی نمی‌گیرد",
      _ctx65d.bot.send_message.await_count == 0
      and _ctx65d.bot.delete_message.await_count == 0)
_common._TRACKED_MSG_IDS.pop(111, None)
admin_service.set_setting("admin_msg_ids:111", "[]")
_app65 = build_application()
check("همه پیام‌های ارسالی ربات در چت مدیر اصلی برای پاک‌سازی ردیابی می‌شوند",
      type(_app65.bot).__name__ == "_TrackingExtBot"
      and "send_message" in type(_app65.bot).__dict__)

print("== لیست کاربران به تفکیک میکروتیک و ربات + حذف کامل (نسخه 1.3.66) ==")
_prod66 = admin_service.create_product({"name": "محصول میکروتیک تست", "price": 3000,
                                       "duration_days": 30, "volume_bytes": 0})
with SessionLocal() as db:
    _u66 = User(telegram_id=889906, first_name="کاربر میکروتیک تست")
    db.add(_u66)
    db.commit()
    _u66_id = _u66.id
    db.add(UserAccount(user_id=_u66_id, username="mktbot66a", password_encrypted="",
                       server_id=server_id, product_id=_prod66.id, status="active"))
    # اکانت ایمپورت‌شده قبلی از میکروتیک: بدون مالک در ربات ثبت شده است
    db.add(UserAccount(user_id=None, username="mktimp66b", password_encrypted="",
                       server_id=server_id, product_id=None, status="active",
                       is_imported=True))
    db.commit()
    _acc66a = db.query(UserAccount).filter_by(username="mktbot66a").first().id
    _acc66b = db.query(UserAccount).filter_by(username="mktimp66b").first().id
    _o66 = Order(user_id=_u66_id, product_id=_prod66.id, amount=3000,
                 payment_method="card", status="completed", account_id=_acc66a)
    db.add(_o66)
    db.commit()
    _ord66_id = _o66.id
_mkt66_users = [
    {"source": "user-manager", "username": "mktbot66a", "disabled": False, "shared_users": 2},
    {"source": "user-manager", "username": "mktimp66b", "disabled": True, "shared_users": 1},
    {"source": "ppp-secret", "username": "mktimp66b", "disabled": False},
    {"source": "user-manager", "username": "mktonly66c", "disabled": False, "shared_users": 3},
    {"source": "ppp-secret", "username": "mktonly66c", "disabled": False},
]
_del_calls66 = []
_orig_fetch66 = _prov_exp.um.fetch_existing_users
_orig_del66 = _prov_exp.um.delete_user


def _fetch66(_sid):
    return (list(_mkt66_users), [])


def _del66(_sid, _uname):
    _del_calls66.append((_sid, _uname))
    _mkt66_users[:] = [u for u in _mkt66_users
                       if str(u.get("username")) != str(_uname)]


_prov_exp.um.fetch_existing_users = _fetch66
_prov_exp.um.delete_user = _del66
try:
    _upd, _q = _fake_cb("adm:userssplit", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        "adm:userssplit", 111))
    _split66_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    _upd, _q = _fake_cb("adm:userssplit", tg=2001)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        "adm:userssplit", 2001))
    _split66_sup_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    check("صفحه تفکیک کاربران: مدیر اصلی هر دو بخش ربات و میکروتیک را می‌بیند، پشتیبان فقط ربات",
          "adm:users" in _split66_cbs and "adm:mktusers" in _split66_cbs
          and "adm:users" in _split66_sup_cbs and "adm:mktusers" not in _split66_sup_cbs)

    _upd, _q = _fake_cb("adm:mktusers", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        "adm:mktusers", 111))
    _srv66_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    _upd, _q = _fake_cb("adm:mktusers", tg=2001)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        "adm:mktusers", 2001))
    _srv66_sup_txt = str(_q.edit_message_text.call_args.args[0])
    _srv66_sup_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    check("انتخاب سرور میکروتیک فقط برای مدیر اصلی است",
          f"adm:mktlist:{server_id}:1:all" in _srv66_cbs
          and "فقط برای مدیر اصلی" in _srv66_sup_txt
          and not any(c.startswith("adm:mktlist:") for c in _srv66_sup_cbs))

    _prov_exp.list_mikrotik_users_for_admin(server_id, live=True)  # ایمپورت سینک روزانه شبیه‌سازی شود تا فهرست از دیتابیس بیاید
    _upd, _q = _fake_cb(f"adm:mktlist:{server_id}:1:q_mkt", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:mktlist:{server_id}:1:q_mkt", 111))
    _list66_txt = str(_q.edit_message_text.call_args.args[0])
    _list66_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    _upd, _q = _fake_cb(f"adm:mktlist:{server_id}:1:q_mkt", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:mktlist:{server_id}:1:q_mkt", 111))
    _only66_txt = str(_q.edit_message_text.call_args.args[0])
    _only66_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    check("لیست میکروتیک از دیتابیس یکدست است: کاربر سابقاً فقط‌میکروتیک هم اکانت ربات است و برچسب تفکیک ندارد (نسخه 1.3.122/1.3.179)",
          "در ربات (آخرین سینک روزانه):" in _list66_txt
          and "(3 کاربر)" in _list66_txt
          and "مالک تلگرام: 889906" in _list66_txt
          and "بدون مالک (ایمپورت‌شده)" not in _list66_txt
          and "فقط میکروتیک" not in _list66_txt
          and "منبع: User Manager" in _list66_txt
          and f"adm:mktdel:{server_id}:1:q_mkt:0" in _list66_cbs
          and f"adm:mktdel:{server_id}:1:q_mkt:2" in _list66_cbs
          and f"adm:acc:{_acc66a}" in _list66_cbs
          and "mktonly66c" in _only66_txt and "mktbot66a" in _only66_txt
          and f"adm:mktlist:{server_id}:1:onlymk" not in _list66_cbs)

    _upd, _q = _fake_cb(f"adm:mktdel:{server_id}:1:q_mkt:0", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:mktdel:{server_id}:1:q_mkt:0", 111))
    _confirm66_txt = str(_q.edit_message_text.call_args.args[0])
    _confirm66_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
    _upd, _q = _fake_cb(f"adm:mktdelok:{server_id}:1:q_mkt:0", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:mktdelok:{server_id}:1:q_mkt:0", 111))
    _after66_txt = str(_q.edit_message_text.call_args.args[0])
    with SessionLocal() as db:
        _gone66a = db.get(UserAccount, _acc66a) is None
        _ord66_row = db.get(Order, _ord66_id)
        _ord66_link = _ord66_row.account_id if _ord66_row else "gone"
    check("حذف کامل کاربر ربات از لیست میکروتیک: از میکروتیک و دیتابیس پاک، برگشت مستقیم به همان لیست",
          "mktbot66a" in _confirm66_txt and "حذف کامل" in _confirm66_txt
          and f"adm:mktdelok:{server_id}:1:q_mkt:0" in _confirm66_cbs
          and "کاربران میکروتیک" in _after66_txt and "mktbot66a" not in _after66_txt
          and "mktimp66b" in _after66_txt
          and _gone66a and _ord66_link is None
          and _del_calls66 == [(server_id, "mktbot66a")])

    _upd, _q = _fake_cb(f"adm:mktdel:{server_id}:1:q_mkt:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:mktdel:{server_id}:1:q_mkt:1", 111))
    _upd, _q = _fake_cb(f"adm:mktdelok:{server_id}:1:q_mkt:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:mktdelok:{server_id}:1:q_mkt:1", 111))
    _after66b_txt = str(_q.edit_message_text.call_args.args[0])
    check("حذف کاربر سابقاً فقط‌میکروتیک (حالا اکانت ربات) از همان لیست واحد کامل انجام می‌شود",
          "mktonly66c" not in _after66b_txt and "mktimp66b" in _after66b_txt
          and _del_calls66 == [(server_id, "mktbot66a"), (server_id, "mktonly66c")])

    _upd, _q = _fake_cb(f"adm:mktdelok:{server_id}:1:q_mkt:0", tg=2001)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:mktdelok:{server_id}:1:q_mkt:0", 2001))
    _sup66_txt = str(_q.edit_message_text.call_args.args[0])
    check("پشتیبان نمی‌تواند از لیست میکروتیک حذف کند",
          "⛔" in _sup66_txt and len(_del_calls66) == 2)

    def _del66_err(_sid, _uname):
        raise _MtErr("قطع اتصال به سرور")

    _prov_exp.um.delete_user = _del66_err
    try:
        _upd, _q = _fake_cb(f"adm:mktdelok:{server_id}:1:q_mkt:0", tg=111)
        _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                            f"adm:mktdelok:{server_id}:1:q_mkt:0", 111))
        _err66_txt = str(_q.edit_message_text.call_args.args[0])
    finally:
        _prov_exp.um.delete_user = _del66
    with SessionLocal() as db:
        _still66b = db.get(UserAccount, _acc66b) is not None
    check("خطای میکروتیک هنگام حذف کامل: اکانت ایمپورت‌شده در ربات دست‌نخورده می‌ماند",
          "حذف انجام نشد" in _err66_txt and "قطع اتصال به سرور" in _err66_txt
          and _still66b and len(_del_calls66) == 2)
finally:
    _prov_exp.um.fetch_existing_users = _orig_fetch66
    _prov_exp.um.delete_user = _orig_del66
with SessionLocal() as db:
    _clean66b = db.get(UserAccount, _acc66b)
    if _clean66b:
        db.delete(_clean66b)
    _clean66o = db.get(Order, _ord66_id)
    if _clean66o:
        db.delete(_clean66o)
    _clean66u = db.get(User, _u66_id)
    if _clean66u:
        db.delete(_clean66u)
    db.commit()
admin_service.delete_product(_prod66.id)


print("== دکمه آموزش نباید متن توضیح باشد (نسخه 1.3.67) ==")
_tut67a = admin_service.create_tutorial(
    "linux", "این خط اول توضیح طولانی آموزش اتصال لینوکس است",
    "این خط اول توضیح طولانی آموزش اتصال لینوکس است\nخط دوم بدنه آموزش لینوکس",
    media_type="text")
_tut67b = admin_service.create_tutorial(
    "linux", "توضیح دوم آموزش لینوکس برای اتصال",
    "توضیح دوم آموزش لینوکس برای اتصال\nبدنه دوم", media_type="text")
_upd, _q = _fake_cb("tut:linux", tg=1002)
_asyncio.run(_usr_h._show_tutorials_list(_upd, _NS(user_data={}, bot=_AMock()), "linux"))
_markup67 = _q.edit_message_text.call_args.kwargs["reply_markup"]
_btns67 = [b.text for _row in _markup67.inline_keyboard for b in _row
           if b.callback_data and b.callback_data.startswith("tutshow:")]
_cbs67 = [b.callback_data for _row in _markup67.inline_keyboard for b in _row
          if b.callback_data]
check("روی دکمه‌های آموزش متن توضیح نمی‌آید؛ فقط برچسب کوتاه «مشاهده آموزش» (شماره‌دار)",
      _btns67 == ["🎬 مشاهده آموزش 1", "🎬 مشاهده آموزش 2"]
      and f"tutshow:{_tut67a.id}" in _cbs67 and f"tutshow:{_tut67b.id}" in _cbs67
      and not any("توضیح" in _b for _b in _btns67))
admin_service.delete_tutorial(_tut67b.id)
_upd, _q = _fake_cb("tut:linux", tg=1002)
_asyncio.run(_usr_h._show_tutorials_list(_upd, _NS(user_data={}, bot=_AMock()), "linux"))
check("با یک آموزش برای سیستم‌عامل مرحله «مشاهده آموزش» حذف شده و مستقیم آموزش نمایش داده می‌شود",
      str(_q.edit_message_text.call_args.args[0]).startswith(
          "این خط اول توضیح طولانی آموزش اتصال لینوکس است")
      and f"tutshow:{_tut67a.id}" not in str(_q.edit_message_text.call_args.kwargs["reply_markup"]))
_upd, _q = _fake_cb(f"tutshow:{_tut67a.id}", tg=1002)
_asyncio.run(_usr_h._show_tutorial(_upd, _NS(user_data={}, bot=_AMock()), _tut67a.id))
check("بعد از لمس دکمه، توضیح کامل آموزش نمایش داده می‌شود",
      str(_q.edit_message_text.call_args.args[0]).startswith(
          "این خط اول توضیح طولانی آموزش اتصال لینوکس است"))
admin_service.delete_tutorial(_tut67a.id)


print("== نمایش مستقیم آموزش با انتخاب سیستم‌عامل (نسخه 1.3.68) ==")
_tut68 = admin_service.create_tutorial(
    "linux", "آموزش ویدئویی لینوکس", "بدنه ویدئوی لینوکس",
    media_type="video", file_id="VID68")
_upd, _q = _fake_cb("tut:linux", tg=1002)
_ctx68 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h._show_tutorials_list(_upd, _ctx68, "linux"))
_ph68_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
_vid68_cbs = _markup_cbs(_ctx68.bot.send_video.call_args.kwargs["reply_markup"])
check("با لمس سیستم‌عامل ویدئوی مرتبط مستقیم نمایش داده می‌شود (بدون مرحله «مشاهده آموزش»)",
      _ctx68.bot.send_video.await_count == 1
      and _ctx68.bot.send_video.call_args.kwargs["caption"] == "بدنه ویدئوی لینوکس"
      and not any(c.startswith("tutshow:") for c in _ph68_cbs)
      and "tutorials" in _vid68_cbs)
_tut68b = admin_service.create_tutorial(
    "linux", "آموزش دوم لینوکس", "بدنه آموزش دوم لینوکس", media_type="text")
_upd, _q = _fake_cb(f"tutshow:{_tut68.id}", tg=1002)
_ctx68b = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h._show_tutorial(_upd, _ctx68b, _tut68.id))
_vid68b_cbs = _markup_cbs(_ctx68b.bot.send_video.call_args.kwargs["reply_markup"])
check("با چند آموزش برای سیستم‌عامل، بازگشت از ویدئو به فهرست همان سیستم‌عامل است",
      "tut:linux" in _vid68b_cbs)
admin_service.delete_tutorial(_tut68.id)
admin_service.delete_tutorial(_tut68b.id)


print("== باقی‌ماندن فایل کانفیگ بعد از شروع مجدد (نسخه 1.3.69) ==")
from telegram.error import BadRequest as _BR69


def _fake_uneditable_query69(_with_doc):
    _msg69 = _NS(chat=_NS(id=1002), message_id=6901,
                 document=_NS(file_name="user69.ovpn") if _with_doc else None,
                 reply_text=_AMock(return_value=_NS(message_id=6902)),
                 delete=_AMock())
    return (_NS(from_user=_NS(id=1002), message=_msg69,
                edit_message_text=_AMock(
                    side_effect=_BR69("message can't be edited"))), _msg69)


_q69, _m69 = _fake_uneditable_query69(True)
_asyncio.run(_common.safe_edit(_q69, "منوی اصلی", reply_markup="KB"))
check("با «شروع مجدد» روی فایل کانفیگ، پیام تازه می‌آید ولی فایل کانفیگ حذف نمی‌شود",
      _m69.reply_text.await_count == 1 and _m69.delete.await_count == 0)
_q69b, _m69b = _fake_uneditable_query69(False)
_asyncio.run(_common.safe_edit(_q69b, "متن پنل", reply_markup="KB"))
check("پیام غیرفایلیِ غیرقابل ویرایش مثل قبل با پیام تازه جایگزین و حذف می‌شود",
      _m69b.reply_text.await_count == 1 and _m69b.delete.await_count == 1)


print("== دکمه مشاهده رسید زیر اعلان رسید جدید (نسخه 1.3.70) ==")
_prod70 = admin_service.create_product({"name": "محصول رسید تست", "price": 5000,
                                       "duration_days": 30, "volume_bytes": 0})
with SessionLocal() as db:
    _u70 = User(telegram_id=889907, first_name="کاربر رسید تست")
    db.add(_u70)
    db.commit()
    _u70_id = _u70.id
    _o70 = Order(user_id=_u70_id, product_id=_prod70.id, amount=5000,
                 payment_method="card", status="awaiting_receipt")
    db.add(_o70)
    db.commit()
    _o70_id = _o70.id
_upd70 = _NS(message=_NS(from_user=_NS(id=889907), photo=[_NS(file_id="PH70")],
                        reply_text=_AMock()))
_ctx70 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_bot_main.receipt_handler(_upd70, _ctx70))
_notif70 = [c for c in _ctx70.bot.send_message.call_args_list
            if c.kwargs.get("chat_id") == 111]
_txt70 = _notif70[0].kwargs["text"] if _notif70 else ""
_btns70 = ([(b.text, b.callback_data)
            for _row in _notif70[0].kwargs["reply_markup"].inline_keyboard
            for b in _row] if _notif70 else [])
check("زیر اعلان رسید جدید دکمه «مشاهده رسیدها» هست و متن آدرس‌دهی حذف شده",
      bool(_notif70) and _txt70.startswith(f"🧾 رسید جدید برای سفارش #{_o70_id} ثبت شد.")
      and "محصول رسید تست" in _txt70 and _common.rial(5000) in _txt70
      and "مراجعه کنید" not in _txt70
      and ("🧾 مشاهده رسیدها", "adm_receipts") in _btns70)
_upd, _q = _fake_cb("adm_receipts", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    "adm_receipts", 111))
_list70_txt = str(_q.edit_message_text.call_args.args[0])
_list70_cbs = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
with SessionLocal() as db:
    _rc70 = db.query(_PaymentReceipt).filter_by(order_id=_o70_id).first()
    _rc70_id = _rc70.id if _rc70 else None
check("با زدن دکمه، فهرست رسیدهای در انتظار باز می‌شود",
      "رسیدهای در انتظار" in _list70_txt
      and _rc70_id is not None and f"receipt:{_rc70_id}:a" in _list70_cbs)
with SessionLocal() as db:
    _rc70 = db.query(_PaymentReceipt).filter_by(order_id=_o70_id).first()
    if _rc70:
        db.delete(_rc70)
    _oo70 = db.get(Order, _o70_id)
    if _oo70:
        db.delete(_oo70)
    _uu70 = db.get(User, _u70_id)
    if _uu70:
        db.delete(_uu70)
    db.commit()
admin_service.delete_product(_prod70.id)


print("== نصب روی کانتینر MikroTik: اجبار IPv4 (نسخه 1.3.71) ==")
check("install.sh برای کانتینر MikroTik، apt را روی IPv4 اجبار می‌کند تا روی IPv6 هنگ نکند",
      'Acquire::ForceIPv4 "true"' in _inst_src and "99vpn-bot-force-ipv4" in _inst_src)
check("روش دانلود مستقیم با curl -4 و تایم‌اوت به فایل دانلود می‌کند (نه pipe کور به bash)",
      "curl -4 -fsSL --connect-timeout 15 --retry 3 -o /tmp/install.sh" in _inst_src
      and "curl -4 -fsSL --connect-timeout 15 --retry 3 -o /tmp/install.sh" in _readme_src)


print("== نمایش ورودی توکن/آیدی هنگام نصب (نسخه 1.3.72) ==")
check("توکن هنگام نصب مخفی ولی با نقطه نمایش داده می‌شود تا کاربر تایپ‌کردنش را ببیند",
      "read -r -n1 -s" in _inst_src and "printf '•'" in _inst_src
      and "stty echo" in _inst_src)
check("apt اول عادی (IPv6/دوگانه) با تایم‌اوت تلاش می‌شود و IPv4 فقط فالبک است؛ کانفیگ اجبار قبلی پاک می‌شود",
      "rm -f /etc/apt/apt.conf.d/99vpn-bot-force-ipv4" in _inst_src
      and "timeout 180" in _inst_src and 'Acquire::ForceIPv4 "true"' in _inst_src)
check("بعد از دریافت توکن و آیدی مدیر، تأیید نمایشی چاپ می‌شود",
      "Bot token received" in _inst_src and "Super admin ID:" in _inst_src)


print("== نصب روی IPv6 و IPv4 هر دو (نسخه 1.3.73) ==")
check("دانلود install.sh اول مسیر عادی (IPv6/دوگانه) و در صورت خطا IPv4 را امتحان می‌کند",
      "|| curl -4 -fsSL" in _inst_src and "|| curl -4 -fsSL" in _readme_src)
check("apt روی IPv6-only با اجبار قبلی IPv4 مسدود نمی‌شود (کانفیگ قبلی پاک و فالبک با تایم‌اوت)",
      "rm -f /etc/apt/apt.conf.d/99vpn-bot-force-ipv4" in _inst_src
      and "APT_TIMEOUT" in _inst_src)


print("== شرایط شبکه در همه روش‌های نصب (نسخه 1.3.74) ==")
with open(os.path.join(os.path.dirname(__file__), "..", "Dockerfile"), encoding="utf-8") as _f:
    _dockerfile_src = _f.read()
check("Dockerfile هم اول apt عادی (IPv6/دوگانه) و در صورت خطا اجبار IPv4 را امتحان می‌کند",
      "timeout 180 apt-get update" in _dockerfile_src
      and 'Acquire::ForceIPv4 "true";' in _dockerfile_src
      and "99vpn-bot-force-ipv4" in _dockerfile_src)
check("git clone/pull داخل install.sh تایم‌اوت دارد تا روی شبکه خراب بی‌نهایت هنگ نکند",
      "GIT_TIMEOUT" in _inst_src and "timeout 600" in _inst_src)


print("== سوال‌های نصب به انگلیسی (نسخه 1.3.75) ==")
check("سوال‌های نصب (توکن و آیدی مدیر) انگلیسی‌اند تا در ترمینال‌های ساده خوانا باشند",
      'ask_value "Telegram bot token from @BotFather: "' in _inst_src
      and 'ask_value "Super admin Telegram numeric ID (comma-separated): "' in _inst_src
      and "Invalid bot token format" in _inst_src
      and "Invalid admin ID format" in _inst_src)


print("== آماده‌بودن متن فعلی برای ویرایش + دکمه بازگردانی به پیش‌فرض (نسخه 1.3.78) ==")
_orig_welcome78 = admin_service.get_message_text("welcome") or ""
admin_service.set_message_text("welcome", "")
_upd, _q = _fake_cb("adm:texts", tg=111)
_ctx78 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx78, "adm:texts", 111))
_body78 = str(_q.edit_message_text.call_args.args[0])
_btns78 = [(b.text, b.callback_data)
           for row in _q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
           for b in row]
_cbs78 = [c for _t, c in _btns78]
check("متن کامل هر سه متن ربات در خود بخش متن‌ها نمایش داده می‌شود",
      "به سامانه فروش سرویس OpenVPN خوش آمدید" in _body78
      and "فایل کانفیگ OpenVPN برای شما ارسال می‌شود" in _body78
      and "سامانه در حال تعمیرات است" in _body78)
check("دکمه ویرایش جدا در بخش متن‌های ربات نیست؛ ویرایش با دکمه نام هر متن است",
      all(f"adm:textedit:{k}" in _cbs78 for k in ("welcome", "help", "maintenance"))
      and not any(t == "✏️ ویرایش" for t, _c in _btns78)
      and not any(c.startswith("adm:textview:") for c in _cbs78))
_upd, _q = _fake_cb("adm:textedit:welcome", tg=111)
_ctx78 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx78, "adm:textedit:welcome", 111))
_prompt78 = str(_q.edit_message_text.call_args.args[0])
_eb78 = [(b.text, b.callback_data, getattr(b, "copy_text", None))
         for row in _q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
         for b in row]
check("صفحه ویرایش راه چسباندن متن فعلی در قسمت نوشتن را می‌گوید",
      (_ctx78.user_data.get("state") or {}).get("kind") == "adm_text_edit"
      and (_ctx78.user_data.get("state") or {}).get("key") == "welcome"
      and "کپی متن فعلی" in _prompt78 and "بچسبانید" in _prompt78 and "«-»" in _prompt78)
_copies78 = [ct.text for _t, _c, ct in _eb78 if ct is not None]
check("دکمه «کپی متن فعلی» متن فعلی را آماده چسباندن در قسمت نوشتن می‌کند",
      _copies78 == [_adm_h._effective_bot_text("welcome")[0]]
      and any(t == "📋 کپی متن فعلی" for t, _c, _ct in _eb78))
check("دکمه «بازگردانی به پیش‌فرض» در صفحه ویرایش هست",
      any("بازگردانی به پیش‌فرض" in t and c == "adm:textreset:welcome" for t, c, _ct in _eb78))
_upd, _q = _fake_cb("adm:textedit:help", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    "adm:textedit:help", 111))
_eb78h = [(b.text, getattr(b, "copy_text", None))
          for row in _q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
          for b in row]
_chunks78 = [ct.text for _t, ct in _eb78h if ct is not None]
check("متن بلند راهنما به بخش‌های کپی تقسیم می‌شود و چسباندنشان متن کامل را می‌سازد",
      len(_chunks78) >= 2
      and "".join(_chunks78) == _adm_h._effective_bot_text("help")[0]
      and all(len(ch.encode("utf-16-le")) // 2 <= 256 for ch in _chunks78))
_upd, _q = _fake_cb("adm:textedit:welcome", tg=111)
_ctx78 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx78, "adm:textedit:welcome", 111))
_sent78 = _send_adm_text(_ctx78, "🌹 خوش آمدید به سرویس تست {name}")
check("متن جدید چسبانده/ارسال‌شده از فلو ویرایش ذخیره می‌شود",
      admin_service.get_message_text("welcome") == "🌹 خوش آمدید به سرویس تست {name}"
      and _ctx78.user_data.get("state") is None
      and "به‌روزرسانی شد" in str(_sent78.message.reply_text.call_args.args[0]))
_upd, _q = _fake_cb("adm:texts", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), "adm:texts", 111))
_body2_78 = str(_q.edit_message_text.call_args.args[0])
check("بعد از ویرایش، متن جدید در خود بخش متن‌ها نمایش داده می‌شود",
      "به سرویس تست" in _body2_78 and "ویرایش‌شده" in _body2_78)
_ctx78 = _NS(user_data={"state": {"kind": "adm_text_edit", "key": "welcome"}}, bot=_AMock())
_upd, _q = _fake_cb("adm:textreset:welcome", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _ctx78, "adm:textreset:welcome", 111))
_body3_78 = str(_q.edit_message_text.call_args.args[0])
check("با دکمه «بازگردانی به پیش‌فرض» متن به پیش‌فرض برمی‌گردد و به فهرست متن‌ها برمی‌گردد",
      not (admin_service.get_message_text("welcome") or "")
      and "به پیش‌فرض ربات برگشت" in _body3_78
      and "به سامانه فروش سرویس OpenVPN خوش آمدید" in _body3_78
      and _ctx78.user_data.get("state") is None)
admin_service.set_message_text("welcome", "متن سفارشی تست")
_upd, _q = _fake_cb("adm:textedit:welcome", tg=111)
_ctx78 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd, _ctx78, "adm:textedit:welcome", 111))
_send_adm_text(_ctx78, "-")
check("روش قبلی با فرستادن «-» هم متن را به پیش‌فرض برمی‌گرداند",
      not (admin_service.get_message_text("welcome") or "")
      and _adm_h._effective_bot_text("welcome")[1] is False)
admin_service.set_message_text("welcome", "SENTINEL-TEXT-78")
_upd, _q = _fake_cb("adm:textreset:welcome", tg=1001)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    "adm:textreset:welcome", 1001))
check("کاربر عادی نمی‌تواند متن ربات را بازگردانی کند",
      admin_service.get_message_text("welcome") == "SENTINEL-TEXT-78")
admin_service.set_message_text("welcome", _orig_welcome78)
_upd, _q = _fake_cb("adm:texts", tg=1001)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()), "adm:texts", 1001))
check("کاربر عادی به بخش متن‌های ربات دسترسی ندارد",
      "adm:textedit:welcome" not in _markup_cbs(
          _q.edit_message_text.call_args.kwargs["reply_markup"]))


print("== نصب خودکار پیشنیازها در همه روش‌های نصب (نسخه 1.3.79) ==")
check("install.sh پیشنیازهای نصب‌نبوده (git/curl/ca-certificates/python) را خودکار با apt نصب می‌کند و اگر حاضر باشند apt اجرا نمی‌شود",
      'MISSING_PKGS=""' in _inst_src
      and 'command -v git >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS git"' in _inst_src
      and 'command -v curl >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS curl"' in _inst_src
      and "dpkg -s ca-certificates" in _inst_src
      and "dpkg -s python3-venv" in _inst_src
      and "--no-install-recommends $MISSING_PKGS" in _inst_src
      and "همه پیشنیازهای سیستمی" in _inst_src)
check("بررسی و نصب پیشنیازها در install.sh قبل از git clone/pull انجام می‌شود",
      _inst_src.index('MISSING_PKGS=""') < _inst_src.index('git clone "$REPO_URL"')
      and _inst_src.index('MISSING_PKGS=""') < _inst_src.index('git -C "$REPO_DIR" pull'))
check("openssh-server هم در install.sh فقط اگر نصب نباشد نصب می‌شود",
      "dpkg -s openssh-server >/dev/null 2>&1 || apt-get install -y -qq openssh-server" in _inst_src)
check("README: بوت‌استرپ خودکار پیشنیازها در هر چهار روش نصب هست (بدون apt دستی)",
      _readme_src.count("apt-get install -y git curl ca-certificates") >= 4
      and _readme_src.count("command -v git >/dev/null 2>&1 && command -v curl >/dev/null 2>&1") >= 4
      and "command -v docker >/dev/null 2>&1 ||" in _readme_src
      and "apt-get install -y git curl ca-certificates python3 python3-venv" in _readme_src
      and "روی سرور نیست اول نصبش کنید" not in _readme_src)
with open(os.path.join(os.path.dirname(__file__), "..", "Dockerfile"), encoding="utf-8") as _f:
    _dockerfile_src79 = _f.read()
check("Dockerfile: git هم داخل ایمیج موقع build خودکار با apt نصب می‌شود",
      "gcc libpq-dev git curl ca-certificates" in _dockerfile_src79)


print("== حذف شرط‌های دستی نصب و خودکارسازی کامل (نسخه 1.3.80) ==")
check("install.sh اگر resolv.conf nameserver نداشت DNS عمومی را خودکار قبل از apt اضافه می‌کند",
      "grep -q '^nameserver' /etc/resolv.conf" in _inst_src
      and "nameserver 8.8.8.8" in _inst_src and "nameserver 1.1.1.1" in _inst_src
      and _inst_src.index("grep -q '^nameserver'") < _inst_src.index("apt-get update -qq"))
check("install.sh اگر git clone گیر کند خودکار tarball را دانلود و باز می‌کند (عادی، سپس IPv4)",
      'REPO_TARBALL_URL="${REPO_URL%.git}/archive/refs/heads/main.tar.gz"' in _inst_src
      and 'curl -4 -fsSL --connect-timeout 15 --retry 3 -o "$_TGZ"' in _inst_src
      and 'tar -xzf "$_TGZ" -C "$REPO_DIR" --strip-components=1' in _inst_src
      and _inst_src.index('git clone "$REPO_URL"') < _inst_src.index("REPO_TARBALL_URL="))
check("tar هم در install.sh پیشنیاز خودکار است (برای فالبک tarball)",
      'command -v tar >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS tar"' in _inst_src)
check("README: یادداشت‌های دستی DNS/clone/download حذف شده‌اند",
      "اگر clone گیر کرد" not in _readme_src
      and "اگر دانلود گیر کرد" not in _readme_src
      and "نکته IPv4/IPv6 و کانتینر MikroTik" not in _readme_src)
check("README: رفع خودکار DNS در هر چهار روش نصب هست",
      _readme_src.count("grep -q '^nameserver' /etc/resolv.conf") == 4)
check("README: sudo/root خودکار تشخیص داده می‌شود (بدون دستور دستی کاربر)",
      'if [ "$(id -u)" -eq 0 ]; then ./install.sh; else sudo ./install.sh; fi' in _readme_src
      and 'if [ "$(id -u)" -eq 0 ]; then bash /tmp/install.sh; else sudo bash /tmp/install.sh; fi' in _readme_src)
check("README: اگر clone گیر کند دانلود tarball خودکار فالبک است",
      _readme_src.count("archive/refs/heads/main.tar.gz") >= 2
      and _readme_src.count("timeout 600 git clone") >= 2)


print("== یک‌تیکه و ۱۰۰٪ خودکارشدن روش Docker و دستی (نسخه 1.3.81) ==")
def _section81(_a, _b):
    return _readme_src.split(_a, 1)[1].split(_b, 1)[0]


_docker_sec81 = _section81("### روش الف) Docker Compose", "### روش ب)")
_manual_sec81 = _section81("### روش ب)", "### بستر اجرا")
check("روش Docker یک بلوک کد واحد دارد (نه دو تیکه)",
      _docker_sec81.count("```bash") == 1 and _docker_sec81.count("```") == 2)
check("روش دستی یک بلوک کد واحد دارد (نه دو تیکه)",
      _manual_sec81.count("```bash") == 1 and _manual_sec81.count("```") == 2)


def _bash_n81(_content, _name):
    import subprocess as _sp81
    import tempfile as _tf81
    with _tf81.NamedTemporaryFile("w", suffix=".sh", delete=False) as _f81:
        _f81.write(_content)
        _p81 = _f81.name
    try:
        return _sp81.run(["bash", "-n", _p81], capture_output=True).returncode == 0
    finally:
        os.unlink(_p81)


check("هر دو بلوک تک‌تیکه سینتکس bash معتبر دارند",
      _bash_n81(_docker_sec81.split("```bash", 1)[1].split("```", 1)[0], "docker")
      and _bash_n81(_manual_sec81.split("```bash", 1)[1].split("```", 1)[0], "manual"))
check("Docker: ساخت خودکار .env داخل همان یک بلوک است (پرسیدن فقط توکن و آیدی مدیر + کلید خودکار)",
      "cat > /tmp/vpn-docker-setup.sh <<'EOF'" in _docker_sec81
      and "Telegram bot token from @BotFather: " in _docker_sec81
      and "Super admin Telegram numeric ID (comma-separated): " in _docker_sec81
      and "openssl rand -base64 32" in _docker_sec81
      and "chmod 600 .env" in _docker_sec81
      and "docker compose up -d --build" in _docker_sec81)
check("روش دستی مستقیم install.sh را اجرا می‌کند (venv/.env/اجرای دائمی خودکار در یک بلوک)",
      'if [ "$(id -u)" -eq 0 ]; then bash /tmp/install.sh; else sudo bash /tmp/install.sh; fi' in _manual_sec81
      and "curl -4 -fsSL" in _manual_sec81)
check("دستورهای دستی قدیمی پرکردن .env و venv از README حذف شده‌اند",
      "cp .env.example" not in _readme_src
      and "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" not in _readme_src
      and "source .venv/bin/activate" not in _readme_src
      and "python3 -m venv" not in _manual_sec81)


print("== راست‌چین و اصلاح بخش بستر اجرا (API و API-SSL) (نسخه 1.3.82) ==")
check("بخش بستر اجرا راست‌چین است (div با dir=rtl دور تیتر تا انتهای بخش)",
      '<div dir="rtl" align="right">' in _readme_src
      and _readme_src.index('<div dir="rtl"') < _readme_src.index('### بستر اجرا')
      < _readme_src.index('### ثبت سرور MikroTik')
      and _readme_src.index('</div>', _readme_src.index('<div dir="rtl"'))
      < _readme_src.index('### ثبت سرور MikroTik'))
check("عبارت نادرست «فقط با API-SSL» حذف و هر دو API معمولی و API-SSL توضیح داده شده‌اند",
      "فقط با API-SSL" not in _readme_src
      and "API معمولی (پورت 8728)" in _readme_src
      and "API-SSL (پورت 8729)" in _readme_src
      and "فقط روی شبکه خصوصی" in _readme_src)
check("دامنه به‌جای آی‌پی برای هاست سرور و اتصال SSL هر دو در README آمده‌اند",
      "دامنه هر دو قبول‌اند" in _readme_src
      and "اتصال API-SSL هم کار می‌کند" in _readme_src)


print("== کار خودکار با API و API-SSL (فالبک دوطرفه) (نسخه 1.3.83) ==")
from app.mikrotik import client as _mt83


class _FakeConn83:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


_orig_connect83 = _mt83.connect
_srv83a = admin_service.create_server({
    "name": "FALLBACK-SSL", "host": "127.0.0.1", "api_port": 28728,
    "api_ssl_port": 28729, "use_ssl": True, "username": "admin",
    "password": "pw83", "location_id": 1})
_calls83 = []


def _fake_ssl_fail83(host, port, username, password, login_method, ssl_wrapper, **_kw):
    _calls83.append((port, ssl_wrapper is not None))
    if ssl_wrapper is not None:
        raise OSError("ssl port refused")
    return _FakeConn83()


_mt83.connect = _fake_ssl_fail83
try:
    with _mt83.get_api(_srv83a.id) as _api83:
        _ok83a = isinstance(_api83, _FakeConn83)
finally:
    _mt83.connect = _orig_connect83
check("اگر API-SSL در دسترس نباشد، اتصال خودکار با API معمولی برقرار می‌شود",
      _ok83a and _calls83 == [(28729, True), (28728, False)])
_srv83b = admin_service.create_server({
    "name": "FALLBACK-PLAIN", "host": "127.0.0.1", "api_port": 28728,
    "api_ssl_port": 28729, "use_ssl": False, "username": "admin",
    "password": "pw83", "location_id": 1})
_calls83 = []


def _fake_plain_fail83(host, port, username, password, login_method, ssl_wrapper, **_kw):
    _calls83.append((port, ssl_wrapper is not None))
    if ssl_wrapper is None:
        raise OSError("plain port refused")
    return _FakeConn83()


_mt83.connect = _fake_plain_fail83
try:
    with _mt83.get_api(_srv83b.id) as _api83:
        _ok83b = isinstance(_api83, _FakeConn83)
finally:
    _mt83.connect = _orig_connect83
check("اگر API معمولی در دسترس نباشد، اتصال خودکار با API-SSL برقرار می‌شود",
      _ok83b and _calls83 == [(28728, False), (28729, True)])


def _fake_all_fail83(host, port, username, password, login_method, ssl_wrapper, **_kw):
    raise OSError("no route to host")


_mt83.connect = _fake_all_fail83
_raised83 = False
try:
    with _mt83.get_api(_srv83a.id):
        pass
except _mt83.MikroTikClientError:
    _raised83 = True
finally:
    _mt83.connect = _orig_connect83
check("اگر هیچ‌کدام از API/API-SSL در دسترس نباشند خطای اتصال MikroTik داده می‌شود", _raised83)
admin_service.delete_server(_srv83a.id)
admin_service.delete_server(_srv83b.id)
check("README حالت دیگر را هم خودکار امتحان می‌کند و کافی‌بودن یکی از api/api-ssl را می‌گوید",
      "api/api-ssl روشن باشد" in _readme_src
      and "API در برابر API-SSL" in _readme_src)


print("== دکمه ساخت خودکار گواهی SSL و تست هر دو پروتکل (نسخه 1.3.84) ==")
from app.mikrotik import client as _mtc84
from contextlib import contextmanager as _cm84


class _FakeCertApi84:
    def __init__(self, with_cert=False, with_broken_template=False, set_fails=False,
                 authority_style=False):
        self.calls = []
        self.certs = {}
        self.svc_cert = ""
        self.svc_disabled = "true"
        self.svc_port = "8729"
        self.set_fails = set_fails
        self.authority_style = authority_style
        if with_cert:
            self.certs["my-cert"] = {".id": "*C1", "name": "my-cert", "status": "issued"}
            self.svc_cert = "my-cert"
        if with_broken_template:
            # قالب نیم‌ساخته نسخه قبلی ربات: بدون key-cert-sign و با trusted=no
            self.certs["vpn-bot-ssl"] = {
                ".id": "*C9", "name": "vpn-bot-ssl",
                "common-name": "vpn.example.com", "key-usage": "tls-server",
                "trusted": "no", "fingerprint": "", "status": ""}

    def __call__(self, path, **kw):
        self.calls.append((path, dict(kw)))
        if path == "/ip/service/print":
            return iter([
                {".id": "*1", "name": "api-ssl", "port": "8729",
                 "certificate": self.svc_cert, "disabled": self.svc_disabled},
                {".id": "*2", "name": "api", "port": "8728",
                 "certificate": "", "disabled": "false"}])
        if path == "/certificate/print":
            return iter([dict(v) for v in self.certs.values()])
        if path == "/certificate/add":
            self.certs[kw["name"]] = {".id": "*C9", "name": kw["name"],
                                      "common-name": kw.get("common-name", ""),
                                      "key-usage": kw.get("key-usage", ""),
                                      "subject-alt-name": kw.get("subject-alt-name", ""),
                                      "trusted": kw.get("trusted", "yes"),
                                      "fingerprint": "", "status": ""}
            return iter([])
        if path == "/certificate/set":
            if self.set_fails:
                raise Exception("failure: sim set rejected")
            for _c in self.certs.values():
                if str(_c.get(".id")) == str(kw.get(".id")):
                    for _k in ("key-usage", "trusted"):
                        if _k in kw:
                            _c[_k] = kw[_k]
            return iter([])
        if path == "/certificate/remove":
            for _n in [n for n, c in self.certs.items()
                       if str(c.get(".id")) == str(kw.get(".id"))]:
                del self.certs[_n]
            return iter([])
        if path == "/certificate/sign":
            if "ca-certificate" in kw:
                raise Exception("unknown parameter ca-certificate")
            # RouterOS 7 از طریق API شناسه را با .id می‌خواهد و بدون key-cert-sign
            # اجازه خودامضایی نمی‌دهد (همان خطاهای گزارش‌شده روی روتر واقعی)
            if ".id" not in kw:
                raise Exception("missing =.id=")
            _target = None
            for _c in self.certs.values():
                if str(_c.get(".id")) == str(kw.get(".id")):
                    _target = _c
            if _target is None:
                raise Exception("no such item")
            if "key-cert-sign" not in str(_target.get("key-usage") or ""):
                raise Exception("failure: CA not found")
            _target["fingerprint"] = "AA:BB:CC:DD"
            if not self.authority_style:
                _target["status"] = "issued"
            return iter([])
        if path == "/ip/service/set":
            if "certificate" in kw:
                self.svc_cert = kw["certificate"]
            if "disabled" in kw:
                self.svc_disabled = kw["disabled"]
            if "port" in kw:
                self.svc_port = str(kw["port"])
            return iter([])
        return iter([])


def _fake_get_api84(_fake):
    @_cm84
    def _gat(_sid):
        yield _fake
    return _gat


_srv84 = admin_service.create_server({
    "name": "CERT84", "host": "vpn.example.com", "api_port": 28728,
    "api_ssl_port": 28729, "use_ssl": True, "username": "admin",
    "password": "pw84", "location_id": 1})
_orig_gapi84 = _mtc84.get_api
_fake84 = _FakeCertApi84()
_mtc84.get_api = _fake_get_api84(_fake84)
try:
    _res84 = _mtc84.ensure_api_ssl_certificate(_srv84.id)
finally:
    _mtc84.get_api = _orig_gapi84
check("ساخت خودکار گواهی: ساخته، امضا، به api-ssl اختصاص و سرویس فعال می‌شود",
      _res84["created"] is True and _res84["cert_name"] == "vpn-bot-ssl"
      and _res84["enabled"] is True and _fake84.svc_cert == "vpn-bot-ssl"
      and _fake84.svc_disabled == "no" and _fake84.svc_port == "28729"
      and _fake84.certs["vpn-bot-ssl"]["common-name"] == "vpn.example.com"
      and "key-cert-sign" in _fake84.certs["vpn-bot-ssl"].get("key-usage", "")
      and "tls-server" in _fake84.certs["vpn-bot-ssl"].get("key-usage", "")
      and _fake84.certs["vpn-bot-ssl"].get("subject-alt-name") == "DNS:vpn.example.com"
      and any(_p == "/certificate/sign" and ".id" in _k for _p, _k in _fake84.calls))
_fake84b = _FakeCertApi84(with_cert=True)
_mtc84.get_api = _fake_get_api84(_fake84b)
try:
    _res84b = _mtc84.ensure_api_ssl_certificate(_srv84.id)
finally:
    _mtc84.get_api = _orig_gapi84
check("اگر api-ssl از قبل گواهی داشته باشد همان حفظ و فقط سرویس فعال می‌شود",
      _res84b["created"] is False and _res84b["cert_name"] == "my-cert"
      and _res84b["enabled"] is True and _fake84b.svc_cert == "my-cert"
      and _fake84b.svc_disabled == "no" and _fake84b.svc_port == "28729"
      and not any(_p == "/certificate/add" for _p, _k in _fake84b.calls))


class _FakeConn84:
    def close(self):
        pass

    def __call__(self, path, **kw):
        return iter([{".id": "*1", "name": "TEST84"}])


def _conn84(host, port, username, password, login_method, ssl_wrapper, **_kw):
    if ssl_wrapper is not None:
        raise OSError("ssl refused 84")
    return _FakeConn84()


_orig_conn84 = _mtc84.connect
_mtc84.connect = _conn84
try:
    _pres84 = _mtc84.test_protocols(_srv84.id)
finally:
    _mtc84.connect = _orig_conn84
check("تست پروتکل‌ها نتیجه API و API-SSL را جدا می‌دهد",
      _pres84["plain"]["ok"] is True and _pres84["plain"]["port"] == 28728
      and _pres84["ssl"]["ok"] is False and _pres84["ssl"]["port"] == 28729
      and "refused 84" in _pres84["ssl"]["error"]
      and _pres84["host"] == "vpn.example.com")
_upd, _q = _fake_cb(f"adm:srv:{_srv84.id}", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    f"adm:srv:{_srv84.id}", 111))
check("صفحه سرور دکمه «ساخت خودکار گواهی SSL» دارد",
      f"adm:srvcert:{_srv84.id}" in _markup_cbs(
          _q.edit_message_text.call_args.kwargs["reply_markup"]))
_orig_tp84 = _mtc84.test_protocols
_mtc84.test_protocols = lambda _sid: {
    "host": "vpn.example.com", "name": "CERT84",
    "plain": {"ok": True, "port": 28728, "error": None},
    "ssl": {"ok": False, "port": 28729, "error": "ssl refused 84"}}
try:
    _upd, _q = _fake_cb(f"adm:srvtest:{_srv84.id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:srvtest:{_srv84.id}", 111))
finally:
    _mtc84.test_protocols = _orig_tp84
_txt84 = str(_q.edit_message_text.call_args.args[0])
_cbs84 = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
check("نتیجه تست اتصال هر دو پروتکل را جدا نشان می‌دهد و دکمه ساخت گواهی دارد",
      "API معمولی" in _txt84 and "API-SSL" in _txt84 and "✅" in _txt84
      and "ssl refused 84" in _txt84
      and f"adm:srvcert:{_srv84.id}" in _cbs84)
_orig_cert84 = _mtc84.ensure_api_ssl_certificate
_mtc84.ensure_api_ssl_certificate = lambda _sid: {
    "created": True, "cert_name": "vpn-bot-ssl", "assigned": True,
    "enabled": True, "api_ssl_port": 28729}
try:
    _upd, _q = _fake_cb(f"adm:srvcert:{_srv84.id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:srvcert:{_srv84.id}", 111))
finally:
    _mtc84.ensure_api_ssl_certificate = _orig_cert84
_txt84 = str(_q.edit_message_text.call_args.args[0])
_cbs84 = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
check("با زدن دکمه گواهی، نتیجه ساخت/اختصاص گواهی و دکمه تست هر دو پروتکل نشان داده می‌شود",
      "ساخته و به سرویس api-ssl اختصاص داده شد" in _txt84
      and "vpn-bot-ssl" in _txt84
      and f"adm:srvtest:{_srv84.id}" in _cbs84)
check("README دکمه ساخت گواهی و تست دو پروتکل را توضیح می‌دهد",
      "ساخت خودکار گواهی SSL" in _readme_src
      and "هر دو پروتکل (API و API-SSL) را جدا تست" in _readme_src)
admin_service.delete_server(_srv84.id)


print("== ست‌کردن پورت api-ssl از تنظیمات ربات (نسخه 1.3.85) ==")
with open(os.path.join(os.path.dirname(__file__), "..", "app", "mikrotik", "client.py"),
          encoding="utf-8") as _f85:
    _client_src85 = _f85.read()
check("دکمه گواهی روی MikroTik پورت api-ssl را از تنظیمات سرور در ربات می‌خواند و ست می‌کند",
      '"port": str(srv.api_ssl_port)' in _client_src85
      and "پورت api-ssl هم از تنظیمات سرور در ربات" in _readme_src)


print("== دکمه بازکردن پورت API و API-SSL (نسخه 1.3.86) ==")


class _FakeOpenApi86:
    def __init__(self):
        self.calls = []
        self.certs = {"vpn-bot-ssl": {".id": "*C9", "name": "vpn-bot-ssl", "status": "issued"}}
        self.ssl_svc = {".id": "*1", "name": "api-ssl", "port": "8729",
                        "certificate": "vpn-bot-ssl", "disabled": "true"}
        self.api_svc = {".id": "*2", "name": "api", "port": "8728",
                        "certificate": "", "disabled": "true"}

    def __call__(self, path, **kw):
        self.calls.append((path, dict(kw)))
        if path == "/ip/service/print":
            return iter([dict(self.ssl_svc), dict(self.api_svc)])
        if path == "/certificate/print":
            return iter([dict(v) for v in self.certs.values()])
        if path == "/ip/service/set":
            _svc = self.ssl_svc if str(kw.get(".id")) == "*1" else self.api_svc
            for _k in ("certificate", "disabled", "port"):
                if _k in kw:
                    _svc[_k] = str(kw[_k])
            return iter([])
        return iter([])


def _fake_get_api86(_fake):
    from contextlib import contextmanager as _cm86

    @_cm86
    def _gat(_sid):
        yield _fake
    return _gat


_srv86 = admin_service.create_server({
    "name": "OPEN86", "host": "vpn.example.com", "api_port": 28728,
    "api_ssl_port": 28729, "use_ssl": True, "username": "admin",
    "password": "pw86", "location_id": 1})
_orig_gapi86 = _mtc84.get_api
_fake86 = _FakeOpenApi86()
_mtc84.get_api = _fake_get_api86(_fake86)
try:
    _res86 = _mtc84.enable_api_services(_srv86.id)
finally:
    _mtc84.get_api = _orig_gapi86
check("دکمه بازکردن پورت: هر دو سرویس با پورت‌های تنظیم‌شده در ربات روی MikroTik فعال می‌شوند",
      _res86["api_port"] == 28728 and _res86["api_ssl_port"] == 28729
      and _fake86.api_svc["disabled"] == "no" and _fake86.api_svc["port"] == "28728"
      and _fake86.ssl_svc["disabled"] == "no" and _fake86.ssl_svc["port"] == "28729"
      and _fake86.ssl_svc["certificate"] == "vpn-bot-ssl")
_upd, _q = _fake_cb(f"adm:srv:{_srv86.id}", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                    f"adm:srv:{_srv86.id}", 111))
check("صفحه سرور دکمه‌های بازکردن API و API-SSL را جدا جدا دارد (نه با هم)",
      f"adm:srvopenplain:{_srv86.id}" in _markup_cbs(
          _q.edit_message_text.call_args.kwargs["reply_markup"])
      and f"adm:srvopenssl:{_srv86.id}" in _markup_cbs(
          _q.edit_message_text.call_args.kwargs["reply_markup"]))
_orig_open86 = _mtc84.enable_api_service
_seen_open86 = []


def _mock_enable_plain86(_sid, _use_ssl):
    _seen_open86.append(_use_ssl)
    return {"service": "api", "port": 28728, "api_port": 28728,
            "api_ssl_port": 28729, "cert_name": None, "cert_created": False}


_mtc84.enable_api_service = _mock_enable_plain86
try:
    _upd, _q = _fake_cb(f"adm:srvopenplain:{_srv86.id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:srvopenplain:{_srv86.id}", 111))
finally:
    _mtc84.enable_api_service = _orig_open86
_txt86 = str(_q.edit_message_text.call_args.args[0])
_cbs86 = _markup_cbs(_q.edit_message_text.call_args.kwargs["reply_markup"])
check("با زدن «بازکردن API معمولی» فقط API معمولی با پورت ربات باز اعلام می‌شود",
      _seen_open86 == [False] and "پورت API معمولی" in _txt86 and "باز شد" in _txt86
      and "28728" in _txt86 and f"adm:srvtest:{_srv86.id}" in _cbs86)
_orig_tp86 = _mtc84.test_protocols
_mtc84.test_protocols = lambda _sid: {
    "host": "vpn.example.com", "name": "OPEN86",
    "plain": {"ok": True, "port": 28728, "error": None},
    "ssl": {"ok": False, "port": 28729, "error": "ssl off 86"}}
try:
    _upd, _q = _fake_cb(f"adm:srvtest:{_srv86.id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd, _NS(user_data={}, bot=_AMock()),
                                        f"adm:srvtest:{_srv86.id}", 111))
finally:
    _mtc84.test_protocols = _orig_tp86
check("صفحه نتیجه تست هم دکمه‌های بازکردن جدا دارد",
      f"adm:srvopenplain:{_srv86.id}" in _markup_cbs(
          _q.edit_message_text.call_args.kwargs["reply_markup"])
      and f"adm:srvopenssl:{_srv86.id}" in _markup_cbs(
          _q.edit_message_text.call_args.kwargs["reply_markup"]))
check("README دکمه‌های بازکردن جدا را توضیح می‌دهد",
      "بازکردن API معمولی" in _readme_src and "بازکردن API-SSL" in _readme_src
      and "پورت هرکدام را از تنظیمات سرور در ربات می‌خواند و ست می‌کند" in _readme_src)
admin_service.delete_server(_srv86.id)


print("== رفع خطای unknown parameter در امضای گواهی (نسخه 1.3.87) ==")
with open(os.path.join(os.path.dirname(__file__), "..", "app", "mikrotik", "client.py"),
          encoding="utf-8") as _f87:
    _cs87 = _f87.read()
check("امضای گواهی در RouterOS 7 بدون پارامتر ناشناخته انجام می‌شود (خودامضا با .id یا name)",
      "ca-certificate" not in _cs87 and "_try_sign" in _cs87)


print("== تعمیر قالب گواهی قبلی بدون key-cert-sign (نسخه 1.3.88) ==")
check("کد ساخت گواهی روی MikroTik مقدار key-cert-sign و تعمیر/بازسازی قالب قبلی را دارد",
      "key-cert-sign" in _cs87 and "/certificate/set" in _cs87
      and "/certificate/remove" in _cs87)
_srv88 = admin_service.create_server({
    "name": "CERT88", "host": "vpn.example.com", "api_port": 28728,
    "api_ssl_port": 28729, "use_ssl": True, "username": "admin",
    "password": "pw88", "location_id": 1})
_orig_gapi88 = _mtc84.get_api
_fake88a = _FakeCertApi84(with_broken_template=True)
_mtc84.get_api = _fake_get_api84(_fake88a)
try:
    _res88a = _mtc84.ensure_api_ssl_certificate(_srv88.id)
finally:
    _mtc84.get_api = _orig_gapi88
check("قالب قبلی بدون key-cert-sign خودکار تعمیر (set) و امضا می‌شود و به api-ssl اختصاص می‌یابد",
      _res88a["cert_name"] == "vpn-bot-ssl" and _res88a["enabled"] is True
      and _fake88a.svc_cert == "vpn-bot-ssl" and _fake88a.svc_disabled == "no"
      and _fake88a.certs["vpn-bot-ssl"]["status"] == "issued"
      and "key-cert-sign" in _fake88a.certs["vpn-bot-ssl"].get("key-usage", "")
      and any(_p == "/certificate/set" for _p, _k in _fake88a.calls))
_fake88b = _FakeCertApi84(with_broken_template=True, set_fails=True)
_mtc84.get_api = _fake_get_api84(_fake88b)
try:
    _res88b = _mtc84.ensure_api_ssl_certificate(_srv88.id)
finally:
    _mtc84.get_api = _orig_gapi88
check("اگر تعمیر قالب قبلی جواب نداد، حذف و از نو با key-cert-sign ساخته و امضا می‌شود",
      _res88b["created"] is True and _res88b["cert_name"] == "vpn-bot-ssl"
      and _res88b["enabled"] is True
      and _fake88b.certs["vpn-bot-ssl"]["status"] == "issued"
      and "key-cert-sign" in _fake88b.certs["vpn-bot-ssl"].get("key-usage", "")
      and _fake88b.certs["vpn-bot-ssl"].get("subject-alt-name") == "DNS:vpn.example.com"
      and any(_p == "/certificate/remove" for _p, _k in _fake88b.calls))
admin_service.delete_server(_srv88.id)


print("== تشخیص امضای گواهی با fingerprint و انتظار طولانی‌تر (نسخه 1.3.89) ==")
check("تشخیص امضا با fingerprint و انتظار تا ۱۸۰ ثانیه و عدم امضای مجدد گواهی در حال ساخت در کد هست",
      "_is_issued" in _cs87 and "fingerprint" in _cs87 and "timeout=180" in _cs87
      and "was_signing" in _cs87)
_srv89 = admin_service.create_server({
    "name": "CERT89", "host": "vpn.example.com", "api_port": 28728,
    "api_ssl_port": 28729, "use_ssl": True, "username": "admin",
    "password": "pw89", "location_id": 1})
_orig_gapi89 = _mtc84.get_api
_fake89a = _FakeCertApi84(authority_style=True)
_mtc84.get_api = _fake_get_api84(_fake89a)
try:
    _res89a = _mtc84.ensure_api_ssl_certificate(_srv89.id)
finally:
    _mtc84.get_api = _orig_gapi89
check("گواهی self-signed از نوع Authority (فingerprint دارد ولی status=issued نمی‌شود) هم امضاشده شناخته و اختصاص داده می‌شود",
      _res89a["cert_name"] == "vpn-bot-ssl" and _res89a["enabled"] is True
      and _fake89a.svc_cert == "vpn-bot-ssl" and _fake89a.svc_disabled == "no"
      and _fake89a.certs["vpn-bot-ssl"].get("status") != "issued"
      and bool(_fake89a.certs["vpn-bot-ssl"].get("fingerprint"))
      and not any(_p == "/certificate/remove" for _p, _k in _fake89a.calls))
_fake89b = _FakeCertApi84()
_fake89b.certs["vpn-bot-ssl"] = {
    ".id": "*C9", "name": "vpn-bot-ssl", "common-name": "vpn.example.com",
    "key-usage": "tls-server,key-cert-sign", "trusted": "yes",
    "fingerprint": "AA:BB:CC:DD", "status": ""}
_mtc84.get_api = _fake_get_api84(_fake89b)
try:
    _res89b = _mtc84.ensure_api_ssl_certificate(_srv89.id)
finally:
    _mtc84.get_api = _orig_gapi89
check("گواهی‌ای که در تلاش قبلی امضا شده (فقط fingerprint دارد) دوباره امضا/حذف نمی‌شود و مستقیم به api-ssl اختصاص می‌یابد",
      _res89b["cert_name"] == "vpn-bot-ssl" and _res89b["enabled"] is True
      and _fake89b.svc_cert == "vpn-bot-ssl" and _fake89b.svc_port == "28729"
      and not any(_p in ("/certificate/sign", "/certificate/add", "/certificate/remove")
                  for _p, _k in _fake89b.calls))
admin_service.delete_server(_srv89.id)


print("== فیکس ssl_wrapper در librouteros و مقاوم‌شدن تست/fallback (نسخه 1.3.90) ==")
check("ssl_wrapper برای API-SSL یک callable واقعی (ctx.wrap_socket) است نه خود SSLContext",
      callable(_mtc84._ssl_wrapper(True)) and _mtc84._ssl_wrapper(True).__self__ is not None
      and _mtc84._ssl_wrapper(False) is None)


def _conn_typeerror90(host, port, username, password, login_method, ssl_wrapper, **_kw):
    if ssl_wrapper is not None:
        raise TypeError("'SSLContext' object is not callable")
    return _FakeConn84()


_srv90 = admin_service.create_server({
    "name": "CERT90", "host": "vpn.example.com", "api_port": 6544,
    "api_ssl_port": 4455, "use_ssl": True, "username": "admin",
    "password": "pw90", "location_id": 1})
_orig_conn90 = _mtc84.connect
_mtc84.connect = _conn_typeerror90
try:
    _pres90 = _mtc84.test_protocols(_srv90.id)
    with _mtc84.get_api(_srv90.id) as _api90:
        _rows90 = list(_api90("/system/identity/print"))
finally:
    _mtc84.connect = _orig_conn90
check("تست اتصال با خطای TypeError در پروتکل SSL کرش نمی‌کند و API معمولی را درست گزارش می‌دهد",
      _pres90["plain"]["ok"] is True and _pres90["plain"]["port"] == 6544
      and _pres90["ssl"]["ok"] is False and _pres90["ssl"]["port"] == 4455
      and "not callable" in _pres90["ssl"]["error"])
check("fallback خودکار get_api با خطای غیر-OSError در حالت اول هم به پروتکل دیگر می‌رسد",
      _rows90 and _rows90[0].get("name") == "TEST84")
admin_service.delete_server(_srv90.id)


print("== چیدمان دو ستونه صفحه سرور و بستن امن پورت‌ها (نسخه 1.3.91) ==")


class _FakeCloseApi91:
    def __init__(self, plain_disabled="false", ssl_disabled="false",
                 plain_works=True, ssl_works=True):
        self.calls = []
        self.plain_works = plain_works
        self.ssl_works = ssl_works
        self.svcs = {
            "api": {".id": "*2", "name": "api", "port": "6544", "certificate": "",
                    "disabled": plain_disabled},
            "api-ssl": {".id": "*1", "name": "api-ssl", "port": "4455",
                        "certificate": "vpn-bot-ssl", "disabled": ssl_disabled}}

    def close(self):
        pass

    def __call__(self, path, **kw):
        self.calls.append((path, dict(kw)))
        if path == "/system/identity/print":
            return iter([{".id": "*1", "name": "TEST91"}])
        if path == "/ip/service/print":
            return iter([dict(v) for v in self.svcs.values()])
        if path == "/ip/service/set":
            for _svc in self.svcs.values():
                if str(_svc[".id"]) == str(kw.get(".id")):
                    if "disabled" in kw:
                        _svc["disabled"] = kw["disabled"]
                    if "port" in kw:
                        _svc["port"] = str(kw["port"])
            return iter([])
        return iter([])


def _fake_conn91(fake):
    def _conn91(host, port, username, password, login_method, ssl_wrapper, **_kw):
        if ssl_wrapper is not None and (not fake.ssl_works or fake.svcs["api-ssl"]["disabled"]
                                        in ("true", "yes")):
            raise OSError("ssl refused 91")
        if ssl_wrapper is None and (not fake.plain_works or fake.svcs["api"]["disabled"]
                                    in ("true", "yes")):
            raise OSError("plain refused 91")
        return fake
    return _conn91


def _run_disable91(_fake, _sid, _use_ssl):
    _orig = _mtc84.connect
    _mtc84.connect = _fake_conn91(_fake)
    try:
        return _mtc84.disable_api_service(_sid, _use_ssl)
    finally:
        _mtc84.connect = _orig


_srv91 = admin_service.create_server({
    "name": "CLOSE91", "host": "vpn.example.com", "api_port": 6544,
    "api_ssl_port": 4455, "use_ssl": True, "username": "admin",
    "password": "pw91", "location_id": 1})
_upd91, _q91 = _fake_cb(f"adm:srv:{_srv91.id}", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd91, _NS(user_data={}, bot=_AMock()),
                                    f"adm:srv:{_srv91.id}", 111))
_markup91 = _q91.edit_message_text.call_args.kwargs["reply_markup"]
_rows91 = [[b.callback_data for b in _row] for _row in _markup91.inline_keyboard]
_flat91 = [c for _r in _rows91 for c in _r if c]
_edit_rows91 = [_r for _r in _rows91 if any(c and "srvedit" in c for c in _r)]
check("صفحه سرور دکمه‌های بستن API و API-SSL دارد و چیدمان دو ستونه است (بلندها تک‌ردیفی)",
      f"adm:srvcloseplain:{_srv91.id}" in _flat91
      and f"adm:srvclosessl:{_srv91.id}" in _flat91
      and any(f"adm:srvcloseplain:{_srv91.id}" in _r and f"adm:srvclosessl:{_srv91.id}" in _r
              for _r in _rows91)
      and any(len(_r) == 1 and f"adm:srvcert:{_srv91.id}" in _r for _r in _rows91)
      and any(f"adm:srvopenplain:{_srv91.id}" in _r and f"adm:srvopenssl:{_srv91.id}" in _r
              for _r in _rows91)
      and _edit_rows91 and all(len(_r) == 2 for _r in _edit_rows91))
_fake91a = _FakeCloseApi91()
_res91a = _run_disable91(_fake91a, _srv91.id, True)
check("بستن API-SSL وقتی API معمولی باز و تست‌شده است انجام می‌شود و API باز می‌ماند",
      _res91a["service"] == "api-ssl" and _res91a["already_disabled"] is False
      and _fake91a.svcs["api-ssl"]["disabled"] == "yes"
      and _fake91a.svcs["api"]["disabled"] == "false")
_fake91b = _FakeCloseApi91(plain_disabled="true")
_err91b = ""
try:
    _run_disable91(_fake91b, _srv91.id, True)
except Exception as _e91b:
    _err91b = str(_e91b)
check("بستن API-SSL وقتی API معمولی خاموش است رد می‌شود و پورت دست نمی‌خورد",
      "خاموش است" in _err91b and _fake91b.svcs["api-ssl"]["disabled"] == "false"
      and not any(_p == "/ip/service/set" for _p, _k in _fake91b.calls))
_fake91c = _FakeCloseApi91(ssl_works=False)
_err91c = ""
try:
    _run_disable91(_fake91c, _srv91.id, False)
except Exception as _e91c:
    _err91c = str(_e91c)
check("بستن API وقتی API-SSL تست نمی‌شود رد می‌شود و هر دو پورت دست نمی‌خورند",
      "تست نشد" in _err91c and _fake91c.svcs["api"]["disabled"] == "false"
      and _fake91c.svcs["api-ssl"]["disabled"] == "false")
_fake91d = _FakeCloseApi91(ssl_disabled="true")
_res91d = _run_disable91(_fake91d, _srv91.id, True)
check("بستن پورتی که از قبل بسته است بدون set تکراری «از قبل بسته» برمی‌گرداند",
      _res91d["already_disabled"] is True
      and not any(_p == "/ip/service/set" for _p, _k in _fake91d.calls))
_orig_dis91 = _mtc84.disable_api_service
_seen91 = []


def _mock_disable_ok91(_sid, _use_ssl):
    _seen91.append(_use_ssl)
    return {"service": "api-ssl", "port": 4455, "other_service": "api",
            "other_port": 6544, "already_disabled": False}


_mtc84.disable_api_service = _mock_disable_ok91
try:
    _upd91, _q91 = _fake_cb(f"adm:srvclosessl:{_srv91.id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd91, _NS(user_data={}, bot=_AMock()),
                                        f"adm:srvclosessl:{_srv91.id}", 111))
finally:
    _mtc84.disable_api_service = _orig_dis91
_txt91 = str(_q91.edit_message_text.call_args.args[0])
check("با زدن «بستن API-SSL» نتیجه بسته‌شدن و بازماندن API معمولی نشان داده می‌شود",
      _seen91 == [True] and "بسته شد" in _txt91 and "API معمولی" in _txt91
      and "6544" in _txt91 and "4455" in _txt91)


def _mock_disable_refuse91(_sid, _use_ssl):
    raise _mtc84.MikroTikClientError("بستن API معمولی ممکن نیست چون API-SSL خاموش است")


_mtc84.disable_api_service = _mock_disable_refuse91
try:
    _upd91, _q91 = _fake_cb(f"adm:srvcloseplain:{_srv91.id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd91, _NS(user_data={}, bot=_AMock()),
                                        f"adm:srvcloseplain:{_srv91.id}", 111))
finally:
    _mtc84.disable_api_service = _orig_dis91
_txt91 = str(_q91.edit_message_text.call_args.args[0])
check("رد شدن امن بستن پورت (پروتکل دیگر خاموش) با دلیلش به مدیر نشان داده می‌شود",
      "انجام نشد" in _txt91 and "خاموش است" in _txt91)
admin_service.delete_server(_srv91.id)


print("== بازکردن جدا جدا هر پروتکل (نسخه 1.3.92) ==")
_srv92 = admin_service.create_server({
    "name": "OPEN92", "host": "vpn.example.com", "api_port": 28728,
    "api_ssl_port": 28729, "use_ssl": True, "username": "admin",
    "password": "pw92", "location_id": 1})
_orig_gapi92 = _mtc84.get_api
_fake92a = _FakeOpenApi86()
_mtc84.get_api = _fake_get_api86(_fake92a)
try:
    _res92a = _mtc84.enable_api_service(_srv92.id, False)
finally:
    _mtc84.get_api = _orig_gapi92
check("«بازکردن API معمولی» فقط api را با پورت ربات باز می‌کند و به api-ssl/گواهی دست نمی‌زند",
      _res92a["service"] == "api" and _res92a["port"] == 28728
      and _fake92a.api_svc["disabled"] == "no" and _fake92a.api_svc["port"] == "28728"
      and _fake92a.ssl_svc["disabled"] == "true" and _fake92a.ssl_svc["port"] == "8729"
      and not any(_p.startswith("/certificate") for _p, _k in _fake92a.calls)
      and not any(_p == "/ip/service/set" and str(_k.get(".id")) == "*1"
                  for _p, _k in _fake92a.calls))
_fake92b = _FakeOpenApi86()
_mtc84.get_api = _fake_get_api86(_fake92b)
try:
    _res92b = _mtc84.enable_api_service(_srv92.id, True)
finally:
    _mtc84.get_api = _orig_gapi92
check("«بازکردن API-SSL» فقط api-ssl را با گواهی و پورت ربات باز می‌کند و api دست نمی‌خورد",
      _res92b["service"] == "api-ssl" and _res92b["port"] == 28729
      and _fake92b.ssl_svc["disabled"] == "no" and _fake92b.ssl_svc["port"] == "28729"
      and _fake92b.ssl_svc["certificate"] == "vpn-bot-ssl"
      and _fake92b.api_svc["disabled"] == "true" and _fake92b.api_svc["port"] == "8728")
_orig_open92 = _mtc84.enable_api_service
_seen_open92 = []


def _mock_enable_ssl92(_sid, _use_ssl):
    _seen_open92.append(_use_ssl)
    return {"service": "api-ssl", "port": 28729, "api_port": 28728,
            "api_ssl_port": 28729, "cert_name": "vpn-bot-ssl", "cert_created": False}


_mtc84.enable_api_service = _mock_enable_ssl92
try:
    _upd92, _q92 = _fake_cb(f"adm:srvopenssl:{_srv92.id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd92, _NS(user_data={}, bot=_AMock()),
                                        f"adm:srvopenssl:{_srv92.id}", 111))
finally:
    _mtc84.enable_api_service = _orig_open92
_txt92 = str(_q92.edit_message_text.call_args.args[0])
check("با زدن «بازکردن API-SSL» فقط همان پورت با گواهی و پورت ربات باز اعلام می‌شود",
      _seen_open92 == [True] and "پورت API-SSL" in _txt92 and "باز شد" in _txt92
      and "28729" in _txt92 and "vpn-bot-ssl" in _txt92)
admin_service.delete_server(_srv92.id)


print("== دکمه جستجوی تنظیمات در پنل اصلی (نسخه 1.3.93) ==")
_htxt93, _hkb93 = _adm_h._admin_home_content(111)
check("پنل مدیریت اصلی دکمه «جستجوی تنظیمات» دارد",
      "adm:setsearch" in _markup_cbs(_hkb93))
_ctx93 = _NS(user_data={}, bot=_AMock())
_upd93, _q93 = _fake_cb("adm:setsearch", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd93, _ctx93, "adm:setsearch", 111))
_ctx93b = _NS(user_data={}, bot=_AMock())
_upd93b, _q93b = _fake_cb("adm:setsearch", tg=999999)
_asyncio.run(_adm_h.handle_callback(_upd93b, _ctx93b, "adm:setsearch", 999999))
check("زدن جستجوی تنظیمات حالت ورود کلمه را فعال می‌کند و برای غیرمدیر باز نمی‌شود",
      "جستجوی تنظیمات" in str(_q93.edit_message_text.call_args.args[0])
      and _ctx93.user_data.get("state", {}).get("kind") == "adm_set_search"
      and not _ctx93b.user_data.get("state"))
_cbs_backup93 = {cb for _l, cb in _adm_h._search_settings(111, "بکاپ")}
_cbs_card93 = {cb for _l, cb in _adm_h._search_settings(111, "کارت")}
_cbs_test93 = {cb for _l, cb in _adm_h._search_settings(111, "تست")}
_cbs_chan93 = {cb for _l, cb in _adm_h._search_settings(111, "channel_url")}
_cbs_ar93 = {cb for _l, cb in _adm_h._search_settings(111, "بكاپ")}
check("جستجو در تنظیمات فارسی/انگلیسی خانه درست را پیدا می‌کند و برای بی‌مجوز خالی است",
      "adm:backup" in _cbs_backup93 and "adm:backuptime" in _cbs_backup93
      and "adm:setcard:card_number" in _cbs_card93
      and "adm:testcfg_hours" in _cbs_test93
      and "adm:setcard:channel_url" in _cbs_chan93
      and "adm:backup" in _cbs_ar93
      and _adm_h._search_settings(424242, "بکاپ") == [])
_txt_upd93 = _NS(effective_user=_NS(id=111),
                message=_NS(text="معرفی", reply_text=_AMock()))
_ctx93c = _NS(user_data={"state": {"kind": "adm_set_search"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_txt_upd93, _ctx93c, _ctx93c.user_data["state"], "معرفی"))
_rkb93 = _txt_upd93.message.reply_text.call_args.kwargs.get("reply_markup")
check("نتیجه جستجوی متنی به‌صورت دکمه‌های مستقیم تنظیمات برمی‌گردد",
      "نتایج جستجو" in str(_txt_upd93.message.reply_text.call_args.args[0])
      and "adm:setcard:referral_reward_percent" in _markup_cbs(_rkb93)
      and "adm:setcard:referral_discount_percent" in _markup_cbs(_rkb93)
      and "adm:setsearch" in _markup_cbs(_rkb93))
_txt_upd93b = _NS(effective_user=_NS(id=111),
                 message=_NS(text="zzzqqq", reply_text=_AMock()))
_ctx93d = _NS(user_data={"state": {"kind": "adm_set_search"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_txt_upd93b, _ctx93d, _ctx93d.user_data["state"], "zzzqqq"))
_rkb93b = _txt_upd93b.message.reply_text.call_args.kwargs.get("reply_markup")
check("بی‌نتیجه بودن جستجو پیام کمکی با مثال و دکمه جستجوی دوباره می‌دهد",
      "پیدا نشد" in str(_txt_upd93b.message.reply_text.call_args.args[0])
      and "adm:setsearch" in _markup_cbs(_rkb93b))


print("== تخفیف/پاداش معرف در کیف پول + کسر اختیاری + کارت مدیر میانی (نسخه 1.3.94) ==")
from app.bot import common as _common94
from sqlalchemy import select as _sel94
from app.models import WalletTransaction as _WT94
# تنظیمات سراسری معرف (reward=10 و discount=10) از فاز ۴ برقرار است.
with SessionLocal() as db:
    _ref94 = User(telegram_id=94101, first_name="معرف۹۴")
    db.add(_ref94); db.flush()
    _buy94 = User(telegram_id=94102, first_name="خریدار۹۴", referrer_id=_ref94.id)
    db.add(_buy94); db.commit()
    _ref94_id, _buy94_id = _ref94.id, _buy94.id
_o94 = orders.create_order(_buy94_id, product_id, "wallet", server_id=server_id,
                           idempotency_key="v194-ref")
_bal_buy_pre94 = wallet.get_balance(_buy94_id)
_bal_ref_pre94 = wallet.get_balance(_ref94_id)
orders.mark_paid(_o94.id)
with SessionLocal() as db:
    _has_disc94 = db.scalar(_sel94(_WT94.id).where(
        _WT94.user_id == _buy94_id, _WT94.type == "credit",
        _WT94.ref_type == "referral_discount",
        _WT94.ref_id == _o94.id)) is not None
check("تخفیف خریدار پس از پرداخت موفق به کیف پول خریدار واریز شد (۱۰٪ مبلغ کامل)",
      _o94.amount == 300000 and _has_disc94
      and wallet.get_balance(_buy94_id) == _bal_buy_pre94 + 30000)
check("پاداش معرف هم در کیف پول معرف ذخیره شد (۱۰٪)",
      wallet.get_balance(_ref94_id) == _bal_ref_pre94 + 30000)
orders.mark_paid(_o94.id)
check("تسویه دوباره، تخفیف خریدار و پاداش معرف را دوباره واریز نمی‌کند",
      wallet.get_balance(_buy94_id) == _bal_buy_pre94 + 30000
      and wallet.get_balance(_ref94_id) == _bal_ref_pre94 + 30000)

# کسر اختیاری از کیف پول در پرداخت کارت‌به‌کارت + بازگشت آن هنگام رد رسید
wallet.credit(_buy94_id, 50000, "gift", note="موجودی تست ۹۴")
_o94c = orders.create_order(_buy94_id, product_id, "card", server_id=server_id,
                            idempotency_key="v194-carddeduct")
_res94 = orders.apply_wallet_deduction(_o94c.id, 50000)
with SessionLocal() as db:
    _snap94 = db.get(Order, _o94c.id).commission_snapshot or {}
_deduct_raised94 = False
try:
    orders.apply_wallet_deduction(_o94c.id, 1000)
except ValueError:
    _deduct_raised94 = True
check("کسر اختیاری از کیف پول ثبت و از موجودی کم می‌شود و تکرارش رد می‌شود",
      _res94["wallet_used_amount"] == 50000 and _res94["card_amount"] == 250000
      and _snap94.get("wallet_used_amount") == 50000 and _deduct_raised94
      and wallet.get_balance(_buy94_id) == _bal_buy_pre94 + 30000)
_refund94 = orders.refund_wallet_deduction(_o94c.id)
check("با رد رسید، کسر کیف پول بازگردانده می‌شود و بازگشت دوباره تکرار نمی‌شود",
      _refund94 == 50000
      and wallet.get_balance(_buy94_id) == _bal_buy_pre94 + 80000
      and orders.refund_wallet_deduction(_o94c.id) == 0
      and wallet.get_balance(_buy94_id) == _bal_buy_pre94 + 80000)

# سؤال صریح «موجودی کیف پول را از مبلغ خرید کم کنم؟» با دکمه بله/نه (نسخه 1.3.165)
_upd94, _q94 = _fake_cb("x", tg=94102)
_ctx94 = _NS(user_data={"buy_pid": product_id}, bot=_AMock())
_asyncio.run(_usr_h._show_confirm(_upd94, _ctx94))
_kb94 = _q94.edit_message_text.call_args.kwargs.get("reply_markup")
_btn94 = [b for row in _kb94.inline_keyboard for b in row
          if b.callback_data in ("usewallet:yes", "usewallet:no")]
_txt94 = str(_q94.edit_message_text.call_args.args[0])
check("صفحه تأیید خرید سؤال کسر از کیف پول را صریح می‌پرسد و دکمه بله/نه دارد",
      len(_btn94) == 2
      and any(b.callback_data == "usewallet:yes" and "بله" in b.text for b in _btn94)
      and any(b.callback_data == "usewallet:no" and "نه" in b.text for b in _btn94)
      and "موجودی کیف پول شما" in _txt94
      and "از مبلغ خرید کم کنم؟" in _txt94
      and "پاسخ شما «نه» است" in _txt94)
_ctx94.user_data["use_wallet_balance"] = True
_upd94b, _q94b = _fake_cb("x", tg=94102)
_asyncio.run(_usr_h._show_confirm(_upd94b, _ctx94))
_kb94b = _q94b.edit_message_text.call_args.kwargs.get("reply_markup")
_btn94b = [b for row in _kb94b.inline_keyboard for b in row
           if b.callback_data in ("usewallet:yes", "usewallet:no")]
_txt94b = str(_q94b.edit_message_text.call_args.args[0])
check("با پاسخ «بله» مبلغ کسر از کیف پول و باقی‌مانده در صفحه تأیید نمایش داده می‌شود",
      len(_btn94b) == 2
      and any(b.callback_data == "usewallet:yes" and b.text.startswith("✅") for b in _btn94b)
      and "پاسخ شما «بله» است" in _txt94b
      and "از کیف پول کسر می‌شود" in _txt94b)

# کارت پرداخت اختصاصی مدیر میانی: پیش‌فرض کارت سراسری مدیر اصلی است
with SessionLocal() as db:
    db.add(User(telegram_id=94103, first_name="کاربر۹۴")); db.commit()
    _nouser94 = db.scalar(_sel94(User.id).where(User.telegram_id == 94103))
_card_global94 = admin_service.payment_card_for_user(_nouser94)
_card_akbar_pre94 = admin_service.payment_card_for_user(_buyer_akbar_id)
check("کاربر بدون پشتیبان و کاربرِ مدیرِ بدون کارت، کارت سراسری مدیر اصلی را می‌بینند",
      _card_global94["source"] == "global" and _card_global94["number"] == _common94.card_number_value()
      and _card_akbar_pre94["source"] == "global")

# صفحه «کارت پرداخت من» در پنل مدیر میانی + ثبت شماره کارت از طریق پیام
_htxt94, _hkb94 = _adm_h._admin_home_content(2001)
_upd94c, _q94c = _fake_cb("adm:mycard", tg=2001)
_ctx94c = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd94c, _ctx94c, "adm:mycard", 2001))
check("پنل مدیریت مدیر میانی دکمه «کارت پرداخت من» و صفحه ثبت کارت دارد",
      "adm:mycard" in _markup_cbs(_hkb94)
      and "کارت پرداخت اختصاصی من" in str(_q94c.edit_message_text.call_args.args[0])
      and "adm:mycardnum" in _markup_cbs(_q94c.edit_message_text.call_args.kwargs["reply_markup"]))
_upd94d = _NS(effective_user=_NS(id=2001),
              message=_NS(text="6037 9911 2222 2222", reply_text=_AMock()))
_ctx94d = _NS(user_data={"state": {"kind": "adm_my_card", "field": "number"}}, bot=_AMock())
_asyncio.run(_adm_h.handle_text(_upd94d, _ctx94d, _ctx94d.user_data["state"], "6037 9911 2222 2222"))
_own94 = admin_service.get_own_card(2001) or {}
admin_service.set_own_card(2001, "holder", "اکبر تست")
admin_service.set_own_card(2001, "note", "یادداشت اکبر")
_card_akbar94 = admin_service.payment_card_for_user(_buyer_akbar_id)
check("شماره کارت مدیر میانی ذخیره و برای کاربرانش همان کارت نمایش داده می‌شود",
      _own94.get("number") == "6037991122222222"
      and _card_akbar94["source"] == "admin" and _card_akbar94["admin_telegram_id"] == 2001
      and _card_akbar94["number"] == "6037991122222222" and _card_akbar94["holder"] == "اکبر تست"
      and "6037991122222222" in _common94.card_payment_lines(1000, tg_id=4101))
check("جستجوی «کارت من» برای مدیر میانی (بدون مجوز تنظیمات) هم کارت خودش را پیدا می‌کند",
      "adm:mycard" in {cb for _l, cb in _adm_h._search_settings(2001, "کارت من")})

# رسیدِ واریز به کارت مدیر میانی فقط توسط خودش (یا مدیر اصلی) بررسی می‌شود
_o94r = orders.create_order(_buyer_akbar_id, product_id, "card", server_id=server_id,
                            idempotency_key="v194-recowner")
with SessionLocal() as db:
    _rec94 = _PaymentReceipt(order_id=_o94r.id, user_id=_buyer_akbar_id,
                             photo_file_id="photo94", status="pending")
    db.add(_rec94); db.flush()
    _orow94 = db.get(Order, _o94r.id); _orow94.status = "reviewing"; db.commit()
    _rec94_id = _rec94.id
_upd94e, _q94e = _fake_cb(f"receipt:{_rec94_id}:a", tg=2002)
_ctx94e = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd94e, _ctx94e, f"receipt:{_rec94_id}:a", 2002))
with SessionLocal() as db:
    _rec94_after = db.get(_PaymentReceipt, _rec94_id)
check("مدیر میانی دیگر نمی‌تواند رسیدِ واریز به کارت مدیر دیگر را تأیید کند",
      "کارت مدیر دیگری" in str(_q94e.edit_message_text.call_args.args[0])
      and _rec94_after.status == "pending")
_upd94f, _q94f = _fake_cb(f"receipt:{_rec94_id}:r", tg=2001)
_ctx94f = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd94f, _ctx94f, f"receipt:{_rec94_id}:r", 2001))
with SessionLocal() as db:
    _rec94_rej = db.get(_PaymentReceipt, _rec94_id)
check("صاحب کارت اختصاصی می‌تواند رسید واریزشده به کارت خودش را بررسی (رد) کند",
      _rec94_rej.status == "rejected")

# حذف کارت مدیر میانی ← بازگشت به کارت مدیر اصلی و بررسی فقط توسط مدیر اصلی
admin_service.clear_own_card(2001)
_card_akbar94b = admin_service.payment_card_for_user(_buyer_akbar_id)
_o94r2 = orders.create_order(_buyer_akbar_id, product_id, "card", server_id=server_id,
                             idempotency_key="v194-recsuper")
with SessionLocal() as db:
    _rec94b = _PaymentReceipt(order_id=_o94r2.id, user_id=_buyer_akbar_id,
                              photo_file_id="photo94b", status="pending")
    db.add(_rec94b); db.flush()
    _orow94b = db.get(Order, _o94r2.id); _orow94b.status = "reviewing"; db.commit()
    _rec94b_id = _rec94b.id
_upd94g, _q94g = _fake_cb(f"receipt:{_rec94b_id}:a", tg=2001)
_ctx94g = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd94g, _ctx94g, f"receipt:{_rec94b_id}:a", 2001))
with SessionLocal() as db:
    _rec94b_after = db.get(_PaymentReceipt, _rec94b_id)
check("پس از حذف کارت اختصاصی، کارت مدیر اصلی نمایش داده می‌شود و فقط مدیر اصلی رسید را تأیید می‌کند",
      _card_akbar94b["source"] == "global"
      and "کارت مدیر اصلی" in str(_q94g.edit_message_text.call_args.args[0])
      and _rec94b_after.status == "pending")


print("== پاداش/تخفیف تمدید: خریدار و مدیر میانی (نسخه 1.3.95) ==")
admin_service.set_setting("referral_reward_percent", "10")
admin_service.set_setting("referral_discount_percent", "10")
admin_service.set_setting("referral_enabled", "true")
with SessionLocal() as db:
    _akbar_user95 = db.scalar(_sel94(User.id).where(User.telegram_id == 2001))
    _any_acc95 = db.scalar(_sel94(UserAccount.id).order_by(UserAccount.id.asc()))
    _b_akbar_ref95 = db.scalar(_sel94(User.referrer_id).where(User.id == _buyer_akbar_id))
_bal_bak_pre95 = wallet.get_balance(_buyer_akbar_id)
_bal_ak_pre95 = wallet.get_balance(_akbar_user95)
_o95 = orders.create_order(_buyer_akbar_id, product_id, "wallet", server_id=server_id,
                           account_id=_any_acc95, idempotency_key="v195-renew-mid")
orders.mark_paid(_o95.id)
with SessionLocal() as db:
    _comms95 = {c.type: (c.beneficiary_user_id, c.amount)
                for c in db.query(Commission).filter_by(order_id=_o95.id).all()}
    _snap95 = db.get(Order, _o95.id).commission_snapshot or {}
check("روی تمدید، تخفیف خریدارِ مشتری مدیر میانی (بدون معرف کاربر) به کیف پول خریدار واریز شد",
      _b_akbar_ref95 is None and _snap95.get("is_renewal") is True
      and _snap95.get("referral_discount_amount") == 30000
      and wallet.get_balance(_buyer_akbar_id) == _bal_bak_pre95 + 30000)
check("روی تمدید، پاداش مدیر میانی (پشتیبان فروش) به کیف پول او واریز شد",
      _comms95.get("support_renewal") == (_akbar_user95, 30000)
      and wallet.get_balance(_akbar_user95) == _bal_ak_pre95 + 30000)
orders.mark_paid(_o95.id)
check("تسویه دوباره، تخفیف و پاداش تمدید مدیر میانی را تکرار نمی‌کند",
      wallet.get_balance(_buyer_akbar_id) == _bal_bak_pre95 + 30000
      and wallet.get_balance(_akbar_user95) == _bal_ak_pre95 + 30000)
_o95f = orders.create_order(_buyer_akbar_id, product_id, "wallet", server_id=server_id,
                            idempotency_key="v195-first-mid")
with SessionLocal() as db:
    _snap95f = db.get(Order, _o95f.id).commission_snapshot or {}
    _comms95f = [c.type for c in db.query(Commission).filter_by(order_id=_o95f.id).all()]
check("خرید اول مشتری مدیر میانی بدون معرف: تخفیف خریدار دارد ولی پاداش تمدید ندارد (نسخه 1.3.111)",
      _snap95f.get("is_renewal") is False and _snap95f.get("referral_discount_amount") == 30000
      and _snap95f.get("support_renewal_reward_percent") == 0.0
      and "support_renewal" not in _comms95f)

# تمدید مشتری‌ای که معرفش خودِ مدیر میانی است: فقط یک پاداش (معرف)، نه دوباره‌کاری
with SessionLocal() as db:
    db.add(User(telegram_id=95101, first_name="مشتری۹۵", referrer_id=_akbar_user95,
                support_admin_id=_akbar_id)); db.commit()
    _buy95_id = db.scalar(_sel94(User.id).where(User.telegram_id == 95101))
_bal_ak_pre95b = wallet.get_balance(_akbar_user95)
_o95d = orders.create_order(_buy95_id, product_id, "wallet", server_id=server_id,
                            account_id=_any_acc95, idempotency_key="v195-renew-dup")
orders.mark_paid(_o95d.id)
with SessionLocal() as db:
    _comms95d = {c.type: c.amount for c in db.query(Commission).filter_by(order_id=_o95d.id).all()}
check("اگر معرف کاربر همان مدیر میانی باشد، روی تمدید فقط یک پاداش پرداخت می‌شود",
      _comms95d.get("referrer") == 30000 and "support_renewal" not in _comms95d
      and wallet.get_balance(_akbar_user95) == _bal_ak_pre95b + 30000
      and wallet.get_balance(_buy95_id) == 30000)

# تمدید مشتری دارای معرف کاربر (بدون مدیر میانی): رفتار خرید حفظ می‌شود
_bal_buy_pre95 = wallet.get_balance(_buy94_id)
_bal_ref_pre95 = wallet.get_balance(_ref94_id)
_o95r = orders.create_order(_buy94_id, product_id, "wallet", server_id=server_id,
                            account_id=_any_acc95, idempotency_key="v195-renew-ref")
orders.mark_paid(_o95r.id)
with SessionLocal() as db:
    _comms95r = {c.type: c.amount for c in db.query(Commission).filter_by(order_id=_o95r.id).all()}
check("روی تمدیدِ مشتری دارای معرف، تخفیف خریدار و پاداش معرف مثل خرید اعمال می‌شود",
      _comms95r.get("referrer") == 30000 and "support_renewal" not in _comms95r
      and wallet.get_balance(_buy94_id) == _bal_buy_pre95 + 30000
      and wallet.get_balance(_ref94_id) == _bal_ref_pre95 + 30000)


print("== تقسیم پاداش معرف بین معرف و مدیر میانی در تمدیدها (نسخه 1.3.96) ==")
# درصدها: پاداش ۱۰٪ و تخفیف ۱۰٪ (از بخش 1.3.95 برقرار است)
with SessionLocal() as db:
    _ref96 = User(telegram_id=96101, first_name="معرف۹۶")
    db.add(_ref96); db.flush()
    _buy96 = User(telegram_id=96102, first_name="خریدار۹۶", referrer_id=_ref96.id,
                  support_admin_id=_akbar_id)
    db.add(_buy96); db.flush()
    _acc96 = UserAccount(user_id=_buy96.id, username="acc96user", password_encrypted="x",
                         server_id=server_id, product_id=product_id, status="active")
    db.add(_acc96); db.commit()
    _ref96_id, _buy96_id, _acc96_id = _ref96.id, _buy96.id, _acc96.id
_ak_user96 = db.scalar(_sel94(User.id).where(User.telegram_id == 2001))
_bal_ref96 = wallet.get_balance(_ref96_id)
_bal_ak96 = wallet.get_balance(_ak_user96)
_bal_buy96 = wallet.get_balance(_buy96_id)

# خرید اول: کل پاداش به معرف
_o96buy = orders.create_order(_buy96_id, product_id, "wallet", server_id=server_id,
                              idempotency_key="v196-firstbuy")
orders.mark_paid(_o96buy.id)
with SessionLocal() as db:
    _comms96b = {c.type: (c.beneficiary_user_id, c.amount)
                 for c in db.query(Commission).filter_by(order_id=_o96buy.id).all()}
check("خرید اول با معرفِ غیر مدیر میانی: پاداش بین معرف و مدیر میانی نصف می‌شود",
      _comms96b.get("referrer") == (_ref96_id, 15000)
      and _comms96b.get("support_reward") == (_ak_user96, 15000)
      and wallet.get_balance(_ref96_id) == _bal_ref96 + 15000
      and wallet.get_balance(_ak_user96) == _bal_ak96 + 15000
      and wallet.get_balance(_buy96_id) == _bal_buy96 + 30000)
_bal_ref96 += 15000; _bal_ak96 += 15000; _bal_buy96 += 30000

# تمدید اول با معرفِ غیر مدیر میانی: پاداش نصف‌نصف
_o961 = orders.create_order(_buy96_id, product_id, "wallet", server_id=server_id,
                            account_id=_acc96_id, idempotency_key="v196-renew1")
orders.mark_paid(_o961.id)
with SessionLocal() as db:
    _comms961 = {c.type: (c.beneficiary_user_id, c.amount)
                 for c in db.query(Commission).filter_by(order_id=_o961.id).all()}
    _snap961 = db.get(Order, _o961.id).commission_snapshot or {}
check("تمدید اول: معرف دیگر پاداشی نمی‌گیرد و کل درصد پاداش به مدیر میانی می‌رسد",
      _snap961.get("prior_paid_renewals") == 0
      and "referrer" not in _comms961
      and _comms961.get("support_renewal") == (_ak_user96, 30000)
      and wallet.get_balance(_ref96_id) == _bal_ref96
      and wallet.get_balance(_ak_user96) == _bal_ak96 + 30000
      and wallet.get_balance(_buy96_id) == _bal_buy96 + 30000)
_bal_ak96 += 30000; _bal_buy96 += 30000

# تمدید دوم و سوم: معرف دیگر پاداشی نمی‌گیرد، کل درصد برای مدیر میانی است
for _n96, _key96 in ((2, "v196-renew2"), (3, "v196-renew3")):
    _o96n = orders.create_order(_buy96_id, product_id, "wallet", server_id=server_id,
                                account_id=_acc96_id, idempotency_key=_key96)
    orders.mark_paid(_o96n.id)
    with SessionLocal() as db:
        _comms96n = {c.type: (c.beneficiary_user_id, c.amount)
                     for c in db.query(Commission).filter_by(order_id=_o96n.id).all()}
        _snap96n = db.get(Order, _o96n.id).commission_snapshot or {}
    check(f"تمدید {_n96}: معرف پاداشی نمی‌گیرد و کل درصد پاداش به مدیر میانی می‌رسد",
          _snap96n.get("prior_paid_renewals") == _n96 - 1
          and "referrer" not in _comms96n
          and _comms96n.get("support_renewal") == (_ak_user96, 30000)
          and wallet.get_balance(_ref96_id) == _bal_ref96
          and wallet.get_balance(_ak_user96) == _bal_ak96 + 30000
          and wallet.get_balance(_buy96_id) == _bal_buy96 + 30000)
    _bal_ak96 += 30000; _bal_buy96 += 30000


print("== تقسیم پاداش خرید اول هنگام تأیید پرداخت + تمدید بدون پاداش معرف (نسخه 1.3.97) ==")
# خرید اول کارتی: پشتیبان (مدیر میانی) هنگام تأیید رسید مشخص می‌شود؛ پاداش باید نصف شود.
with SessionLocal() as db:
    _ref97 = User(telegram_id=97101, first_name="معرف۹۷")
    db.add(_ref97); db.flush()
    _buy97 = User(telegram_id=97102, first_name="خریدار۹۷", referrer_id=_ref97.id)
    db.add(_buy97); db.commit()
    _ref97_id, _buy97_id = _ref97.id, _buy97.id
_ak_user97 = db.scalar(_sel94(User.id).where(User.telegram_id == 2001))
_bal_ref97 = wallet.get_balance(_ref97_id)
_bal_ak97 = wallet.get_balance(_ak_user97)
_o97 = orders.create_order(_buy97_id, product_id, "card", server_id=server_id,
                           idempotency_key="v197-first-card")
with SessionLocal() as db:
    _snap97pre = db.get(Order, _o97.id).commission_snapshot or {}
    _comms97pre = {c.type: c.amount for c in db.query(Commission).filter_by(order_id=_o97.id).all()}
check("قبل از پرداخت، پورسانت معرف خرید اول کامل ثبت شده (تقسیم در تسویه انجام می‌شود)",
      _snap97pre.get("support_admin_id") is None
      and _comms97pre.get("referrer") == 30000 and "support_reward" not in _comms97pre)
orders.mark_paid(_o97.id, paid_by=2001)  # تأیید توسط مدیر میانی (اکبر)
with SessionLocal() as db:
    _comms97 = {c.type: (c.beneficiary_user_id, c.amount)
                for c in db.query(Commission).filter_by(order_id=_o97.id).all()}
check("با تأیید مدیر میانی، پاداش خرید اول بین معرف و مدیر میانی نصف می‌شود",
      _comms97.get("referrer") == (_ref97_id, 15000)
      and _comms97.get("support_reward") == (_ak_user97, 15000)
      and wallet.get_balance(_ref97_id) == _bal_ref97 + 15000
      and wallet.get_balance(_ak_user97) == _bal_ak97 + 15000
      and wallet.get_balance(_buy97_id) == 30000)
orders.mark_paid(_o97.id, paid_by=2001)
check("تکرار تسویه، تقسیم پاداش خرید اول را دوباره انجام نمی‌دهد",
      wallet.get_balance(_ref97_id) == _bal_ref97 + 15000
      and wallet.get_balance(_ak_user97) == _bal_ak97 + 15000)
# خرید اول بدون مدیر میانی: کل پاداش برای معرف می‌ماند (تقسیم انجام نمی‌شود)
with SessionLocal() as db:
    _buy97b = User(telegram_id=97103, first_name="خریدار۹۷ب", referrer_id=_ref97_id)
    db.add(_buy97b); db.commit()
    _buy97b_id = _buy97b.id
_o97b = orders.create_order(_buy97b_id, product_id, "wallet", server_id=server_id,
                            idempotency_key="v197-first-nomid")
orders.mark_paid(_o97b.id)
with SessionLocal() as db:
    _comms97b = {c.type: c.amount for c in db.query(Commission).filter_by(order_id=_o97b.id).all()}
check("خرید اول بدون مدیر میانی: کل پاداش به معرف می‌رسد",
      _comms97b.get("referrer") == 30000 and "support_reward" not in _comms97b
      and wallet.get_balance(_ref97_id) == _bal_ref97 + 15000 + 30000)


print("== یوزرنیم کانفیگ از یوزرنیم تلگرام کاربر + پسوند حرف‌عدددار (نسخه‌های 1.3.98 تا 1.3.103) ==")
from app.mikrotik import user_manager as _um98
from app.models import TestAccountConfig as _TestCfg98
_created98 = {}

def _fake_create98(server_id, username, password, profile, shared=None, **kw):
    _created98["username"] = username
    return {"name": username}

def _fake_ensure98(server_id, name, vol, dur):
    return name

_um98.create_user = _fake_create98
_um98.ensure_profile_and_limitation = _fake_ensure98
from app.services.provisioning import gen_account_username as _gen_acc_un98

with SessionLocal() as db:
    _u98a = User(telegram_id=98101, first_name="Shop", username="ShopUser_98")
    _u98b = User(telegram_id=98102, first_name="TestFan", username="TestFan")
    _u98c = User(telegram_id=98103, first_name="NoUsername")
    _u98d = User(telegram_id=98104, first_name="Long", username="a" * 32)
    db.add_all([_u98a, _u98b, _u98c, _u98d]); db.commit()
    _u98a_id, _u98b_id, _u98c_id, _u98d_id = _u98a.id, _u98b.id, _u98c.id, _u98d.id
    _long98 = db.get(User, _u98d_id)
with SessionLocal() as db:
    _cand_long98 = _gen_acc_un98(db, _long98, server_id)
check("یوزرنیم بلند تلگرام برای سقف ۲۷ کاراکتری کانفیگ کوتاه می‌شود",
      len(_cand_long98) <= 27 and _cand_long98.rsplit("_", 1)[-1].isalnum())

_o98 = orders.create_order(_u98a_id, product_id, "wallet", server_id=server_id,
                           idempotency_key="v198-buy-username")
_r98 = provisioning.provision_order(_o98.id)
check("خرید پولی: یوزرنیم کانفیگ از یوزرنیم تلگرام کاربر + آندرلاین + عدد ساخته می‌شود",
      _r98["username"].startswith("shopuser_98_admin")
      and "_admin" in _r98["username"] and len(_r98["username"].rsplit("_", 1)[-1]) == 6 and _r98["username"].rsplit("_", 1)[-1].isalnum() and any(c.isalpha() for c in _r98["username"].rsplit("_", 1)[-1]) and any(c.isdigit() for c in _r98["username"].rsplit("_", 1)[-1])
      and len(_r98["username"]) <= 27
      and _created98.get("username") == _r98["username"])

with SessionLocal() as db:
    _cfg98 = db.query(_TestCfg98).order_by(_TestCfg98.id).first()
    _cfg98.server_id = server_id
    _cfg98.is_active = True
    _cfg98.um_profile_name = None
    _cfg98.max_per_user = 10
    db.commit()
_r98t = _usr_h._create_test_account_sync(_u98b_id, 98102)
check("اکانت تست رایگان: یوزرنیم کانفیگ هم از یوزرنیم تلگرام کاربر + عدد ساخته می‌شود",
      _r98t["username"].startswith("testfan_admin")
      and "_admin" in _r98t["username"] and len(_r98t["username"].rsplit("_", 1)[-1]) == 6 and _r98t["username"].rsplit("_", 1)[-1].isalnum() and any(c.isalpha() for c in _r98t["username"].rsplit("_", 1)[-1]) and any(c.isdigit() for c in _r98t["username"].rsplit("_", 1)[-1]))

_o98n = orders.create_order(_u98c_id, product_id, "wallet", server_id=server_id,
                            idempotency_key="v198-buy-nousername")
_r98n = provisioning.provision_order(_o98n.id)
check("کاربر بدون یوزرنیم تلگرام: پایه یوزرنیم کانفیگ «id» + آیدی تلگرام اوست + پسوند حرف‌عدددار",
      _r98n["username"].startswith("id98103_admin")
      and "_admin" in _r98n["username"] and len(_r98n["username"].rsplit("_", 1)[-1]) == 6 and _r98n["username"].rsplit("_", 1)[-1].isalnum() and any(c.isalpha() for c in _r98n["username"].rsplit("_", 1)[-1]) and any(c.isdigit() for c in _r98n["username"].rsplit("_", 1)[-1]))


print("== پاک‌شدن سابقه چت مدیران: ردیابی فایل/ویدئو + حذف ورودی فلو + /start مدیر میانی (نسخه 1.3.100) ==")
from telegram.ext import ExtBot as _ExtBot100
_bot100 = object.__new__(_bot_main._TrackingExtBot)
_common._TRACKED_MSG_IDS.pop(111, None)
admin_service.set_setting("admin_msg_ids:111", "[]")
_bot100._track((111,), {"chat_id": 111}, _NS(message_id=9101))
_bot100._track((111,), {"chat_id": 111}, [_NS(message_id=9102), _NS(message_id=9103)])
check("پیام‌های فایل/ویدئوی ارسالی ربات هم در چت مدیر ردیابی می‌شوند",
      _common.tracked_message_ids(111) == [9101, 9102, 9103]
      and _bot_main._TrackingExtBot.send_document is not _ExtBot100.send_document
      and _bot_main._TrackingExtBot.send_video is not _ExtBot100.send_video
      and _bot_main._TrackingExtBot.send_photo is not _ExtBot100.send_photo)
_common._TRACKED_MSG_IDS.pop(111, None)

# ویدیوی ورودی مدیر در فلو ساخت آموزش بعد از پردازش از سابقه چت حذف می‌شود
_ctx100 = _NS(user_data={"state": {"kind": "adm_tut_new", "os": "android",
                                   "step": 1, "buf": {}}}, bot=_AMock())
_upd100 = _NS(callback_query=None, effective_user=_NS(id=111),
              effective_chat=_NS(id=111),
              message=_NS(video=_NS(file_id="vid100"), animation=None, document=None,
                          message_id=9201, reply_text=_AMock()))
_asyncio.run(_bot_main.media_router(_upd100, _ctx100))
check("ویدیوی آموزشِ ارسالی مدیر بعد از ثبت، از سابقه چت پاک می‌شود و مرحله به توضیح می‌رود",
      [c.kwargs.get("message_id") for c in _ctx100.bot.delete_message.call_args_list] == [9201]
      and _ctx100.user_data["state"].get("step") == 2
      and _ctx100.user_data["state"].get("buf", {}).get("file_id") == "vid100")

# /start مدیر میانی (نه فقط مدیر اصلی) سابقه چتش را پاک می‌کند و پنل می‌بیند
admin_service.set_setting("admin_msg_ids:2001", "[]")
_common._TRACKED_MSG_IDS[2001] = [9302, 9303]
_ctx100b = _NS(user_data={"state": {"kind": "adm_tut_new", "step": 2}}, bot=_AMock())
_upd100b = _NS(effective_user=_NS(id=2001, first_name="اکبر", last_name=None,
                                  username="akbar_vpn"),
               effective_chat=_NS(id=2001),
               message=_NS(message_id=9301, text="/start", reply_text=_AMock()))
_asyncio.run(_bot_main.start(_upd100b, _ctx100b))
_deleted100 = sorted(c.kwargs.get("message_id")
                       for c in _ctx100b.bot.delete_message.call_args_list)
check("مدیر میانی با /start: پیام استارت و سابقه قبلی پاک و پنل مدیریت ارسال می‌شود",
      _deleted100 == [9301, 9302, 9303]
      and 9302 not in _common.tracked_message_ids(2001)
      and 9303 not in _common.tracked_message_ids(2001)
      and _ctx100b.bot.send_message.await_count >= 1
      and _ctx100b.user_data == {})
_common._TRACKED_MSG_IDS.pop(2001, None)


print("== ردیابی پیام‌های ورودی مدیر در media_router + جایگزین chat_id (نسخه 1.3.101) ==")
admin_service.set_setting("admin_msg_ids:111", "[]")
_common._TRACKED_MSG_IDS.pop(111, None)
_ctx101 = _NS(user_data={}, bot=_AMock())
_upd101 = _NS(callback_query=None, effective_user=_NS(id=111),
              effective_chat=_NS(id=111),
              message=_NS(document=_NS(file_id="doc101"), video=None, animation=None,
                          video_note=None, message_id=9401, reply_text=_AMock()))
_asyncio.run(_bot_main.media_router(_upd101, _ctx101))
check("فایل ارسالی مدیر خارج از فلو هم ردیابی می‌شود تا در پاک‌سازی بعدی حذف گردد",
      9401 in _common.tracked_message_ids(111))
_common._TRACKED_MSG_IDS.pop(111, None)

_ctx101b = _NS(user_data={"state": {"kind": "adm_tut_new", "os": "android",
                                    "step": 1, "buf": {}}}, bot=_AMock())
_upd101b = _NS(callback_query=None, effective_user=_NS(id=111), effective_chat=None,
               message=_NS(video=_NS(file_id="vid101"), video_note=None, animation=None,
                           document=None, message_id=9402, reply_text=_AMock()))
_asyncio.run(_bot_main.media_router(_upd101b, _ctx101b))
check("حذف ویدیوی فلو با جایگزین آیدی کاربر برای chat_id هم کار می‌کند",
      [(c.kwargs.get("chat_id"), c.kwargs.get("message_id"))
       for c in _ctx101b.bot.delete_message.call_args_list] == [(111, 9402)])
_common._TRACKED_MSG_IDS.pop(111, None)


print("== ردیابی سراسری همه پیام‌های ورودی مدیر برای پاک‌شدن کل سابقه چت (نسخه 1.3.102) ==")
admin_service.set_setting("admin_msg_ids:111", "[]")
_common._TRACKED_MSG_IDS.pop(111, None)
_upd102 = _NS(message=_NS(message_id=9501), effective_chat=_NS(id=111),
              effective_user=_NS(id=111), callback_query=None)
_asyncio.run(_bot_main._track_incoming(_upd102, _NS(user_data={}, bot=_AMock())))
_upd102b = _NS(message=_NS(message_id=9502), effective_chat=_NS(id=888090),
               effective_user=_NS(id=888090), callback_query=None)
_asyncio.run(_bot_main._track_incoming(_upd102b, _NS(user_data={}, bot=_AMock())))
_app102 = _bot_main.build_application()
_group102 = _app102.handlers.get(-1) or []
check("همه پیام‌های ورودی مدیر (هر نوعی) ردیابی می‌شوند و ردیاب قبل از هندلرها ثبت است",
      9501 in _common.tracked_message_ids(111)
      and _common.tracked_message_ids(888090) == []
      and any(getattr(_h, "callback", None) is _bot_main._track_incoming for _h in _group102))
_bot102 = _AMock()
_asyncio.run(_common.clear_admin_chat_history(_bot102, 111))
check("با پاک‌سازی سابقه، پیام ورودی ثبت‌شده مدیر هم حذف می‌شود",
      [c.kwargs.get("message_id") for c in _bot102.delete_message.call_args_list] == [9501]
      and _common.tracked_message_ids(111) == [])
_common._TRACKED_MSG_IDS.pop(111, None)


print("== نماینده فروش رسید مشتری خودش را تأیید می‌کند + یوزرنیم admin+آیدی‌مسئول‌فروش + گزارش مدیر اصلی (نسخه 1.3.103) ==")
# ۱) فرمت جدید یوزرنیم: پایه + _admin{آیدی مسئول فروش} + _شش‌حرف‌عدد (نسخه 1.3.108)
_o103a = orders.create_order(_u98a_id, product_id, "wallet", server_id=server_id,
                             idempotency_key="v1103-second-account")
_r103a = provisioning.provision_order(_o103a.id)
check("یوزرنیم کانفیگ پایه + _admin{آیدی مسئول فروش} + _شش‌حرف‌عدد است و اکانت دوم پسوند تصادفی متفاوت دارد (نسخه 1.3.108)",
      _r98["username"].startswith("shopuser_98_admin")
      and _r103a["username"].startswith("shopuser_98_admin")
      and _r103a["username"] != _r98["username"]
      and len(_r103a["username"].rsplit("_", 1)[-1]) == 6
      and _r103a["username"].rsplit("_", 1)[-1].isalnum()
      and len(_r103a["username"]) <= 27)
# ۲) نماینده رسید مشتری خودش را تأیید می‌کند (محصول تحویل + ثبت تأییدکننده)
from app.models import Seller as _Seller103
with SessionLocal() as _db103:
    _seller103 = _db103.query(_Seller103).filter_by(telegram_id=1001).first()
    _seller_user103 = _db103.query(User).filter_by(telegram_id=1001).first()
    _buyer103 = User(telegram_id=5101, first_name="Buyer103", referrer_id=_seller_user103.id)
    _db103.add(_buyer103); _db103.commit()
    _buyer103_id = _seller103_id = None
    _buyer103_id, _seller103_id = _buyer103.id, _seller103.id
_o103 = orders.create_order(_buyer103_id, product_id, "card", server_id=server_id,
                            seller_id=_seller103_id, idempotency_key="v1103-seller-sale")
with SessionLocal() as _db103:
    _rec103 = _PaymentReceipt(order_id=_o103.id, user_id=_buyer103_id,
                              photo_file_id="photo103", status="pending")
    _db103.add(_rec103); _db103.flush()
    _orow103 = _db103.get(Order, _o103.id); _orow103.status = "reviewing"; _db103.commit()
    _rec103_id = _rec103.id
_upd103, _q103 = _fake_cb(f"sellerrec:{_rec103_id}:a", tg=1001)
_ctx103 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd103, _ctx103, f"sellerrec:{_rec103_id}:a", 1001))
with SessionLocal() as _db103:
    _rec103_after = _db103.get(_PaymentReceipt, _rec103_id)
    _ord103_after = _db103.get(Order, _o103.id)
    _acc103 = _db103.query(UserAccount).filter_by(order_id=_o103.id).first()
check("نماینده فروش رسید مشتری خودش را تأیید کرد و محصول تحویل داده شد",
      _rec103_after.status == "approved" and _rec103_after.reviewed_by_seller_id == _seller103_id
      and _ord103_after.status == "paid" and _acc103 is not None)
# ۳) غیرنماینده نمی‌تواند از مسیر نماینده رسید بررسی کند
_o103b = orders.create_order(_buyer103_id, product_id, "card", server_id=server_id,
                             seller_id=_seller103_id, idempotency_key="v1103-seller-sale2")
with SessionLocal() as _db103:
    _rec103b = _PaymentReceipt(order_id=_o103b.id, user_id=_buyer103_id,
                               photo_file_id="photo103b", status="pending")
    _db103.add(_rec103b); _db103.flush()
    _orow103b = _db103.get(Order, _o103b.id); _orow103b.status = "reviewing"; _db103.commit()
    _rec103b_id = _rec103b.id
_upd103b, _q103b = _fake_cb(f"sellerrec:{_rec103b_id}:r", tg=2001)
_ctx103b = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd103b, _ctx103b, f"sellerrec:{_rec103b_id}:r", 2001))
with SessionLocal() as _db103:
    _rec103b_after = _db103.get(_PaymentReceipt, _rec103b_id)
check("کاربر غیرنماینده نمی‌تواند رسید را از مسیر نماینده رد کند",
      "نماینده فروش نیستید" in str(_q103b.edit_message_text.call_args.args[0])
      and _rec103b_after.status == "pending")
# ۴) نماینده همان رسید را رد می‌کند (بازگشت کیف پول + ثبت ردکننده)
_upd103c, _q103c = _fake_cb(f"sellerrec:{_rec103b_id}:r", tg=1001)
_ctx103c = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd103c, _ctx103c, f"sellerrec:{_rec103b_id}:r", 1001))
with SessionLocal() as _db103:
    _rec103b_rej = _db103.get(_PaymentReceipt, _rec103b_id)
check("نماینده فروش رسید مشتری خودش را رد کرد و ردکننده ثبت شد",
      _rec103b_rej.status == "rejected" and _rec103b_rej.reviewed_by_seller_id == _seller103_id)
# ۵) گزارش مدیر اصلی: فروش تأییدشده نماینده در rep_approved هست و جمع کل درست است
_rep103 = admin_service.reports()
check("گزارش مدیر اصلی فروش‌های تأییدشده توسط نماینده را با جمع مبالغ نشان می‌دهد",
      any(e["kind"] == "نماینده" and e["count"] >= 1 and e["total"] > 0
          for e in _rep103["rep_approved"])
      and _rep103["rep_approved_total"] == sum(e["total"] for e in _rep103["rep_approved"]))


print("== لینک دعوت نماینده: دکمه پنل + ساخت رکورد کاربر + انتساب مشتری + ارسال هنگام ساخت (نسخه 1.3.104) ==")
# ۱) با ساخت نماینده، رکورد کاربر او هم ساخته می‌شود تا لینک دعوتش کار کند
_s104 = admin_service.create_seller({"telegram_id": 5201, "full_name": "نماینده لینک",
                                     "commission_rate": 5})
with SessionLocal() as _db104:
    _seller_user104 = _db104.query(User).filter_by(telegram_id=5201).first()
check("با ساخت نماینده، رکورد کاربر او برای انتساب لینک دعوت ساخته می‌شود",
      _s104.telegram_id == 5201 and _seller_user104 is not None)
# ۲) کاربر جدیدی که با لینک نماینده (ref=5201) وارد شود، معرفش همان نماینده ثبت می‌شود
_upd104 = _NS(message=_NS(text="/start ref=5201"),
              effective_user=_NS(id=6201, first_name="New104", last_name=None, username="new104"))
_nu104 = _common.get_or_create_user(_upd104)
check("کاربر واردشده با لینک نماینده به‌عنوان مشتری همان نماینده ثبت می‌شود",
      _nu104.referrer_id == _seller_user104.id)
# ۳) دکمه «لینک دعوت من» در پنل نماینده هست و صفحه‌اش لینک + تعداد دعوت‌شده‌ها را نشان می‌دهد
_upd104p, _q104p = _fake_cb("seller", tg=1001)
_ctx104p = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd104p, _ctx104p, "seller", 1001))
_kb104p = _q104p.edit_message_text.call_args.kwargs.get("reply_markup")
_cbs104p = [b.callback_data for _row in _kb104p.inline_keyboard for b in _row]
_upd104l, _q104l = _fake_cb("seller_link", tg=1001)
_ctx104l = _NS(user_data={}, bot=_AMock())
_ctx104l.bot.get_me = _AMock(return_value=_NS(username="TestBot"))
_asyncio.run(_usr_h.handle_callback(_upd104l, _ctx104l, "seller_link", 1001))
_txt104l = str(_q104l.edit_message_text.call_args.args[0])
_kb104l = _q104l.edit_message_text.call_args.kwargs.get("reply_markup")
_copy104 = [getattr(_b.copy_text, "text", None) for _row in _kb104l.inline_keyboard
            for _b in _row if getattr(_b, "copy_text", None)]
check("پنل نماینده دکمه لینک دعوت دارد و صفحه لینک، لینک اختصاصی و تعداد دعوت‌شده‌ها را نشان می‌دهد",
      "seller_link" in _cbs104p
      and "https://t.me/TestBot?start=ref_1001" in _txt104l
      and "به ربات آمده‌اند:" in _txt104l)
check("لینک دعوت نماینده با یک ضربه کپی می‌شود (دکمه copy_text + لینک <code>) (نسخه 1.3.105)",
      _copy104 == ["https://t.me/TestBot?start=ref_1001"]
      and "<code>https://t.me/TestBot?start=ref_1001</code>" in _txt104l
      and _q104l.edit_message_text.call_args.kwargs.get("parse_mode") == "HTML")
# ۴) غیرنماینده لینک دعوت نماینده نمی‌گیرد
_upd104x, _q104x = _fake_cb("seller_link", tg=2001)
_ctx104x = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd104x, _ctx104x, "seller_link", 2001))
check("کاربر غیرنماینده به لینک دعوت نماینده دسترسی ندارد",
      "نماینده فروش نیستید" in str(_q104x.edit_message_text.call_args.args[0]))
# ۵) هنگام ساخت نماینده از پنل مدیریت، لینک برای خود نماینده ارسال و به مدیر هم نشان داده می‌شود
_upd104c = _NS(message=_NS(text="10", reply_text=_AMock()),
               effective_user=_NS(id=111), callback_query=None)
_ctx104c = _NS(user_data={"state": {"kind": "adm_seller_new", "step": 2,
                                    "buf": {"telegram_id": "5301", "full_name": "نماینده ساخت"}}},
               bot=_AMock())
_ctx104c.bot.get_me = _AMock(return_value=_NS(username="TestBot"))
_asyncio.run(_adm_h.handle_text(_upd104c, _ctx104c, _ctx104c.user_data["state"], "10"))
_dm104 = [c for c in _ctx104c.bot.send_message.call_args_list
          if c.kwargs.get("chat_id") == 5301]
_admin_txt104 = str(_upd104c.message.reply_text.call_args.args[0])
check("هنگام ساخت نماینده، لینک دعوت برای خودش ارسال و در پاسخ مدیر نمایش داده می‌شود",
      len(_dm104) == 1 and "start=ref_5301" in str(_dm104[0].kwargs.get("text"))
      and "start=ref_5301" in _admin_txt104)
check("لینک دعوت ارسالی هنگام ساخت نماینده هم داخل <code> است تا با ضربه کپی شود (نسخه 1.3.105)",
      "<code>https://t.me/TestBot?start=ref_5301</code>" in str(_dm104[0].kwargs.get("text"))
      and _dm104[0].kwargs.get("parse_mode") == "HTML")


print("== یادآوری تمدید سرویس برای مدیر اصلی ارسال نمی‌شود (نسخه 1.3.106) ==")
from datetime import datetime as _dt106, timedelta as _td106, timezone as _tz106
from app.scheduler import jobs as _jobs106
with SessionLocal() as _db106:
    _owner106 = _db106.query(User).filter_by(telegram_id=111).first()
    if not _owner106:
        _owner106 = User(telegram_id=111, first_name="Owner106")
        _db106.add(_owner106); _db106.flush()
    _reg106 = _db106.query(User).filter_by(telegram_id=888106).first()
    if not _reg106:
        _reg106 = User(telegram_id=888106, first_name="Reg106")
        _db106.add(_reg106); _db106.flush()
    _exp106 = _dt106.now(_tz106.utc) + _td106(days=2)
    _db106.add(UserAccount(user_id=_owner106.id, username="owneracc106",
                           password_encrypted="", server_id=server_id,
                           status="active", expires_at=_exp106))
    _db106.add(UserAccount(user_id=_reg106.id, username="regacc106",
                           password_encrypted="", server_id=server_id,
                           status="active", expires_at=_exp106))
    _db106.commit()
_bot106 = _NS(send_message=_AMock(return_value=_NS(message_id=77, chat=_NS(id=999))))
_asyncio.run(_jobs106.send_expiry_reminders(_bot106))
_chats106 = [c.kwargs.get("chat_id") for c in _bot106.send_message.call_args_list]
check("یادآوری تمدید سرویس برای مدیر اصلی نیامد ولی برای کاربر عادی آمد",
      111 not in _chats106 and 888106 in _chats106)


print("== بهینه‌سازی: کش تنظیمات/متن‌ها + ایندکس مرکب + WAL + جاب انقضای ستونی (نسخه 1.3.107) ==")
from app.models import SystemSetting as _SS107
admin_service.set_setting("opt107_key", "a")
_ck107a = admin_service.get_setting("opt107_key")
admin_service.set_setting("opt107_key", "b")
_ck107b = admin_service.get_setting("opt107_key")
admin_service.set_setting("admin_msg_ids:107", "[1]")
with SessionLocal() as _db107:
    _row107 = _db107.query(_SS107).filter_by(key="admin_msg_ids:107").first()
    _row107.value = "[2]"; _db107.commit()
admin_service.set_message_text("opt107_msg", "متن اول")
_m107a = admin_service.get_message_text("opt107_msg")
admin_service.set_message_text("opt107_msg", "متن دوم")
check("کش تنظیمات و متن‌های نمایشی با setter به‌روز می‌شوند و admin_msg_ids کش نمی‌شود",
      _ck107a == "a" and _ck107b == "b"
      and admin_service.get_setting("admin_msg_ids:107") == "[2]"
      and _m107a == "متن اول"
      and admin_service.get_message_text("opt107_msg") == "متن دوم")
from sqlalchemy import inspect as _sa_inspect107, text as _sa_text107
from app.database import engine as _engine107
_idx107 = {ix["name"] for ix in _sa_inspect107(_engine107).get_indexes("user_accounts")}
with _engine107.connect() as _conn107:
    _jm107 = _conn107.execute(_sa_text107("PRAGMA journal_mode")).scalar()
check("ایندکس مرکب مسیر داغ ساخته شده و حالت WAL روی SQLite فعال است",
      "ix_opt_user_accounts_status_expires" in _idx107
      and str(_jm107).lower() == "wal")
from datetime import datetime as _dt107, timedelta as _td107, timezone as _tz107
with SessionLocal() as _db107:
    _u107 = _db107.query(User).filter_by(telegram_id=888107).first()
    if not _u107:
        _u107 = User(telegram_id=888107, first_name="Exp107")
        _db107.add(_u107); _db107.flush()
    _db107.add(UserAccount(user_id=_u107.id, username="expacc107", password_encrypted="",
                           server_id=server_id, status="active",
                           expires_at=_dt107.now(_tz107.utc) - _td107(days=1)))
    _db107.commit()
_dis107 = []
_orig_dis107 = _jobs106.um.disable_user
_jobs106.um.disable_user = lambda _sid, _uname: _dis107.append((_sid, _uname))
try:
    _jobs106.check_expiry_job()
finally:
    _jobs106.um.disable_user = _orig_dis107
with SessionLocal() as _db107:
    _acc107 = _db107.query(UserAccount).filter_by(username="expacc107").first()
check("check_expiry_job اکانت منقضی را روی سرور غیرفعال و وضعیتش را expired می‌کند",
      (server_id, "expacc107") in _dis107
      and _acc107 is not None and _acc107.status == "expired")


print("== فرمت یوزرنیم کانفیگ: آیدی تلگرام مسئول فروش پس از admin (نسخه 1.3.108) ==")
check("اکانت فروشنده‌فروخته‌شده آیدی تلگرام نماینده را در یوزرنیم کانفیگ دارد",
      _acc103 is not None and _acc103.username.startswith(f"id5101_admin{_seller103_id}_")
      and len(_acc103.username) <= 27
      and len(_acc103.username.rsplit("_", 1)[-1]) == 6)
with SessionLocal() as _db108:
    _u108 = User(telegram_id=888108, first_name="Mid108", support_admin_id=_akbar_id)
    _db108.add(_u108); _db108.commit(); _u108_id = _u108.id
_o108 = orders.create_order(_u108_id, product_id, "wallet", server_id=server_id,
                            idempotency_key="v1108-support-admin")
_r108 = provisioning.provision_order(_o108.id)
check("یوزرنیم کانفیگ مشتری مدیر میانی آیدی تلگرام مدیر میانی را پس از admin دارد",
      _r108["username"].startswith(f"id888108_admin{_akbar_id}_")
      and len(_r108["username"]) <= 27
      and len(_r108["username"].rsplit("_", 1)[-1]) == 6
      and _r108["username"].rsplit("_", 1)[-1].isalnum()
      and any(c.isalpha() for c in _r108["username"].rsplit("_", 1)[-1])
      and any(c.isdigit() for c in _r108["username"].rsplit("_", 1)[-1]))


print("== شماره مسئول فروش در ربات به‌جای آیدی تلگرام در یوزرنیم (نسخه 1.3.109) ==")
with SessionLocal() as _db109:
    _main109_id = _db109.query(Admin).filter_by(telegram_id=111).first().id
    _plain109 = User(telegram_id=888109, first_name="Plain109")
    _db109.add(_plain109); _db109.commit(); _plain109_id = _plain109.id
    _g109a = provisioning.gen_account_username(
        _db109, _db109.get(User, _plain109_id), server_id)
    _g109b = provisioning.gen_account_username(
        _db109, _db109.get(User, _plain109_id), server_id)
check("بدون نماینده/مدیر میانی، شماره مدیر اصلی در ربات پس از admin می‌آید و پسوند تصادفی هر بار فرق دارد",
      _g109a.startswith(f"id888109_admin{_main109_id}_")
      and _g109b.startswith(f"id888109_admin{_main109_id}_")
      and _g109a != _g109b
      and len(_g109a) <= 27)


print("== حذف نماینده/کوپن/هزینه از پنل مدیریت (نسخه 1.3.110) ==")
_s110 = admin_service.create_seller({"telegram_id": 6101, "full_name": "حذف شونده",
                                     "commission_rate": 5})
_ok110, _msg110 = admin_service.delete_seller(_s110.id)
check("نماینده بدون سابقه فروش کاملاً حذف می‌شود",
      _ok110 and admin_service.get_seller(_s110.id) is None)
_ok110b, _msg110b = admin_service.delete_seller(_seller103_id)
_s110b = admin_service.get_seller(_seller103_id)
check("نماینده دارای سابقه فروش به‌جای حذف کامل مسدود می‌شود تا گزارش‌ها بماند",
      _ok110b and "مسدود" in _msg110b and _s110b is not None
      and _s110b.status != "active")
_s110c = admin_service.create_seller({"telegram_id": 1001, "full_name": "فروشنده تست",
                                      "commission_rate": 10})
check("ثبت دوباره نماینده مسدودشده، او را فعال می‌کند",
      _s110c.status == "active" and _s110c.id == _seller103_id)
_upd110, _q110 = _fake_cb(f"adm:seller:{_seller103_id}", tg=111)
_ctx110 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h._show_seller_detail(_upd110, 111, _seller103_id))
_cbs110 = [b.callback_data for _row in
           _q110.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
           for b in _row if b.callback_data]
_s110d = admin_service.create_seller({"telegram_id": 6104, "full_name": "حذف با دکمه",
                                      "commission_rate": 5})
_upd110b, _q110b = _fake_cb(f"adm:sellerdelok:{_s110d.id}", tg=111)
_ctx110b = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd110b, _ctx110b, f"adm:sellerdelok:{_s110d.id}", 111))
check("صفحه نماینده دکمه حذف دارد و تأیید حذف (sellerdelok) نماینده را حذف می‌کند",
      f"adm:sellerdel:{_seller103_id}" in _cbs110
      and admin_service.get_seller(_s110d.id) is None
      and "حذف شد" in str(_q110b.edit_message_text.call_args.args[0]))
_c110 = admin_service.create_coupon("DEL110", 10)
_ok110c, _msg110c = admin_service.delete_coupon(_c110.id)
_c110b = admin_service.create_coupon("USED110", 10)
with SessionLocal() as _db110:
    _crow110 = _db110.query(Coupon).filter_by(code="USED110").first()
    _crow110.used = 1; _db110.commit()
_ok110d, _msg110d = admin_service.delete_coupon(_c110b.id)
_upd110c, _q110c = _fake_cb("adm:coupons", tg=111)
_ctx110c = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd110c, _ctx110c, "adm:coupons", 111))
_cbs110c = [b.callback_data for _row in
            _q110c.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
            for b in _row if b.callback_data]
check("کوپن مصرف‌نشده حذف و کوپن مصرف‌شده از حذف محافظت می‌شود و لیست کوپن دکمه حذف دارد",
      _ok110c and all(c.code != "DEL110" for c in admin_service.list_coupons())
      and not _ok110d and admin_service.get_coupon(_c110b.id) is not None
      and f"adm:coupondel:{_c110b.id}" in _cbs110c)
_e110 = admin_service.add_expense("حذف آزمایشی", 12345, "تست")
_upd110d, _q110d = _fake_cb("adm:expenses", tg=111)
_ctx110d = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd110d, _ctx110d, "adm:expenses", 111))
_cbs110d = [b.callback_data for _row in
            _q110d.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
            for b in _row if b.callback_data]
_ok110e, _msg110e = admin_service.delete_expense(_e110.id)
check("لیست هزینه‌ها دکمه حذف دارد و رکورد هزینه حذف می‌شود",
      f"adm:expdel:{_e110.id}" in _cbs110d
      and _ok110e and all(x["id"] != _e110.id for x in admin_service.list_expenses(100)))


print("== تخفیف خرید اول مشتری مدیر میانی به کیف پول می‌رود (نسخه 1.3.111) ==")
admin_service.set_setting("referral_discount_percent", "20")
with SessionLocal() as _db111:
    _b111 = User(telegram_id=888111, first_name="MidFirst111", support_admin_id=_akbar_id)
    _db111.add(_b111); _db111.commit(); _b111_id = _b111.id
_bal111_pre = wallet.get_balance(_b111_id)
_o111 = orders.create_order(_b111_id, product_id, "wallet", server_id=server_id,
                            idempotency_key="v1111-first-mid-discount")
orders.mark_paid(_o111.id)
with SessionLocal() as _db111:
    _snap111 = _db111.get(Order, _o111.id).commission_snapshot or {}
_disc111_amt = int(_o111.amount * 20 / 100)
_upd111, _q111 = _fake_cb("confirm", tg=888111)
_ctx111 = _NS(user_data={"buy_pid": product_id, "buy_sid": server_id, "mode": "buy"}, bot=_AMock())
_asyncio.run(_usr_h._show_confirm(_upd111, _ctx111))
_txt111 = str(_q111.edit_message_text.call_args.args[0])
check("تخفیف ۲۰٪ خرید اول مشتری مدیر میانی (بدون معرف) به کیف پول خریدار واریز و در صفحه تأیید اعلام می‌شود",
      _snap111.get("referral_discount_amount") == _disc111_amt
      and wallet.get_balance(_b111_id) == _bal111_pre + _disc111_amt
      and "بازگشت معرف شما (20٪)" in _txt111)


print("== بخش همه کاربران یکجا با وضعیت فعال/مسدود (نسخه 1.3.112) ==")
with SessionLocal() as _db112:
    _u112a = User(telegram_id=8881121, first_name="AllUsersActive112",
                  username="all112active", status="active")
    _db112.add(_u112a); _db112.flush()
    _db112.add(UserAccount(user_id=_u112a.id, username="all112activeacc",
                           password_encrypted="", server_id=server_id, status="active"))
    _u112b = User(telegram_id=8881122, first_name="AllUsersBlocked112",
                  username="all112blocked", status="blocked")
    _db112.add(_u112b); _db112.flush()
    _db112.add(UserAccount(user_id=_u112b.id, username="all112blockedacc",
                           password_encrypted="", server_id=server_id, status="expired"))
    _db112.commit(); _u112a_id, _u112b_id = _u112a.id, _u112b.id
_l112_all = admin_service.list_users(1, 50, None, "all")
_by112 = {u["id"]: u for u in _l112_all["items"]}
_sm112 = _l112_all.get("summary") or {}
check("سرویس لیست کاربران: وضعیت و شمار اکانت هر کاربر + خلاصه وضعیت‌ها برمی‌گردد",
      _by112.get(_u112a_id, {}).get("accounts_active") == 1
      and _by112.get(_u112a_id, {}).get("status") == "active"
      and _by112.get(_u112b_id, {}).get("status") == "blocked"
      and _by112.get(_u112b_id, {}).get("accounts_expired") == 1
      and _sm112.get("bot_active", 0) >= 1 and _sm112.get("bot_blocked", 0) >= 1
      and _sm112.get("with_active_account", 0) >= 1)
_l112_blk = admin_service.list_users(1, 50, None, "blocked")
_l112_hacc = admin_service.list_users(1, 50, None, "has_active")
check("فیلترهای وضعیت: مسدود فقط مسدودها و اکانت‌فعال فقط دارای اکانت فعال را می‌آورد",
      any(u["id"] == _u112b_id for u in _l112_blk["items"])
      and all(u["status"] == "blocked" for u in _l112_blk["items"])
      and any(u["id"] == _u112a_id for u in _l112_hacc["items"])
      and all(u.get("accounts_active") for u in _l112_hacc["items"]))
_upd112, _q112 = _fake_cb("adm:allusers", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd112, _NS(user_data={}, bot=_AMock()), "adm:allusers", 111))
_txt112 = str(_q112.edit_message_text.call_args.args[0])
_kb112 = _q112.edit_message_text.call_args.kwargs.get("reply_markup")
_labels112 = [b.text for row in _kb112.inline_keyboard for b in row]
_cbs112 = _markup_cbs(_kb112)
check("بخش همه کاربران یکجا: کاربران با وضعیت فعال/مسدود و وضعیت اکانت نمایش داده می‌شوند",
      "همه کاربران یکجا" in _txt112 and "فعال در ربات:" in _txt112
      and "اکانت فعال" in _txt112
      and "AllUsersActive112" in _txt112 and "فعال در ربات |" in _txt112
      and "1 اکانت فعال" in _txt112
      and "AllUsersBlocked112" in _txt112 and "مسدود در ربات" in _txt112
      and any("AllUsersActive112" in _l and "فعال" in _l for _l in _labels112)
      and f"adm:user:{_u112a_id}" in _cbs112
      and "adm:allusersflt:exp_valid" in _cbs112
      and "adm:allusersflt:exp_expired" in _cbs112
      and "adm:allusersflt:exp_noaccount" in _cbs112)
_upd112b, _q112b = _fake_cb("adm:allusersflt:blocked", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd112b, _NS(user_data={}, bot=_AMock()), "adm:allusersflt:blocked", 111))
_txt112b = str(_q112b.edit_message_text.call_args.args[0])
check("فیلتر مسدود در بخش همه کاربران: کاربر مسدود دیده می‌شود و کاربر فعال نه",
      "AllUsersBlocked112" in _txt112b and "AllUsersActive112" not in _txt112b
      and "مسدود در ربات" in _txt112b)


print("== دسته‌بندی کاربران فعال/غیرفعال/مسدود (نسخه 1.3.113) ==")
with SessionLocal() as _db113:
    _u113 = User(telegram_id=8881131, first_name="CatInactive113",
                 username="cat113inactive", status="active")
    _db113.add(_u113); _db113.flush()
    _db113.add(UserAccount(user_id=_u113.id, username="cat113acc",
                           password_encrypted="", server_id=server_id, status="expired"))
    _db113.commit(); _u113_id = _u113.id
_l113_act = admin_service.list_users(1, 50, None, "cat_active")
_ids113_act = {u["id"] for u in _l113_act["items"]}
_l113_inact = admin_service.list_users(1, 50, None, "cat_inactive")
_ids113_inact = {u["id"] for u in _l113_inact["items"]}
_l113_blk2 = admin_service.list_users(1, 50, None, "cat_blocked")
_ids113_blk = {u["id"] for u in _l113_blk2["items"]}
_sm113 = (admin_service.list_users(1, 50, None, "all").get("summary") or {})
check("دسته فعال فقط فعالِ دارای اکانت فعال است و دسته‌ها هم‌پوشانی ندارند",
      _u112a_id in _ids113_act and _u113_id not in _ids113_act
      and _u112b_id not in _ids113_act
      and all(u["status"] == "active" and u.get("accounts_active")
              for u in _l113_act["items"])
      and not (_ids113_act & _ids113_inact) and not (_ids113_act & _ids113_blk)
      and not (_ids113_inact & _ids113_blk))
check("دسته غیرفعال فقط فعالِ بدون اکانت فعال است و مسدود جداست؛ شمار دسته‌ها در خلاصه هست",
      _u113_id in _ids113_inact and _u112a_id not in _ids113_inact
      and _u112b_id in _ids113_blk and _u112b_id not in _ids113_inact
      and all(u["status"] == "active" and not u.get("accounts_active")
              for u in _l113_inact["items"])
      and _sm113.get("cat_active", 0) >= 1 and _sm113.get("cat_inactive", 0) >= 1
      and _sm113.get("cat_blocked", 0) >= 1)
_upd113, _q113 = _fake_cb("adm:allusersflt:cat_inactive", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd113, _NS(user_data={}, bot=_AMock()), "adm:allusersflt:cat_inactive", 111))
_txt113 = str(_q113.edit_message_text.call_args.args[0])
_kb113 = _q113.edit_message_text.call_args.kwargs.get("reply_markup")
_labels113 = [b.text for row in _kb113.inline_keyboard for b in row]
_cbs113 = _markup_cbs(_kb113)
check("نمای دسته غیرفعال: کاربر غیرفعال دیده می‌شود، فعال و مسدود نه؛ دکمه‌های دسته‌بندی با شمار هست",
      "CatInactive113" in _txt113 and "AllUsersActive112" not in _txt113
      and "AllUsersBlocked112" not in _txt113
      and "کاربران غیرفعال" in _txt113 and "دسته‌بندی:" in _txt113
      and "غیرمنقضی:" in _txt113
      and any("غیرمنقضی (" in _l for _l in _labels113)
      and "adm:allusersflt:exp_valid" in _cbs113
      and "adm:allusersflt:exp_expired" in _cbs113)


print("== دسته‌بندی انقضای کاربران: غیرمنقضی/منقضی/بدون اکانت (نسخه 1.3.114) ==")
import datetime as _dt114
_future114 = _dt114.datetime.now(_dt114.timezone.utc) + _dt114.timedelta(days=30)
_past114 = _dt114.datetime.now(_dt114.timezone.utc) - _dt114.timedelta(days=1)
with SessionLocal() as _db114:
    _u114v = User(telegram_id=8881141, first_name="ExpValid114",
                  username="exp114valid", status="active")
    _db114.add(_u114v); _db114.flush()
    _db114.add(UserAccount(user_id=_u114v.id, username="exp114vacc",
                           password_encrypted="", server_id=server_id,
                           status="active", expires_at=_future114))
    _u114s = User(telegram_id=8881142, first_name="ExpStale114",
                  username="exp114stale", status="active")
    _db114.add(_u114s); _db114.flush()
    _db114.add(UserAccount(user_id=_u114s.id, username="exp114sacc",
                           password_encrypted="", server_id=server_id,
                           status="active", expires_at=_past114))
    _u114n = User(telegram_id=8881143, first_name="ExpNoAcc114",
                  username="exp114noacc", status="active")
    _db114.add(_u114n); _db114.flush()
    _db114.commit()
    _u114v_id, _u114s_id, _u114n_id = _u114v.id, _u114s.id, _u114n.id
_l114_valid = admin_service.list_users(1, 50, None, "exp_valid")
_ids114_valid = {u["id"] for u in _l114_valid["items"]}
_l114_exp = admin_service.list_users(1, 50, None, "exp_expired")
_ids114_exp = {u["id"] for u in _l114_exp["items"]}
_l114_noacc = admin_service.list_users(1, 50, None, "exp_noaccount")
_ids114_noacc = {u["id"] for u in _l114_noacc["items"]}
_sm114 = (admin_service.list_users(1, 50, None, "all").get("summary") or {})
check("دسته غیرمنقضی: اکانت فعالِ آینده‌دار و اکانت فعال بدون تاریخ، غیرمنقضی‌اند (منقضی‌شده و تاریخ‌گذشته نیستند)",
      _u114v_id in _ids114_valid and _u112a_id in _ids114_valid
      and _u114s_id not in _ids114_valid and _u112b_id not in _ids114_valid
      and _u114n_id not in _ids114_valid
      and all(u.get("has_valid_account") for u in _l114_valid["items"]))
check("دسته منقضی و بدون اکانت جدا هستند و هر سه دسته کل کاربران را پوشش می‌دهند",
      _u114s_id in _ids114_exp and _u112b_id in _ids114_exp
      and _u114n_id not in _ids114_exp and _u114v_id not in _ids114_exp
      and _u114n_id in _ids114_noacc and _u114v_id not in _ids114_noacc
      and not (_ids114_valid & _ids114_exp) and not (_ids114_valid & _ids114_noacc)
      and _sm114.get("exp_valid", 0) >= 1 and _sm114.get("exp_expired", 0) >= 1
      and _sm114.get("exp_noaccount", 0) >= 1
      and _sm114.get("exp_valid", 0) + _sm114.get("exp_expired", 0)
      + _sm114.get("exp_noaccount", 0) == _sm114.get("total", -1))
_upd114, _q114 = _fake_cb("adm:allusersflt:exp_expired", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd114, _NS(user_data={}, bot=_AMock()), "adm:allusersflt:exp_expired", 111))
_txt114 = str(_q114.edit_message_text.call_args.args[0])
check("نمای دسته منقضی: کاربر منقضی با برچسب منقضی دیده می‌شود و کاربر غیرمنقضی نه",
      "ExpStale114" in _txt114 and "ExpValid114" not in _txt114
      and "⏰ منقضی" in _txt114 and "غیرمنقضی:" in _txt114
      and "دسته‌بندی:" in _txt114)


print("== کاربران میکروتیک در بخش همه کاربران یکجا (نسخه 1.3.115) ==")
import datetime as _dt115
_future115 = _dt115.datetime.now(_dt115.timezone.utc) + _dt115.timedelta(days=30)
with SessionLocal() as _db115:
    _u115 = User(telegram_id=8881151, first_name="MktView115", status="active")
    _db115.add(_u115); _db115.flush()
    _db115.add(UserAccount(user_id=_u115.id, username="exp115botacc",
                           password_encrypted="", server_id=server_id,
                           status="active", expires_at=_future115))
    _u115e = User(telegram_id=8881152, first_name="MktExp115", status="active")
    _db115.add(_u115e); _db115.flush()
    _db115.add(UserAccount(user_id=_u115e.id, username="exp115expacc",
                           password_encrypted="", server_id=server_id,
                           status="expired", expires_at=_future115))
    _db115.commit()
_mkt115_users = [
    {"source": "user-manager", "username": "exp115botacc", "disabled": False, "shared_users": 1},
    {"source": "user-manager", "username": "exp115expacc", "disabled": True, "shared_users": 1},
    {"source": "user-manager", "username": "mktonly115valid", "disabled": False, "shared_users": 1},
    {"source": "user-manager", "username": "mktonly115expired", "disabled": True, "shared_users": 1},
]
_orig_fetch115 = _prov_exp.um.fetch_existing_users
_prov_exp.um.fetch_existing_users = lambda _sid: (list(_mkt115_users), [])
try:
    _data115 = _prov_exp.list_mikrotik_users_for_admin(server_id, live=True)
    _by115 = {i["username"]: i for i in _data115["items"]}
    check("سرویس میکروتیک: دسته انقضا برای کاربر ربات از روی اکانت و برای فقط-میکروتیک از روی سرور",
          _by115.get("exp115botacc", {}).get("expiry_category") == "valid"
          and _by115.get("exp115botacc", {}).get("in_bot") is True
          and _by115.get("exp115expacc", {}).get("expiry_category") == "expired"
          and _by115.get("mktonly115valid", {}).get("expiry_category") == "valid"
          and _by115.get("mktonly115valid", {}).get("in_bot") is True
          and _by115.get("mktonly115expired", {}).get("expiry_category") == "expired")
    _upd115, _q115 = _fake_cb("adm:allusers", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd115, _NS(user_data={}, bot=_AMock()), "adm:allusers", 111))
    _cbs115_main = _markup_cbs(_q115.edit_message_text.call_args.kwargs["reply_markup"])
    _upd115m, _q115m = _fake_cb("adm:allmktflt:q_115", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd115m, _NS(user_data={}, bot=_AMock()), "adm:allmktflt:q_115", 111))
    _txt115 = str(_q115m.edit_message_text.call_args.args[0])
    _cbs115 = _markup_cbs(_q115m.edit_message_text.call_args.kwargs["reply_markup"])
    check("بخش یکجا: دکمه میکروتیک در فهرست ربات هست و نمای زنده همه سرورها هر دو گروه را نشان می‌دهد",
          "adm:allusersmkt" in _cbs115_main
          and "همه سرورها" in _txt115 and "غیرمنقضی:" in _txt115
          and "exp115botacc" in _txt115 and "مالک تلگرام: 8881151" in _txt115
          and "mktonly115valid" in _txt115 and "فقط میکروتیک" not in _txt115
          and "adm:allmktflt:exp_valid" in _cbs115
          and "adm:allmktflt:exp_expired" in _cbs115
          and "adm:allmktflt:onlymk" not in _cbs115)
    _txt115e_parts = []
    _seen115e = set()
    for _pg115e in range(1, 31):
        _cb115e = f"adm:allmktpage:{_pg115e}:exp_expired"
        _upd115e, _q115e = _fake_cb(_cb115e, tg=111)
        _asyncio.run(_adm_h.handle_callback(
            _upd115e, _NS(user_data={}, bot=_AMock()), _cb115e, 111))
        _t115e = str(_q115e.edit_message_text.call_args.args[0])
        if _t115e in _seen115e:
            break
        _seen115e.add(_t115e)
        _txt115e_parts.append(_t115e)
    _txt115e = "\n".join(_txt115e_parts)  # همه صفحه‌های فیلتر منقضیِ دیتابیس (نسخه 1.3.179)
    _upd115s, _q115s = _fake_cb("adm:allusersmkt", tg=2001)
    _asyncio.run(_adm_h.handle_callback(
        _upd115s, _NS(user_data={}, bot=_AMock()), "adm:allusersmkt", 2001))
    _txt115s = str(_q115s.edit_message_text.call_args.args[0])
    check("فیلتر منقضیِ میکروتیک فقط منقضی‌ها را می‌آورد و نمای میکروتیک فقط برای مدیر اصلی است",
          "exp115expacc" in _txt115e and "mktonly115expired" in _txt115e
          and "exp115botacc" not in _txt115e and "mktonly115valid" not in _txt115e
          and "فقط برای مدیر اصلی" in _txt115s and "exp115botacc" not in _txt115s)
finally:
    _prov_exp.um.fetch_existing_users = _orig_fetch115


print("== فعال/غیرفعال‌کردن کاربر میکروتیک از ربات (نسخه 1.3.116) ==")
import datetime as _dt116
_future116 = _dt116.datetime.now(_dt116.timezone.utc) + _dt116.timedelta(days=30)
_past116 = _dt116.datetime.now(_dt116.timezone.utc) - _dt116.timedelta(days=1)
with SessionLocal() as _db116:
    _u116a = User(telegram_id=8881161, first_name="TogBot116", status="active")
    _db116.add(_u116a); _db116.flush()
    _db116.add(UserAccount(user_id=_u116a.id, username="tog116botacc",
                           password_encrypted="", server_id=server_id,
                           status="active", expires_at=_future116))
    _u116b = User(telegram_id=8881162, first_name="TogExp116", status="active")
    _db116.add(_u116b); _db116.flush()
    _db116.add(UserAccount(user_id=_u116b.id, username="tog116botexp",
                           password_encrypted="", server_id=server_id,
                           status="expired", expires_at=_past116))
    _db116.commit()
_mkt116_users = [
    {"source": "user-manager", "username": "tog116botacc", "disabled": False, "shared_users": 1},
    {"source": "user-manager", "username": "tog116botexp", "disabled": True, "shared_users": 1,
     "um_states": ["used"], "um_profiles": ["oldprof116"]},
    {"source": "user-manager", "username": "tog116onlyoff", "disabled": True, "shared_users": 1},
    {"source": "user-manager", "username": "tog116onlyon", "disabled": False, "shared_users": 1},
]
_tog_calls116 = []
def _setdis116(_sid, _uname, _dis):
    _tog_calls116.append((_sid, _uname, bool(_dis)))
    for _it in _mkt116_users:
        if _it["username"] == _uname:
            _it["disabled"] = bool(_dis)
            break
    return True
_orig_fetch116 = _prov_exp.um.fetch_existing_users
_orig_set116 = _prov_exp.um.set_user_disabled
_renew_calls116 = []
def _renew116(_sid, _uname, _prof, concurrent_connections=None, password=None):
    _renew_calls116.append((_sid, _uname, _prof, concurrent_connections))
    for _it in _mkt116_users:
        if _it["username"] == _uname:
            _it["disabled"] = False
            break
_orig_profiles116 = _prov_exp.um.list_um_profiles
_orig_renew116 = _prov_exp.um.renew_user
_orig_getexp116 = _prov_exp.um.get_user_expiry
_prov_exp.um.fetch_existing_users = lambda _sid: (list(_mkt116_users), [])
_prov_exp.um.set_user_disabled = _setdis116
_prov_exp.um.list_um_profiles = lambda _sid: ["prof116-a", "prof116-b"]
_prov_exp.um.renew_user = _renew116
_prov_exp.um.get_user_expiry = lambda _sid, _u: _future116
try:
    _prov_exp.list_mikrotik_users_for_admin(server_id, live=True)  # ایمپورت سینک روزانه شبیه‌سازی شود تا فهرست از دیتابیس بیاید
    _txt116_parts = []
    _cbs116 = []
    _seen116 = set()
    for _pg116 in range(1, 21):
        _cb116 = f"adm:mktlist:{server_id}:{_pg116}:disabled"
        _upd116, _q116 = _fake_cb(_cb116, tg=111)
        _asyncio.run(_adm_h.handle_callback(
            _upd116, _NS(user_data={}, bot=_AMock()), _cb116, 111))
        _t116 = str(_q116.edit_message_text.call_args.args[0])
        if _t116 in _seen116:
            break
        _seen116.add(_t116)
        _txt116_parts.append(_t116)
        _cbs116 += _markup_cbs(_q116.edit_message_text.call_args.kwargs["reply_markup"])
    _txt116 = "\n".join(_txt116_parts)  # همه صفحه‌های غیرفعال‌های دیتابیس (نسخه 1.3.179)
    check("فیلتر غیرفعال‌های سرور: فقط disableهای روی میکروتیک دیده می‌شوند و دکمه فعال‌سازی دارند",
          "غیرفعال‌های روی سرور" in _txt116 and "tog116botexp" in _txt116
          and "tog116onlyoff" in _txt116 and "tog116onlyon" not in _txt116
          and "tog116botacc" not in _txt116
          and any(c.startswith("adm:mktact:") for c in _cbs116))
    _dis116_names = [i["username"] for i in
                     _prov_exp.list_mikrotik_users_for_admin(server_id)["items"]
                     if i.get("disabled")]
    _fidx116_off = _dis116_names.index("tog116onlyoff")
    _page116_off = _fidx116_off // 10 + 1
    _upd116a, _q116a = _fake_cb(f"adm:mktset:{server_id}:{_page116_off}:disabled:{_fidx116_off}:0", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd116a, _NS(user_data={}, bot=_AMock()), f"adm:mktset:{server_id}:{_page116_off}:disabled:{_fidx116_off}:0", 111))
    _txt116a = str(_q116a.edit_message_text.call_args.args[0])
    check("فعال‌کردن کاربر فقط-میکروتیکِ غیرفعال از ربات: روی سرور فعال و از لیست غیرفعال‌ها حذف می‌شود",
          _tog_calls116 == [(server_id, "tog116onlyoff", False)]
          and "tog116onlyoff" not in _txt116a)
    _upd116b, _q116b = _fake_cb(f"adm:mktset:{server_id}:1:q_tog116:0:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd116b, _NS(user_data={}, bot=_AMock()), f"adm:mktset:{server_id}:1:q_tog116:0:1", 111))
    with SessionLocal() as _db116b:
        _st116 = _db116b.query(UserAccount.status).filter_by(
            username="tog116botacc").scalar()
        _st116e = _db116b.query(UserAccount.status).filter_by(
            username="tog116botexp").scalar()
    check("غیرفعال‌کردن کاربر ربات از لیست میکروتیک: روی سرور disable و اکانت ربات معلق (suspended) می‌شود",
          _tog_calls116[-1] == (server_id, "tog116botacc", True) and _st116 == "suspended")
    _upd116c, _q116c = _fake_cb(f"adm:mktset:{server_id}:1:q_tog116:1:0", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd116c, _NS(user_data={}, bot=_AMock()), f"adm:mktset:{server_id}:1:q_tog116:1:0", 111))
    _txt116c = str(_q116c.edit_message_text.call_args.args[0])
    _upd116d, _q116d = _fake_cb(f"adm:mktset:{server_id}:1:all:0:0", tg=2001)
    _asyncio.run(_adm_h.handle_callback(
        _upd116d, _NS(user_data={}, bot=_AMock()), f"adm:mktset:{server_id}:1:all:0:0", 2001))
    _txt116d = str(_q116d.edit_message_text.call_args.args[0])
    check("فعال‌کردن اکانت رباتِ منقضی از لیست میکروتیک رد می‌شود (اول تمدید) و تاگل فقط برای مدیر اصلی است",
          "منقضی شده است" in _txt116c and len(_tog_calls116) == 2 and _st116e == "expired"
          and "فقط برای مدیر اصلی" in _txt116d and len(_tog_calls116) == 2)
    _txt116u_parts = []
    _cbs116u = []
    _seen116u = set()
    for _pg116u in range(1, 31):
        _cb116u = f"adm:allmktpage:{_pg116u}:disabled"
        _upd116u, _q116u = _fake_cb(_cb116u, tg=111)
        _asyncio.run(_adm_h.handle_callback(
            _upd116u, _NS(user_data={}, bot=_AMock()), _cb116u, 111))
        _t116u = str(_q116u.edit_message_text.call_args.args[0])
        if _t116u in _seen116u:
            break
        _seen116u.add(_t116u)
        _txt116u_parts.append(_t116u)
        _cbs116u += _markup_cbs(_q116u.edit_message_text.call_args.kwargs["reply_markup"])
    _txt116u = "\n".join(_txt116u_parts)  # همه صفحه‌های غیرفعالِ همه سرورها از دیتابیس (نسخه 1.3.179)
    check("نمای همه سرورها: فیلتر غیرفعال‌های سرور و دکمه‌های فعال/غیرفعال‌کردن هست",
          "tog116botacc" in _txt116u and "tog116botexp" in _txt116u
          and "tog116onlyon" not in _txt116u
          and any(c.startswith("adm:allmktact:") for c in _cbs116u))
    _upd116p, _q116p = _fake_cb(f"adm:mktact:{server_id}:1:q_tog116:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd116p, _NS(user_data={}, bot=_AMock()), f"adm:mktact:{server_id}:1:q_tog116:1", 111))
    _txt116p = str(_q116p.edit_message_text.call_args.args[0])
    _cbs116p = _markup_cbs(_q116p.edit_message_text.call_args.kwargs["reply_markup"])
    _labels116p = [b.text for row in _q116p.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
    _upd116c2, _q116c2 = _fake_cb(f"adm:mktprof:{server_id}:1:q_tog116:1:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd116c2, _NS(user_data={}, bot=_AMock()), f"adm:mktprof:{server_id}:1:q_tog116:1:1", 111))
    _txt116c2 = str(_q116c2.edit_message_text.call_args.args[0])
    _upd116o, _q116o = _fake_cb(f"adm:mktprofok:{server_id}:1:q_tog116:1:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd116o, _NS(user_data={}, bot=_AMock()), f"adm:mktprofok:{server_id}:1:q_tog116:1:1", 111))
    _txt116o = str(_q116o.edit_message_text.call_args.args[0])
    with SessionLocal() as _db116o:
        _st116o = _db116o.query(UserAccount.status).filter_by(
            username="tog116botexp", server_id=server_id).scalar()
    check("انتخاب پروفایل: صفحه پروفایل‌ها و تأیید نشان داده می‌شود و تمدید با پروفایل انتخابی مصرف را صفر و اکانت را فعال می‌کند",
          "پروفایل را انتخاب کنید" in _txt116p
          and any("prof116-a" in _l for _l in _labels116p)
          and f"adm:mktprof:{server_id}:1:q_tog116:1:1" in _cbs116p
          and f"adm:mktset:{server_id}:1:q_tog116:1:0" in _cbs116p
          and "prof116-b" in _txt116c2 and "کاربر صفر" in _txt116c2
          and f"adm:mktprofok:{server_id}:1:q_tog116:1:1" in _markup_cbs(
              _q116c2.edit_message_text.call_args.kwargs["reply_markup"])
          and _renew_calls116 == [(server_id, "tog116botexp", "prof116-b", 3)]
          and _st116o == "active" and "tog116botexp" in _txt116o)
finally:
    _prov_exp.um.fetch_existing_users = _orig_fetch116
    _prov_exp.um.set_user_disabled = _orig_set116
    _prov_exp.um.list_um_profiles = _orig_profiles116
    _prov_exp.um.renew_user = _orig_renew116
    _prov_exp.um.get_user_expiry = _orig_getexp116


print("== تمدید کاربر با محصول دیگر و صفرشدن مصرف (نسخه 1.3.117) ==")
import datetime as _dt117
_exp117_old = _dt117.datetime.now(_dt117.timezone.utc) + _dt117.timedelta(days=10)
with SessionLocal() as _db117:
    _u117 = User(telegram_id=8881171, first_name="RenewSwitch117", status="active")
    _db117.add(_u117); _db117.flush()
    _acc117 = UserAccount(user_id=_u117.id, username="renew117acc",
                          password_encrypted="", server_id=server_id,
                          product_id=product_id, status="active",
                          expires_at=_exp117_old, volume_limit_bytes=1024 ** 3,
                          volume_used_bytes=123456, download_used_bytes=100000,
                          upload_used_bytes=23456)
    _db117.add(_acc117); _db117.commit()
    _u117_id, _acc117_id = _u117.id, _acc117.id
_p117 = admin_service.create_product({
    "name": "RenewSwitch117", "price": 777000, "duration_days": 60,
    "volume_bytes": 5 * 1024 ** 3})
_renew117_calls = []
_ensure117_calls = []
def _renew117(_sid, _uname, _prof, _conc=3, password=None):
    _renew117_calls.append((_sid, _uname, _prof, _conc))
def _ensure117(_sid, _pname, _vol, _val="30d"):
    _ensure117_calls.append((_sid, _pname, _vol, _val))
    return f"prof117-{_pname}"
_orig_renew117 = um.renew_user
_orig_ensure117 = um.ensure_profile_and_limitation
_orig_getpw117 = um.get_user_password
um.renew_user = _renew117  # type: ignore
um.ensure_profile_and_limitation = _ensure117  # type: ignore
um.get_user_password = lambda _sid, _u: "Pw117srv"  # type: ignore
try:
    _o117 = orders.create_order(_u117_id, _p117.id, "wallet", server_id=server_id,
                                account_id=_acc117_id, idempotency_key="v117-switch-renew")
    orders.mark_paid(_o117.id)
    _r117 = provisioning.provision_order(_o117.id)
finally:
    um.renew_user = _orig_renew117  # type: ignore
    um.ensure_profile_and_limitation = _orig_ensure117  # type: ignore
    um.get_user_password = _orig_getpw117  # type: ignore
with SessionLocal() as _db117b:
    _acc117_after = _db117b.get(UserAccount, _acc117_id)
check("تمدید با محصول دیگر: پروفایل محصول جدید روی سرور فعال و مصرف کامل صفر شد",
      _r117["username"] == "renew117acc"
      and _renew117_calls == [(server_id, "renew117acc", "prof117-RenewSwitch117", 3)]
      and _ensure117_calls == [(server_id, "RenewSwitch117", 5 * 1024 ** 3, "60d")]
      and _acc117_after.product_id == _p117.id
      and _acc117_after.volume_limit_bytes == 5 * 1024 ** 3
      and _acc117_after.volume_used_bytes == 0
      and _acc117_after.download_used_bytes == 0
      and _acc117_after.upload_used_bytes == 0
      and _acc117_after.status == "active"
      and ((_acc117_after.expires_at.replace(tzinfo=_dt117.timezone.utc)
          if _acc117_after.expires_at.tzinfo is None else _acc117_after.expires_at)
         > _exp117_old + _dt117.timedelta(days=40))
      and decrypt(_acc117_after.password_encrypted) == "Pw117srv")
_upd117, _q117 = _fake_cb("renewacc:117", tg=8881171)
_ctx117 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h._show_renew_products(_upd117, _ctx117, _acc117_id, 8881171))
_txt117 = str(_q117.edit_message_text.call_args.args[0])
check("صفحه انتخاب محصول تمدید به کاربر می‌گوید محصول دیگری هم می‌تواند بخرد و مصرفش صفر می‌شود",
      "محصول دیگری هم انتخاب کنید" in _txt117 and "مصرف اکانت شما صفر می‌شود" in _txt117)


print("== بازسازی کاربر UM برای صفرشدن واقعی مصرف (نسخه 1.3.118) ==")
from app.security.crypto import encrypt as _enc118
import datetime as _dt118
_future118 = _dt118.datetime.now(_dt118.timezone.utc) + _dt118.timedelta(days=20)
with SessionLocal() as _db118:
    _u118 = User(telegram_id=8881181, first_name="Recreate118", status="active")
    _db118.add(_u118); _db118.flush()
    _db118.add(UserAccount(user_id=_u118.id, username="recreate118acc",
                           password_encrypted=_enc118("Secret118pw"),
                           server_id=server_id, status="active",
                           expires_at=_future118))
    _db118.commit()
_renew118_calls = []
def _renew118(_sid, _uname, _prof, concurrent_connections=None, password=None):
    _renew118_calls.append((_sid, _uname, _prof, concurrent_connections, password))
_orig_renew118 = um.renew_user
_orig_getexp118 = um.get_user_expiry
_orig_getpw118 = um.get_user_password
um.renew_user = _renew118  # type: ignore
um.get_user_expiry = lambda _sid, _u: _future118  # type: ignore
um.get_user_password = lambda *a: None  # type: ignore
try:
    _res118_bot = provisioning.renew_mikrotik_user_for_admin(
        server_id, "recreate118acc", "prof118", actor_id=111)
    _res118_only = provisioning.renew_mikrotik_user_for_admin(
        server_id, "onlymk118user", "prof118", actor_id=111)
finally:
    um.renew_user = _orig_renew118  # type: ignore
    um.get_user_expiry = _orig_getexp118  # type: ignore
    um.get_user_password = _orig_getpw118  # type: ignore
check("تمدید مدیر: اکانت ربات با همان رمز بازسازی می‌شود؛ کاربر بدون رمز شناخته‌شده رمز تازه نمی‌گیرد (دست نمی‌خورد)",
      _renew118_calls[0] == (server_id, "recreate118acc", "prof118", 3, "Secret118pw")
      and _res118_bot.get("new_password") is None and _res118_bot.get("usage_zeroed")
      and _renew118_calls[1] == (server_id, "onlymk118user", "prof118", None, None)
      and _res118_only.get("new_password") is None
      and _res118_only.get("usage_zeroed") is False)


print("== بهینه‌سازی 1.3.119: تثبیت انتساب پشتیبان فروش در لیست کاربران ==")
with SessionLocal() as _db119:
    _u119 = User(telegram_id=8881191, first_name="Backfill119", status="active")
    _db119.add(_u119); _db119.flush()
    _db119.add(Order(user_id=_u119.id, product_id=product_id, amount=1000,
                     payment_method="wallet", status="completed",
                     support_admin_id=_akbar_id))
    _db119.commit(); _u119_id = _u119.id
_l119 = admin_service.list_users(1, 50, _akbar_id)
with SessionLocal() as _db119b:
    _sup119 = _db119b.query(User.support_admin_id).filter_by(id=_u119_id).scalar()
check("لیستِ محدوده مدیر میانی انتساب پشتیبان را commit می‌کند تا اسکن تکراری نشود",
      any(u["id"] == _u119_id for u in _l119["items"]) and _sup119 == _akbar_id)


print("== ناوبری زیر فهرست کاربران میکروتیک + سقف ۱۰۰ دکمه تلگرام (نسخه 1.3.120) ==")
_orig_lmfa120 = _adm_h.list_mikrotik_users_for_admin
_items120 = [{"username": f"mkt120bot{i}", "in_bot": True,
              "bot_account_id": 9000 + i, "disabled": False, "shared_users": 1,
              "sources": ["user-manager"], "expiry_category": "valid",
              "um_states": [], "um_profiles": [], "owner_telegram_id": 555}
             for i in range(60)]
_adm_h.list_mikrotik_users_for_admin = lambda _sid: {
    "items": [dict(x) for x in _items120], "errors": [], "server_name": "Srv120"}
try:
    _upd120, _q120 = _fake_cb("adm:allusersmkt", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd120, _NS(user_data={}, bot=_AMock()), "adm:allusersmkt", 111))
    _rows120 = _q120.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
    _total120 = sum(len(r) for r in _rows120)
    _last120 = [(b.text, b.callback_data) for b in _rows120[-1]]
    check("نمای همه سرورها با ۶۰ کاربر دکمه‌دار: مجموع زیر سقف ۱۰۰ تلگرام و ردیف آخر بازگشت+شروع مجدد+پنل مدیریت است",
          _total120 <= 100 and _last120 == [("🔙 بازگشت", "adm:userssplit"),
                                             ("🏠 شروع مجدد", "main"),
                                             ("🛠 پنل مدیریت", "admin")])
    _upd120b, _q120b = _fake_cb(f"adm:mktlist:{server_id}:1:all", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd120b, _NS(user_data={}, bot=_AMock()), f"adm:mktlist:{server_id}:1:all", 111))
    _rows120b = _q120b.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
    _last120b = [(b.text, b.callback_data) for b in _rows120b[-1]]
    check("فهرست تفصیلی یک سرور: ردیف آخر زیر دکمه‌های فعال/غیرفعال‌سازی، بازگشت+شروع مجدد+پنل مدیریت است",
          _last120b == [("🔙 بازگشت", "adm:mktusers"), ("🏠 شروع مجدد", "main"),
                        ("🛠 پنل مدیریت", "admin")])
finally:
    _adm_h.list_mikrotik_users_for_admin = _orig_lmfa120


print("== تغییر دسته‌جمعی قیمت همه محصولات (نسخه 1.3.121) ==")
check("پارس مبلغ تغییر قیمت: با علامت، بدون علامت و ارقام فارسی",
      admin_service.parse_price_delta("+100000") == 1000000
      and admin_service.parse_price_delta("100000") == 1000000
      and admin_service.parse_price_delta("-50000") == -500000
      and admin_service.parse_price_delta("۵۰٬۰۰۰") == 500000)
_bad_ok121 = True
for _bad121 in ("0", "abc", ""):
    try:
        admin_service.parse_price_delta(_bad121)
        _bad_ok121 = False
    except ValueError:
        pass
check("مبلغ صفر یا غیرعددی برای تغییر دسته‌جمعی رد می‌شود", _bad_ok121)
_pa121 = admin_service.create_product({"name": "Bulk121A", "price": 100000})
_pb121 = admin_service.create_product({"name": "Bulk121B", "price": 30000})
_res121 = admin_service.bulk_adjust_product_prices(50000)
check("افزایش دسته‌جمعی: قیمت هر محصول دقیقاً به اندازه مبلغ زیاد می‌شود",
      admin_service.get_product(_pa121.id).price == 150000
      and admin_service.get_product(_pb121.id).price == 80000
      and _res121["changed"] >= 2 and _res121["clamped"] == 0)
_res121b = admin_service.bulk_adjust_product_prices(-200000)
check("کاهش دسته‌جمعی: قیمت کمتر از صفر نمی‌شود و محصول‌های رسیده به کف صفر گزارش می‌شوند",
      admin_service.get_product(_pa121.id).price == 0
      and admin_service.get_product(_pb121.id).price == 0
      and _res121b["clamped"] >= 2)
_upd121, _q121 = _fake_cb("adm:products", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd121, _NS(user_data={}, bot=_AMock()), "adm:products", 111))
check("صفحه محصولات دکمه تغییر دسته‌جمعی قیمت دارد",
      "adm:prodpricebulk" in _markup_cbs(
          _q121.edit_message_text.call_args.kwargs["reply_markup"]))
_pc121 = admin_service.create_product({"name": "Bulk121C", "price": 70000})
_ctx121 = _NS(user_data={}, bot=_AMock())
_upd121b, _q121b = _fake_cb("adm:prodpricebulk", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd121b, _ctx121, "adm:prodpricebulk", 111))
check("دکمه تغییر دسته‌جمعی حالت دریافت مبلغ را فعال می‌کند",
      (_ctx121.user_data.get("state") or {}).get("kind") == "adm_prod_bulk_price")
_txt121bad = _NS(effective_user=_NS(id=111),
                 message=_NS(text="abc", reply_text=_AMock()))
_asyncio.run(_adm_h.handle_text(_txt121bad, _ctx121, _ctx121.user_data["state"], "abc"))
check("مبلغ نامعتبر رد می‌شود و حالت دریافت مبلغ باقی می‌ماند",
      "⚠️" in str(_txt121bad.message.reply_text.call_args.args[0])
      and (_ctx121.user_data.get("state") or {}).get("kind") == "adm_prod_bulk_price")
_txt121 = _NS(effective_user=_NS(id=111),
              message=_NS(text="-2000", reply_text=_AMock()))
_asyncio.run(_adm_h.handle_text(_txt121, _ctx121, _ctx121.user_data["state"], "-2000"))
_conf121_cbs = _markup_cbs(_txt121.message.reply_text.call_args.kwargs["reply_markup"])
check("پس از ارسال مبلغ، صفحه تأیید با دکمه اعمال همان مبلغ نشان داده می‌شود",
      "adm:prodpricebulkdo:-20000" in _conf121_cbs
      and "مطمئن" in str(_txt121.message.reply_text.call_args.args[0]))
_upd121c, _q121c = _fake_cb("adm:prodpricebulkdo:-20000", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd121c, _ctx121, "adm:prodpricebulkdo:-20000", 111))
check("تأیید: مبلغ از قیمت محصولات کم می‌شود و نتیجه گزارش می‌شود",
      admin_service.get_product(_pc121.id).price == 50000
      and "به‌روز شدند" in str(_q121c.edit_message_text.call_args.args[0]))


print("== یکی‌شدن کاربران میکروتیک و ربات + دکمه فعال/غیرفعال/تمدید همه‌جا (نسخه 1.3.122) ==")
_orig_fetch122 = _prov_exp.um.fetch_existing_users
_orig_vol122 = _prov_exp.um.get_all_volume_limits
_orig_exp122 = _prov_exp.um.get_all_expiries
_orig_starts122 = _prov_exp.um.get_all_starts
_mkt122_users = [
    {"source": "user-manager", "username": "auto122on", "disabled": False, "shared_users": 2},
    {"source": "user-manager", "username": "auto122off", "disabled": True, "shared_users": 1},
]
_prov_exp.um.fetch_existing_users = lambda _sid: (list(_mkt122_users), [])
_prov_exp.um.get_all_volume_limits = lambda _sid: {}
_prov_exp.um.get_all_expiries = lambda _sid: {}
_prov_exp.um.get_all_starts = lambda _sid: {}
try:
    _d122a = _prov_exp.list_mikrotik_users_for_admin(server_id, live=True)
    _d122b = _prov_exp.list_mikrotik_users_for_admin(server_id, live=True)
    with SessionLocal() as _db122:
        _q122 = _db122.query(UserAccount).filter(
            UserAccount.username.in_(["auto122on", "auto122off"])).all()
        _info122 = {r.username: (r.user_id, r.status, bool(r.is_imported)) for r in _q122}
        _n122 = len(_q122)
    _items122 = {i["username"]: i for i in _d122b["items"]}
    check("کاربران زنده میکروتیک خودکار اکانت ربات می‌شوند و در بازدید دوم تکراری ساخته نمی‌شوند",
          _n122 == 2 and _info122.get("auto122on") == (None, "active", True)
          and _info122.get("auto122off") == (None, "disabled", True)
          and _items122["auto122on"]["in_bot"] is True
          and _items122["auto122on"]["expiry_category"] == "valid"
          and _items122["auto122off"]["expiry_category"] == "expired")
finally:
    _prov_exp.um.fetch_existing_users = _orig_fetch122
    _prov_exp.um.get_all_volume_limits = _orig_vol122
    _prov_exp.um.get_all_expiries = _orig_exp122
    _prov_exp.um.get_all_starts = _orig_starts122

import datetime as _dt122
_future122 = _dt122.datetime.now(_dt122.timezone.utc) + _dt122.timedelta(days=15)
with SessionLocal() as _db122b:
    _u122 = User(telegram_id=8881221, first_name="Toggle122", status="active")
    _db122b.add(_u122); _db122b.flush()
    _a122 = UserAccount(user_id=_u122.id, username="tog122acc", password_encrypted="",
                        server_id=server_id, product_id=None, status="active",
                        expires_at=_future122)
    _a122off = UserAccount(user_id=_u122.id, username="tog122off", password_encrypted="",
                           server_id=server_id, product_id=None, status="suspended",
                           expires_at=_future122)
    _db122b.add_all([_a122, _a122off]); _db122b.commit()
    _u122_id, _a122_id, _a122off_id = _u122.id, _a122.id, _a122off.id
_upd122, _q122 = _fake_cb(f"adm:user:{_u122_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd122, _NS(user_data={}, bot=_AMock()), f"adm:user:{_u122_id}", 111))
_cbs122 = _markup_cbs(_q122.edit_message_text.call_args.kwargs["reply_markup"])
check("کارت کاربر: کنار هر اکانت دکمه غیرفعال‌سازی یا فعال‌سازی/تمدید هست",
      f"adm:accdis:{_a122_id}:u{_u122_id}" in _cbs122
      and f"adm:accen:{_a122off_id}:u{_u122_id}" in _cbs122)
_upd122a, _q122a = _fake_cb(f"adm:acc:{_a122off_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd122a, _NS(user_data={}, bot=_AMock()), f"adm:acc:{_a122off_id}", 111))
check("جزئیات اکانت غیرفعال دکمه فعال‌سازی/تمدید با انتخاب پروفایل دارد",
      f"adm:accen:{_a122off_id}:d" in _markup_cbs(
          _q122a.edit_message_text.call_args.kwargs["reply_markup"]))
_set122_calls = []
_orig_set122 = _prov_exp.um.set_user_disabled
def _set122(_sid, _uname, _dis):
    _set122_calls.append((_sid, _uname, bool(_dis)))
    return True
_prov_exp.um.set_user_disabled = _set122
try:
    _upd122d, _q122d = _fake_cb(f"adm:accdis:{_a122_id}:u{_u122_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd122d, _NS(user_data={}, bot=_AMock()),
        f"adm:accdis:{_a122_id}:u{_u122_id}", 111))
finally:
    _prov_exp.um.set_user_disabled = _orig_set122
with SessionLocal() as _db122c:
    _st122 = _db122c.query(UserAccount.status).filter_by(id=_a122_id).scalar()
check("دکمه غیرفعال‌سازی کارت کاربر: روی سرور disable، در ربات suspended و بازگشت به کارت کاربر",
      _set122_calls == [(server_id, "tog122acc", True)] and _st122 == "suspended"
      and f"adm:accen:{_a122_id}:u{_u122_id}" in _markup_cbs(
          _q122d.edit_message_text.call_args.kwargs["reply_markup"]))
_renew122_calls = []
_orig_fetch122b = _prov_exp.um.fetch_existing_users
_orig_prof122 = _prov_exp.um.list_um_profiles
_orig_renew122 = _prov_exp.um.renew_user
_orig_getexp122 = _prov_exp.um.get_user_expiry
_orig_getpw122 = _prov_exp.um.get_user_password
_prov_exp.um.fetch_existing_users = lambda _sid: (
    [{"source": "user-manager", "username": "tog122off", "disabled": True,
      "shared_users": 1}], [])
_prov_exp.um.list_um_profiles = lambda _sid: ["Prof122A", "Prof122B"]
def _renew122(_sid, _uname, _prof, concurrent_connections=None, password=None):
    _renew122_calls.append((_sid, _uname, _prof, password))
_prov_exp.um.renew_user = _renew122
_prov_exp.um.get_user_expiry = lambda _sid, _u: _future122
_prov_exp.um.get_user_password = lambda _sid, _u: "Srv122Pw"  # رمز فعلی از سرور (عوض نمی‌شود)
try:
    _upd122p, _q122p = _fake_cb(f"adm:accen:{_a122off_id}:d", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd122p, _NS(user_data={}, bot=_AMock()), f"adm:accen:{_a122off_id}:d", 111))
    _cbp122 = _markup_cbs(_q122p.edit_message_text.call_args.kwargs["reply_markup"])
    _upd122c, _q122c = _fake_cb(f"adm:accprof:{_a122off_id}:d:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd122c, _NS(user_data={}, bot=_AMock()), f"adm:accprof:{_a122off_id}:d:1", 111))
    _txt122c = str(_q122c.edit_message_text.call_args.args[0])
    _upd122o, _q122o = _fake_cb(f"adm:accprofok:{_a122off_id}:1:d", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd122o, _NS(user_data={}, bot=_AMock()), f"adm:accprofok:{_a122off_id}:1:d", 111))
    _txt122o = str(_q122o.edit_message_text.call_args.args[0])
finally:
    _prov_exp.um.fetch_existing_users = _orig_fetch122b
    _prov_exp.um.list_um_profiles = _orig_prof122
    _prov_exp.um.renew_user = _orig_renew122
    _prov_exp.um.get_user_expiry = _orig_getexp122
    _prov_exp.um.get_user_password = _orig_getpw122
check("فعال‌سازی/تمدید از جزئیات اکانت: انتخاب پروفایل و تأیید کار می‌کند و مصرف صفر می‌شود",
      f"adm:accprof:{_a122off_id}:d:1" in _cbp122 and "Prof122B" in _txt122c
      and _renew122_calls[0][:3] == (server_id, "tog122off", "Prof122B")
      and bool(_renew122_calls[0][3])
      and "تمدید انجام شد" in _txt122o)
with SessionLocal() as _db122d:
    _st122off = _db122d.query(UserAccount.status).filter_by(id=_a122off_id).scalar()
check("پس از تمدید از جزئیات اکانت، وضعیت اکانت active می‌شود", _st122off == "active")
_p122 = admin_service.create_product({"name": "Prod122", "price": 1000})
with SessionLocal() as _db122e:
    _ap122 = UserAccount(user_id=_u122_id, username="tog122prod", password_encrypted="",
                         server_id=server_id, product_id=_p122.id, status="active",
                         expires_at=_future122)
    _db122e.add(_ap122); _db122e.commit(); _ap122_id = _ap122.id
_upd122pr, _q122pr = _fake_cb(f"adm:prodaccs:{_p122.id}:1", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd122pr, _NS(user_data={}, bot=_AMock()), f"adm:prodaccs:{_p122.id}:1", 111))
check("فهرست اکانت‌های محصول هم کنار هر اکانت دکمه غیرفعال‌سازی دارد",
      f"adm:accdis:{_ap122_id}:p{_p122.id}:1" in _markup_cbs(
          _q122pr.edit_message_text.call_args.kwargs["reply_markup"]))


print("== صفرشدن مصرف دیتابیس در تمدید مدیر (نسخه 1.3.123) ==")
from app.security.crypto import encrypt as _enc123, decrypt as _dec123
import datetime as _dt123
_future123 = _dt123.datetime.now(_dt123.timezone.utc) + _dt123.timedelta(days=20)
_past123 = _dt123.datetime.now(_dt123.timezone.utc) - _dt123.timedelta(days=2)
with SessionLocal() as _db123:
    _u123 = User(telegram_id=8881231, first_name="Zero123", status="active")
    _db123.add(_u123); _db123.flush()
    _db123.add(UserAccount(user_id=_u123.id, username="zero123acc",
                           password_encrypted=_enc123("Pw12345"),
                           server_id=server_id, status="expired",
                           expires_at=_past123, volume_used_bytes=500,
                           download_used_bytes=300, upload_used_bytes=200))
    _db123.add(UserAccount(user_id=_u123.id, username="zero123nopw",
                           password_encrypted="",
                           server_id=server_id, status="expired",
                           expires_at=_past123, volume_used_bytes=700,
                           download_used_bytes=400, upload_used_bytes=300))
    _db123.commit()
_renew123_calls = []
def _renew123(_sid, _uname, _prof, concurrent_connections=None, password=None):
    _renew123_calls.append((_sid, _uname, _prof, password))
_orig_renew123 = um.renew_user
_orig_getexp123 = um.get_user_expiry
_orig_getpw123 = um.get_user_password
um.renew_user = _renew123  # type: ignore
um.get_user_expiry = lambda _sid, _u: _future123  # type: ignore
um.get_user_password = lambda *a: None  # type: ignore
try:
    _r123a = provisioning.renew_mikrotik_user_for_admin(
        server_id, "zero123acc", "prof123", actor_id=111)
    _r123b = provisioning.renew_mikrotik_user_for_admin(
        server_id, "zero123nopw", "prof123", actor_id=111)
finally:
    um.renew_user = _orig_renew123  # type: ignore
    um.get_user_expiry = _orig_getexp123  # type: ignore
    um.get_user_password = _orig_getpw123  # type: ignore
with SessionLocal() as _db123b:
    _qa123 = _db123b.query(UserAccount).filter_by(username="zero123acc").one()
    _qb123 = _db123b.query(UserAccount).filter_by(username="zero123nopw").one()
    _vals123 = ((_qa123.volume_used_bytes, _qa123.download_used_bytes,
                 _qa123.upload_used_bytes, _qa123.status),
                (_qb123.volume_used_bytes, _qb123.download_used_bytes,
                 _qb123.upload_used_bytes, _qb123.status,
                 _dec123(_qb123.password_encrypted) if _qb123.password_encrypted else None))
check("تمدید مدیر با رمز ذخیره‌شده: بازسازی با همان رمز و صفرشدن مصرف دیتابیس ربات",
      _renew123_calls[0] == (server_id, "zero123acc", "prof123", "Pw12345")
      and _r123a.get("new_password") is None
      and _vals123[0] == (0, 0, 0, "active"))
check("تمدید مدیر بدون رمز شناخته‌شده: رمز تازه ساخته نمی‌شود، بازسازی نمی‌شود و مصرف دیتابیس هم صفر نمی‌شود",
      _renew123_calls[1] == (server_id, "zero123nopw", "prof123", None)
      and _r123b.get("new_password") is None
      and _r123b.get("usage_zeroed") is False
      and _vals123[1][:4] == (700, 400, 300, "active")
      and _vals123[1][4] is None)


print("== جستجو در فهرست‌های کاربران میکروتیک (نسخه 1.3.124) ==")
_mkt124_users = [
    {"source": "user-manager", "username": "Srch124Alice", "disabled": False, "shared_users": 1},
    {"source": "user-manager", "username": "bob124x", "disabled": False, "shared_users": 1},
    {"source": "user-manager", "username": "carol125", "disabled": False, "shared_users": 1},
]
_orig_fetch124 = _prov_exp.um.fetch_existing_users
_orig_set124 = _prov_exp.um.set_user_disabled
_set124_calls = []
def _set124(_sid, _uname, _dis):
    _set124_calls.append((_sid, _uname, bool(_dis)))
    for _it in _mkt124_users:
        if _it["username"] == _uname:
            _it["disabled"] = bool(_dis)
    return True
_prov_exp.um.fetch_existing_users = lambda _sid: (list(_mkt124_users), [])
_prov_exp.um.set_user_disabled = _set124
try:
    _prov_exp.list_mikrotik_users_for_admin(server_id, live=True)  # ایمپورت سینک روزانه شبیه‌سازی شود تا فهرست از دیتابیس بیاید
    _upd124, _q124 = _fake_cb(f"adm:mktlist:{server_id}:1:all", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd124, _NS(user_data={}, bot=_AMock()),
        f"adm:mktlist:{server_id}:1:all", 111))
    _cbs124 = _markup_cbs(_q124.edit_message_text.call_args.kwargs["reply_markup"])
    check("فهرست میکروتیک یک سرور دکمه جستجو دارد",
          f"adm:mktsearch:{server_id}" in _cbs124)
    _ctx124 = _NS(user_data={}, bot=_AMock())
    _upd124s, _q124s = _fake_cb(f"adm:mktsearch:{server_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd124s, _ctx124, f"adm:mktsearch:{server_id}", 111))
    _state124_ok = (_ctx124.user_data.get("state") or {}).get("kind") == "adm_mkt_search"
    _txt124 = _NS(effective_user=_NS(id=111),
                  message=_NS(text="124", reply_text=_AMock()))
    _asyncio.run(_adm_h.handle_text(_txt124, _ctx124, _ctx124.user_data["state"], "124"))
    _btn124_cbs = _markup_cbs(_txt124.message.reply_text.call_args.kwargs["reply_markup"])
    _upd124r, _q124r = _fake_cb(f"adm:mktlist:{server_id}:1:q_124", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd124r, _NS(user_data={}, bot=_AMock()),
        f"adm:mktlist:{server_id}:1:q_124", 111))
    _txt124r = str(_q124r.edit_message_text.call_args.args[0])
    check("جستجوی قسمتی در فهرست سرور: فقط یوزرهای منطبق (بدون حساسیت به بزرگی حروف) نشان داده می‌شوند",
          _state124_ok and f"adm:mktlist:{server_id}:1:q_124" in _btn124_cbs
          and "Srch124Alice" in _txt124r and "bob124x" in _txt124r
          and "carol125" not in _txt124r and "جستجو: «124»" in _txt124r)
    _upd124t, _q124t = _fake_cb(f"adm:mktset:{server_id}:1:q_124:0:1", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd124t, _NS(user_data={}, bot=_AMock()),
        f"adm:mktset:{server_id}:1:q_124:0:1", 111))
    _txt124t = str(_q124t.edit_message_text.call_args.args[0])
    check("تاگل از صفحه نتایج جستجو روی کاربر درست اعمال و همان جستجو حفظ می‌شود",
          _set124_calls == [(server_id, "bob124x", True)]
          and "bob124x" in _txt124t and "carol125" not in _txt124t)
finally:
    _prov_exp.um.fetch_existing_users = _orig_fetch124
    _prov_exp.um.set_user_disabled = _orig_set124

_orig_lmfa124 = _adm_h.list_mikrotik_users_for_admin
_items124 = [
    {"username": "AllSrch124a", "in_bot": True, "bot_account_id": 9101,
     "disabled": False, "shared_users": 1, "sources": ["user-manager"],
     "expiry_category": "valid", "um_states": [], "um_profiles": [],
     "owner_telegram_id": 555},
    {"username": "other124b", "in_bot": False, "bot_account_id": None,
     "disabled": False, "shared_users": 1, "sources": ["user-manager"],
     "expiry_category": "valid", "um_states": [], "um_profiles": [],
     "owner_telegram_id": None},
    {"username": "plain128z", "in_bot": False, "bot_account_id": None,
     "disabled": False, "shared_users": 1, "sources": ["user-manager"],
     "expiry_category": "valid", "um_states": [], "um_profiles": [],
     "owner_telegram_id": None},
]
_adm_h.list_mikrotik_users_for_admin = lambda _sid: {
    "items": [dict(x) for x in _items124], "errors": [], "server_name": "Srv124"}
try:
    _ctx124b = _NS(user_data={}, bot=_AMock())
    _upd124b, _q124b = _fake_cb("adm:allmktsearch", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd124b, _ctx124b, "adm:allmktsearch", 111))
    _state124b_ok = (_ctx124b.user_data.get("state") or {}).get("kind") == "adm_allmkt_search"
    _txt124b = _NS(effective_user=_NS(id=111),
                   message=_NS(text="SRCH124", reply_text=_AMock()))
    _asyncio.run(_adm_h.handle_text(_txt124b, _ctx124b, _ctx124b.user_data["state"], "SRCH124"))
    _btn124b_cbs = _markup_cbs(_txt124b.message.reply_text.call_args.kwargs["reply_markup"])
    _upd124br, _q124br = _fake_cb("adm:allmktflt:q_SRCH124", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd124br, _NS(user_data={}, bot=_AMock()), "adm:allmktflt:q_SRCH124", 111))
    _txt124br = str(_q124br.edit_message_text.call_args.args[0])
    _cbs124br = _markup_cbs(_q124br.edit_message_text.call_args.kwargs["reply_markup"])
    check("جستجو در نمای همه سرورها: قسمتی از یوزر با هر بزرگی حروف پیدا می‌شود و دکمه جستجو در فیلترها هست",
          _state124b_ok and "adm:allmktflt:q_SRCH124" in _btn124b_cbs
          and "AllSrch124a" in _txt124br and "other124b" not in _txt124br
          and "plain128z" not in _txt124br and "adm:allmktsearch" in _cbs124br)
finally:
    _adm_h.list_mikrotik_users_for_admin = _orig_lmfa124


print("== نمایش مقدار فعلی هنگام ویرایش (نسخه 1.3.125) ==")
check("خط مقدار فعلی: مقدار ثبت‌شده، حالت خالی و ماسک رمز",
      _adm_h._cur_line("شماره کارت", "6037990000000006") == "شماره کارت فعلی: 6037990000000006\n"
      and _adm_h._cur_line("شماره کارت", None) == "شماره کارت فعلی: ثبت نشده است\n"
      and _adm_h._cur_line("رمز عبور", "secret123", mask=True) == "رمز عبور فعلی: ••• (ثبت شده است)\n")
_orig_card125 = admin_service.get_setting("card_number")
admin_service.set_setting("card_number", "6037990000000006")
_upd125, _q125 = _fake_cb("adm:setcard:card_number", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd125, _NS(user_data={}, bot=_AMock()), "adm:setcard:card_number", 111))
_txt125 = str(_q125.edit_message_text.call_args.args[0])
admin_service.set_setting("card_number", _orig_card125 or "")
check("ویرایش شماره کارت سیستم: شماره کارت ثبتی فعلی در پیام ویرایش نشان داده می‌شود",
      "6037990000000006" in _txt125 and "شماره کارت فعلی" in _txt125)
_upd125s, _q125s = _fake_cb(f"adm:srvedit:{server_id}:host", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd125s, _NS(user_data={}, bot=_AMock()), f"adm:srvedit:{server_id}:host", 111))
_txt125s = str(_q125s.edit_message_text.call_args.args[0])
_upd125p, _q125p = _fake_cb(f"adm:srvedit:{server_id}:password", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd125p, _NS(user_data={}, bot=_AMock()), f"adm:srvedit:{server_id}:password", 111))
_txt125p = str(_q125p.edit_message_text.call_args.args[0])
check("ویرایش سرور: مقدار فعلی هاست نشان داده می‌شود و رمز عبور ماسک می‌ماند",
      "127.0.0.1" in _txt125s and "•••" in _txt125p and "mkpass" not in _txt125p)
_p125 = admin_service.create_product({"name": "Cur125Prod", "price": 123000,
                                      "duration_days": 45, "volume_bytes": 1024**3})
_upd125pr, _q125pr = _fake_cb(f"adm:prodedit:{_p125.id}:price", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd125pr, _NS(user_data={}, bot=_AMock()), f"adm:prodedit:{_p125.id}:price", 111))
_txt125pr = str(_q125pr.edit_message_text.call_args.args[0])
check("ویرایش قیمت محصول: قیمت فعلی در پیام ویرایش نشان داده می‌شود",
      "12,300 تومان" in _txt125pr and "قیمت (تومان) فعلی" in _txt125pr)
_orig_my125 = admin_service.get_own_card(111)
admin_service.set_own_card(111, "number", "6219860000000002")
_upd125m, _q125m = _fake_cb("adm:mycardnum", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd125m, _NS(user_data={}, bot=_AMock()), "adm:mycardnum", 111))
_txt125m = str(_q125m.edit_message_text.call_args.args[0])
if _orig_my125 and _orig_my125.get("number"):
    admin_service.set_own_card(111, "number", _orig_my125["number"])
    if _orig_my125.get("holder"):
        admin_service.set_own_card(111, "holder", _orig_my125["holder"])
else:
    admin_service.clear_own_card(111)
check("ویرایش شماره کارت شخصی مدیر: شماره فعلی در پیام ویرایش نشان داده می‌شود",
      "6219860000000002" in _txt125m and "شماره کارت فعلی" in _txt125m)
import datetime as _dt125
_future125 = _dt125.datetime.now(_dt125.timezone.utc) + _dt125.timedelta(days=15)
with SessionLocal() as _db125:
    _u125 = User(telegram_id=8881251, first_name="Cur125", status="active")
    _db125.add(_u125); _db125.flush()
    _a125 = UserAccount(user_id=_u125.id, username="cur125acc", password_encrypted="",
                        server_id=server_id, product_id=None, status="active",
                        concurrent_limit=3, expires_at=_future125)
    _db125.add(_a125); _db125.commit()
    _u125_id, _a125_id = _u125.id, _a125.id
wallet.credit(_u125_id, 45000, "adjustment", note="تست مقدار فعلی")
_upd125w, _q125w = _fake_cb(f"adm:userwallet:{_u125_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd125w, _NS(user_data={}, bot=_AMock()), f"adm:userwallet:{_u125_id}", 111))
_txt125w = str(_q125w.edit_message_text.call_args.args[0])
_upd125c, _q125c = _fake_cb(f"adm:accconc:{_a125_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd125c, _NS(user_data={}, bot=_AMock()), f"adm:accconc:{_a125_id}", 111))
_txt125c = str(_q125c.edit_message_text.call_args.args[0])
check("ویرایش موجودی کیف پول و اتصال همزمان: مقدار فعلی در پیام ویرایش نشان داده می‌شود",
      "4,500 تومان" in _txt125w and "موجودی کیف پول فعلی" in _txt125w
      and "تعداد اتصال همزمان فعلی" in _txt125c and "3" in _txt125c.split("فعلی:")[-1].split("\n")[0])
_cfg125_now = admin_service.get_test_config().duration_hours
_upd125t, _q125t = _fake_cb("adm:testcfg_hours", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd125t, _NS(user_data={}, bot=_AMock()), "adm:testcfg_hours", 111))
_txt125t = str(_q125t.edit_message_text.call_args.args[0])
check("ویرایش مدت اکانت تست: مدت فعلی در پیام ویرایش نشان داده می‌شود",
      f"مدت اکانت تست (ساعت) فعلی: {_cfg125_now}" in _txt125t)




print("== تست سرتاسری تمدید از داخل ربات: کاربر با تغییر محصول + مدیر از کارت کاربر و نمای همه سرورها (نسخه 1.3.126) ==")
import datetime as _dt126
_future126 = _dt126.datetime.now(_dt126.timezone.utc) + _dt126.timedelta(days=33)
_past126 = _dt126.datetime.now(_dt126.timezone.utc) - _dt126.timedelta(days=5)
_renew126_calls = []
_ensure126_calls = []
def _renew126(_sid, _uname, _prof, _conc=None, concurrent_connections=None, password=None):
    _renew126_calls.append((_sid, _uname, _prof,
                            _conc if _conc is not None else concurrent_connections,
                            password))
def _ensure126(_sid, _pname, _vol, _val="30d"):
    _ensure126_calls.append((_sid, _pname, _vol, _val))
    return f"prof126-{_pname}"
def _live126_item(_uname, _acc_id, _tg, _conc, _disabled):
    return {"username": _uname, "in_bot": True, "bot_account_id": _acc_id,
            "disabled": _disabled, "shared_users": _conc,
            "sources": ["user-manager"],
            "expiry_category": "expired" if _disabled else "valid",
            "um_states": [], "um_profiles": [], "owner_telegram_id": _tg}
_live126 = {"items": []}
_orig_renew126 = um.renew_user
_orig_ensure126 = um.ensure_profile_and_limitation
_orig_listprof126 = um.list_um_profiles
_orig_getexp126 = um.get_user_expiry
_orig_getpw126 = um.get_user_password
_orig_lmfa126 = _adm_h.list_mikrotik_users_for_admin
um.renew_user = _renew126  # type: ignore
um.ensure_profile_and_limitation = _ensure126  # type: ignore
um.list_um_profiles = lambda _sid: ["Prof126A", "Prof126B"]  # type: ignore
um.get_user_expiry = lambda _sid, _u: _future126  # type: ignore
um.get_user_password = lambda _sid, _u: "ServerPw126" if _u == "all126acc" else None  # type: ignore
_adm_h.list_mikrotik_users_for_admin = lambda _sid: {  # type: ignore
    "items": [dict(x) for x in _live126["items"]] if _sid == server_id else [],
    "errors": [], "server_name": "Srv126"}
try:
    # --- الف) تمدید توسط خود کاربر از داخل ربات، با محصول دیگر (پرداخت کیف پول) ---
    with SessionLocal() as _db126:
        _u126 = User(telegram_id=8881261, first_name="Renew126", status="active")
        _db126.add(_u126); _db126.flush()
        _acc126 = UserAccount(
            user_id=_u126.id, username="renew126acc",
            password_encrypted=encrypt("Pw126secret"), server_id=server_id,
            product_id=product_id, status="active",
            expires_at=_future126 - _dt126.timedelta(days=23),
            volume_limit_bytes=1024 ** 3, volume_used_bytes=999000,
            download_used_bytes=700000, upload_used_bytes=299000,
            concurrent_limit=3)
        _db126.add(_acc126); _db126.commit()
        _u126_id, _acc126_id = _u126.id, _acc126.id
    wallet.credit(_u126_id, 50_000_000, "gift", note="تست 126")
    _p126 = admin_service.create_product({
        "name": "Renew126NewProd", "price": 555000, "duration_days": 90,
        "volume_bytes": 8 * 1024 ** 3})
    _ctx126 = _NS(user_data={}, bot=_AMock())
    _d126 = f"renewacc:{_acc126_id}"
    _upd126, _q126 = _fake_cb(_d126, tg=8881261)
    _asyncio.run(_usr_h.handle_callback(_upd126, _ctx126, _d126, 8881261))
    _args126, _kwargs126 = _q126.edit_message_text.call_args
    _mk126 = _kwargs126.get("reply_markup") or (_args126[1] if len(_args126) > 1 else None)
    _cbs126 = _markup_cbs(_mk126) if _mk126 else []
    _d126b = f"renewprod:{_p126.id}"
    _upd126b, _q126b = _fake_cb(_d126b, tg=8881261)
    _asyncio.run(_usr_h.handle_callback(_upd126b, _ctx126, _d126b, 8881261))
    _txt126b = str(_q126b.edit_message_text.call_args.args[0])
    _upd126c, _q126c = _fake_cb("pay_wallet", tg=8881261)
    _asyncio.run(_usr_h.handle_callback(_upd126c, _ctx126, "pay_wallet", 8881261))
    _txt126c = str(_q126c.edit_message_text.call_args.args[0])
    with SessionLocal() as _db126b:
        _acc126_after = _db126b.get(UserAccount, _acc126_id)
    check("تمدید کاربر از ربات با محصول دیگر: محصول و سقف حجم عوض شد و مصرف قبلی کامل صفر شد",
          f"renewprod:{_p126.id}" in _cbs126
          and "Renew126NewProd" in _txt126b
          and _acc126_after.product_id == _p126.id
          and _acc126_after.volume_limit_bytes == 8 * 1024 ** 3
          and _acc126_after.volume_used_bytes == 0
          and _acc126_after.download_used_bytes == 0
          and _acc126_after.upload_used_bytes == 0
          and _acc126_after.status == "active")
    check("تمدید کاربر از ربات: روی سرور پروفایل محصول جدید با بازسازی کاربر UM (همان رمز) فعال شد تا مصرف سرور هم صفر شود",
          _ensure126_calls == [(server_id, "Renew126NewProd", 8 * 1024 ** 3, "90d")]
          and _renew126_calls == [(server_id, "renew126acc", "prof126-Renew126NewProd", 3, "Pw126secret")]
          and "مصرف شما صفر شد" in _txt126c)

    # --- ب) تمدید مدیر از بخش کاربران (کارت کاربر) با پروفایل دیگر ---
    with SessionLocal() as _db126c:
        _u126b = User(telegram_id=8881262, first_name="Adm126", status="active")
        _db126c.add(_u126b); _db126c.flush()
        _acc126b = UserAccount(
            user_id=_u126b.id, username="adm126acc",
            password_encrypted=encrypt("Adm126pw"), server_id=server_id,
            product_id=product_id, status="disabled", expires_at=_past126,
            volume_limit_bytes=2 * 1024 ** 3, volume_used_bytes=888000,
            download_used_bytes=600000, upload_used_bytes=288000,
            concurrent_limit=2)
        _db126c.add(_acc126b); _db126c.commit()
        _u126b_id, _acc126b_id = _u126b.id, _acc126b.id
    _live126["items"].append(_live126_item("adm126acc", _acc126b_id, 8881262, 2, True))
    _d126d = f"adm:accprof:{_acc126b_id}:u{_u126b_id}:1"
    _upd126d, _q126d = _fake_cb(_d126d, tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd126d, _NS(user_data={}, bot=_AMock()), _d126d, 111))
    _txt126d = str(_q126d.edit_message_text.call_args.args[0])
    _d126e = f"adm:accprofok:{_acc126b_id}:1:u{_u126b_id}"
    _upd126e, _q126e = _fake_cb(_d126e, tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd126e, _NS(user_data={}, bot=_AMock()), _d126e, 111))
    _txt126e = str(_q126e.edit_message_text.call_args.args[0])
    with SessionLocal() as _db126d:
        _acc126b_after = _db126d.get(UserAccount, _acc126b_id)
    _exp126b = _acc126b_after.expires_at
    if _exp126b is not None and _exp126b.tzinfo is None:
        _exp126b = _exp126b.replace(tzinfo=_dt126.timezone.utc)
    check("تمدید مدیر از بخش کاربران با پروفایل دیگر: مصرف دیتابیس صفر، اکانت فعال و انقضا از سرور تازه شد",
          "Prof126B" in _txt126d
          and _acc126b_after.volume_used_bytes == 0
          and _acc126b_after.download_used_bytes == 0
          and _acc126b_after.upload_used_bytes == 0
          and _acc126b_after.status == "active"
          and _exp126b is not None
          and (_exp126b - _dt126.datetime.now(_dt126.timezone.utc)).days >= 30)
    check("تمدید مدیر از بخش کاربران: روی سرور پروفایل انتخابی با بازسازی UM (رمز ذخیره‌شده) اعمال شد",
          _renew126_calls[-1] == (server_id, "adm126acc", "Prof126B", 2, "Adm126pw")
          and "مصرف کاربر صفر شد" in _txt126e)

    # --- ج) تمدید مدیر از نمای «همه کاربران میکروتیک» (همه سرورها)، اکانت بدون رمز ذخیره‌شده ---
    with SessionLocal() as _db126e:
        _u126c = User(telegram_id=8881263, first_name="All126", status="active")
        _db126e.add(_u126c); _db126e.flush()
        _acc126c = UserAccount(
            user_id=_u126c.id, username="all126acc",
            password_encrypted="", server_id=server_id,
            product_id=product_id, status="disabled", expires_at=_past126,
            volume_limit_bytes=1024 ** 3, volume_used_bytes=777000,
            download_used_bytes=500000, upload_used_bytes=277000,
            concurrent_limit=1)
        _db126e.add(_acc126c); _db126e.commit()
        _u126c_id, _acc126c_id = _u126c.id, _acc126c.id
    _live126["items"].append(_live126_item("all126acc", _acc126c_id, 8881263, 1, True))
    _d126f = "adm:allmktprofok:q_all126acc:1:0:0"
    _upd126f, _q126f = _fake_cb(_d126f, tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd126f, _NS(user_data={}, bot=_AMock()), _d126f, 111))
    _txt126f = str(_q126f.edit_message_text.call_args.args[0])
    with SessionLocal() as _db126f:
        _acc126c_after = _db126f.get(UserAccount, _acc126c_id)
    check("تمدید مدیر از نمای همه سرورها: رمز فعلی از سرور خوانده و ذخیره شد (عوض نشد) و مصرف صفر شد",
          _renew126_calls[-1] == (server_id, "all126acc", "Prof126A", 1, "ServerPw126")
          and decrypt(_acc126c_after.password_encrypted) == "ServerPw126"
          and "رمز جدید کاربر" not in _txt126f
          and "مصرف کاربر صفر شد" in _txt126f
          and "عوض نشد" in _txt126f
          and _acc126c_after.volume_used_bytes == 0
          and _acc126c_after.download_used_bytes == 0
          and _acc126c_after.upload_used_bytes == 0
          and _acc126c_after.status == "active")

    # --- د) تمدید مدیر از فهرست تفصیلی یک سرور (مسیر سوم مدیر) ---
    with SessionLocal() as _db126g:
        _u126d = User(telegram_id=8881264, first_name="Mkt126", status="active")
        _db126g.add(_u126d); _db126g.flush()
        _acc126d = UserAccount(
            user_id=_u126d.id, username="mkt126acc",
            password_encrypted=encrypt("Mkt126pw"), server_id=server_id,
            product_id=product_id, status="disabled", expires_at=_past126,
            volume_limit_bytes=1024 ** 3, volume_used_bytes=666000,
            download_used_bytes=400000, upload_used_bytes=266000,
            concurrent_limit=3)
        _db126g.add(_acc126d); _db126g.commit()
        _u126d_id, _acc126d_id = _u126d.id, _acc126d.id
    _live126["items"].append(_live126_item("mkt126acc", _acc126d_id, 8881264, 3, True))
    _d126g = f"adm:mktprofok:{server_id}:1:q_mkt126acc:0:1"
    _upd126g, _q126g = _fake_cb(_d126g, tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd126g, _NS(user_data={}, bot=_AMock()), _d126g, 111))
    with SessionLocal() as _db126h:
        _acc126d_after = _db126h.get(UserAccount, _acc126d_id)
    check("تمدید مدیر از فهرست یک سرور با پروفایل دیگر: مصرف صفر و روی سرور با بازسازی UM اعمال شد",
          _renew126_calls[-1] == (server_id, "mkt126acc", "Prof126B", 3, "Mkt126pw")
          and _acc126d_after.volume_used_bytes == 0
          and _acc126d_after.download_used_bytes == 0
          and _acc126d_after.upload_used_bytes == 0
          and _acc126d_after.status == "active")
finally:
    um.renew_user = _orig_renew126  # type: ignore
    um.ensure_profile_and_limitation = _orig_ensure126  # type: ignore
    um.list_um_profiles = _orig_listprof126  # type: ignore
    um.get_user_expiry = _orig_getexp126  # type: ignore
    um.get_user_password = _orig_getpw126  # type: ignore
    _adm_h.list_mikrotik_users_for_admin = _orig_lmfa126  # type: ignore



print("== رمز کاربر هرگز عوض نمی‌شود + نمایش محصول/مبلغ رسید (نسخه 1.3.127) ==")
# --- الف) مدیر: اکانت بدون رمز شناخته‌شده و غیرقابل خواندن از سرور → رمز دست نمی‌خورد ---
_renew127_calls = []
def _renew127(_sid, _uname, _prof, _conc=None, concurrent_connections=None, password=None):
    _renew127_calls.append((_sid, _uname, _prof,
                            _conc if _conc is not None else concurrent_connections,
                            password))
_live127 = {"items": []}
_orig_renew127 = um.renew_user
_orig_listprof127 = um.list_um_profiles
_orig_getexp127 = um.get_user_expiry
_orig_getpw127 = um.get_user_password
_orig_setpw127 = um.set_user_password
_orig_lmfa127 = _adm_h.list_mikrotik_users_for_admin
_setpw127_calls = []
um.renew_user = _renew127  # type: ignore
um.list_um_profiles = lambda _sid: ["Prof127A"]  # type: ignore
um.get_user_expiry = lambda _sid, _u: _future126  # type: ignore
um.set_user_password = lambda *a, **k: _setpw127_calls.append(a)  # type: ignore
_adm_h.list_mikrotik_users_for_admin = lambda _sid: {  # type: ignore
    "items": [dict(x) for x in _live127["items"]] if _sid == server_id else [],
    "errors": [], "server_name": "Srv127"}
try:
    with SessionLocal() as _db127:
        _u127 = User(telegram_id=8881271, first_name="NoPw127", status="active")
        _db127.add(_u127); _db127.flush()
        _acc127 = UserAccount(
            user_id=_u127.id, username="nopw127acc", password_encrypted="",
            server_id=server_id, product_id=product_id, status="disabled",
            expires_at=_past126, volume_limit_bytes=1024 ** 3,
            volume_used_bytes=555000, download_used_bytes=400000,
            upload_used_bytes=155000, concurrent_limit=2)
        _db127.add(_acc127); _db127.commit()
        _u127_id, _acc127_id = _u127.id, _acc127.id
    _live127["items"].append(
        {"username": "nopw127acc", "in_bot": True, "bot_account_id": _acc127_id,
         "disabled": True, "shared_users": 2, "sources": ["user-manager"],
         "expiry_category": "expired", "um_states": [], "um_profiles": [],
         "owner_telegram_id": 8881271})
    um.get_user_password = lambda _sid, _u: None  # type: ignore
    _d127 = f"adm:accprofok:{_acc127_id}:0:u{_u127_id}"
    _upd127, _q127 = _fake_cb(_d127, tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd127, _NS(user_data={}, bot=_AMock()), _d127, 111))
    _txt127 = str(_q127.edit_message_text.call_args.args[0])
    with SessionLocal() as _db127b:
        _acc127_after = _db127b.get(UserAccount, _acc127_id)
    check("تمدید مدیر با رمز ناشناخته: رمز تازه ساخته نمی‌شود، روی سرور بازسازی نمی‌شود و مصرف صفر نمی‌شود",
          _renew127_calls[-1] == (server_id, "nopw127acc", "Prof127A", 2, None)
          and _setpw127_calls == []
          and _acc127_after.volume_used_bytes == 555000
          and _acc127_after.download_used_bytes == 400000
          and _acc127_after.upload_used_bytes == 155000
          and not _acc127_after.password_encrypted
          and _acc127_after.status == "active")
    check("پیام نتیجه تمدید مدیر: صریح می‌گوید رمز عوض نشد و مصرف سرور صفر نشد (ادعای دروغ صفرشدن نیست)",
          "مصرف روی سرور صفر نشد" in _txt127 and "رمز کاربر عوض نشود" in _txt127
          and "مصرف کاربر صفر شد" not in _txt127)

    # --- ب) کاربر: اکانت ایمپورت‌شده با رمز خوانده‌شده از سرور → بازسازی با همان رمز + ذخیره ---
    um.get_user_password = lambda _sid, _u: "Claim127Pw"  # type: ignore
    um.ensure_profile_and_limitation = lambda *a, **k: "prof127"  # type: ignore
    with SessionLocal() as _db127c:
        _u127b = User(telegram_id=8881272, first_name="Claim127", status="active")
        _db127c.add(_u127b); _db127c.flush()
        _acc127b = UserAccount(
            user_id=_u127b.id, username="claim127acc", password_encrypted="",
            server_id=server_id, product_id=product_id, status="active",
            is_imported=True, expires_at=_future126,
            volume_limit_bytes=1024 ** 3, volume_used_bytes=444000,
            download_used_bytes=300000, upload_used_bytes=144000)
        _db127c.add(_acc127b); _db127c.commit()
        _u127b_id, _acc127b_id = _u127b.id, _acc127b.id
    _o127 = orders.create_order(_u127b_id, product_id, "wallet", server_id=server_id,
                                account_id=_acc127b_id, idempotency_key="v127-claim-renew")
    orders.mark_paid(_o127.id)
    _r127 = provisioning.provision_order(_o127.id)
    with SessionLocal() as _db127d:
        _acc127b_after = _db127d.get(UserAccount, _acc127b_id)
    check("تمدید کاربرِ اکانت ایمپورت‌شده: رمز فعلی از سرور خوانده شد، با همان رمز بازسازی و ذخیره شد (رمز عوض نشد)",
          _renew127_calls[-1] == (server_id, "claim127acc", "prof127", 3, "Claim127Pw")
          and decrypt(_acc127b_after.password_encrypted) == "Claim127Pw"
          and _acc127b_after.volume_used_bytes == 0
          and _r127.get("usage_zeroed") and _setpw127_calls == [])

    # --- ج) کاربر: اکانت ایمپورت‌شده با رمز غیرقابل خواندن → دو تمدید هم رمز تازه ساخته نمی‌شود و قفل می‌ماند ---
    um.get_user_password = lambda _sid, _u: None  # type: ignore
    with SessionLocal() as _db127e:
        _u127c = User(telegram_id=8881273, first_name="Claim127b", status="active")
        _db127e.add(_u127c); _db127e.flush()
        _acc127c = UserAccount(
            user_id=_u127c.id, username="claim127bacc", password_encrypted="",
            server_id=server_id, product_id=product_id, status="active",
            is_imported=True, expires_at=_future126,
            volume_limit_bytes=1024 ** 3, volume_used_bytes=333000,
            download_used_bytes=200000, upload_used_bytes=133000)
        _db127e.add(_acc127c); _db127e.commit()
        _u127c_id, _acc127c_id = _u127c.id, _acc127c.id
    _o127b1 = orders.create_order(_u127c_id, product_id, "wallet", server_id=server_id,
                                  account_id=_acc127c_id, idempotency_key="v127-claimb-renew1")
    orders.mark_paid(_o127b1.id)
    _r127b1 = provisioning.provision_order(_o127b1.id)
    _o127b2 = orders.create_order(_u127c_id, product_id, "wallet", server_id=server_id,
                                  account_id=_acc127c_id, idempotency_key="v127-claimb-renew2")
    orders.mark_paid(_o127b2.id)
    _r127b2 = provisioning.provision_order(_o127b2.id)
    with SessionLocal() as _db127f:
        _acc127c_after = _db127f.get(UserAccount, _acc127c_id)
    check("تمدید کاربر با رمز غیرقابل خواندن: بعد از دو تمدید هم رمز تازه ساخته نمی‌شود، مصرف صفر نمی‌شود و قفل تحویل می‌ماند",
          _renew127_calls[-1] == (server_id, "claim127bacc", "prof127", 3, None)
          and _r127b1["renewals_count"] == 1 and _r127b2["renewals_count"] == 2
          and _common.credentials_locked(_r127b2)
          and not _acc127c_after.password_encrypted
          and _acc127c_after.volume_used_bytes == 333000
          and _setpw127_calls == [])
finally:
    um.renew_user = _orig_renew127  # type: ignore
    um.list_um_profiles = _orig_listprof127  # type: ignore
    um.get_user_expiry = _orig_getexp127  # type: ignore
    um.get_user_password = _orig_getpw127  # type: ignore
    um.set_user_password = _orig_setpw127  # type: ignore
    _adm_h.list_mikrotik_users_for_admin = _orig_lmfa127  # type: ignore

# --- د) رسید: نام محصول و مبلغ در لیست رسیدهای مدیر و در اعلان رسید ---
from app.models import PaymentReceipt as _PR127
_pr127 = admin_service.create_product({
    "name": "Receipt127Prod", "price": 314000, "duration_days": 30,
    "volume_bytes": 1024 ** 3})
with SessionLocal() as _db127g:
    _u127d = User(telegram_id=8881274, first_name="Buyer127", status="active")
    _db127g.add(_u127d); _db127g.flush(); _u127d_id = _u127d.id; _db127g.commit()
wallet.credit(_u127d_id, 500_000, "gift", note="تست رسید 127")
_o127d = orders.create_order(_u127d_id, _pr127.id, "card", server_id=server_id,
                             idempotency_key="v127-receipt-list")
orders.apply_wallet_deduction(_o127d.id, 100_000)
with SessionLocal() as _db127h:
    _db127h.add(_PR127(order_id=_o127d.id, user_id=_u127d_id,
                       photo_file_id="FID127", status="pending"))
    _od127 = _db127h.get(Order, _o127d.id)
    _od127.status = "reviewing"
    _db127h.commit()
_upd127r, _q127r = _fake_cb("adm_receipts", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd127r, _NS(user_data={}, bot=_AMock()), "adm_receipts", 111))
_txt127r = str(_q127r.edit_message_text.call_args.args[0])
check("لیست رسیدهای در انتظار مدیر: نام محصول، مبلغ سفارش و مبلغ قابل پرداخت با کارت نشان داده می‌شود",
      "Receipt127Prod" in _txt127r
      and _common.rial(314000) in _txt127r
      and _common.rial(214000) in _txt127r)

# اعلان رسید هنگام ثبت توسط کاربر (receipt_handler)
_pr127b = admin_service.create_product({
    "name": "Receipt127ProdB", "price": 222000, "duration_days": 30,
    "volume_bytes": 1024 ** 3})
with SessionLocal() as _db127i:
    _u127e = User(telegram_id=8881275, first_name="Buyer127b", username="buyer127b", status="active")
    _db127i.add(_u127e); _db127i.flush(); _u127e_id = _u127e.id; _db127i.commit()
wallet.credit(_u127e_id, 500_000, "gift", note="تست رسید 127")
_o127e = orders.create_order(_u127e_id, _pr127b.id, "card", server_id=server_id,
                             idempotency_key="v127-receipt-notif")
orders.apply_wallet_deduction(_o127e.id, 22_000)
_bot127 = _AMock()
_upd127n = _NS(
    message=_NS(photo=[_NS(file_id="FID127B")], from_user=_NS(id=8881275),
                reply_text=_AMock()),
    effective_user=_NS(id=8881275))
_ctx127n = _NS(user_data={}, bot=_bot127)
_asyncio.run(_bot_main.receipt_handler(_upd127n, _ctx127n))
_sent_texts127 = [c.kwargs.get("text", "") for c in _bot127.send_message.await_args_list]
with SessionLocal() as _db127j:
    _rc127 = _db127j.query(_PR127).filter_by(order_id=_o127e.id).one()
check("اعلان رسید به مدیر: نام محصول، مبلغ سفارش، کسر کیف پول و مبلغ قابل پرداخت با کارت در پیام اعلان است",
      _rc127.status == "pending"
      and any("Receipt127ProdB" in t and _common.rial(222000) in t
              and _common.rial(200000) in t for t in _sent_texts127))



print("== هشدار ۹۰٪ حجم + بسته رزرو (نسخه 1.3.128) ==")
from app.scheduler.jobs import volume_reserve_job as _vrj128
_renew128_calls = []
_ensure128_calls = []
def _renew128(_sid, _uname, _prof, _conc=None, concurrent_connections=None, password=None):
    _renew128_calls.append((_sid, _uname, _prof,
                            _conc if _conc is not None else concurrent_connections,
                            password))
def _ensure128(_sid, _pname, _vol, _val="30d"):
    _ensure128_calls.append((_sid, _pname, _vol, _val))
    return f"prof128-{_pname}"
_pw128_by_user = {}
_orig_renew128 = um.renew_user
_orig_ensure128 = um.ensure_profile_and_limitation
_orig_getpw128 = um.get_user_password
um.renew_user = _renew128  # type: ignore
um.ensure_profile_and_limitation = _ensure128  # type: ignore
um.get_user_password = lambda _sid, _u: _pw128_by_user.get(_u)  # type: ignore
try:
    _p128_old = admin_service.create_product({
        "name": "Prod128Old", "price": 100000, "duration_days": 30,
        "volume_bytes": 1024 ** 3})
    _p128_res = admin_service.create_product({
        "name": "Prod128Reserve", "price": 200000, "duration_days": 45,
        "volume_bytes": 5 * 1024 ** 3})
    # --- الف) هشدار ۹۰٪: زیر ۹۰ هیچ، روی ۹۰ یک‌بار، تکرار نمی‌شود ---
    with SessionLocal() as _db128:
        _u128 = User(telegram_id=8881281, first_name="Warn128", status="active")
        _db128.add(_u128); _db128.flush()
        _acc128 = UserAccount(
            user_id=_u128.id, username="warn128acc",
            password_encrypted=encrypt("Warn128pw"), server_id=server_id,
            product_id=_p128_old.id, status="active", expires_at=_future126,
            volume_limit_bytes=1000, volume_used_bytes=899,
            download_used_bytes=899, upload_used_bytes=0)
        _db128.add(_acc128); _db128.commit()
        _u128_id, _acc128_id = _u128.id, _acc128.id
    _bot128 = _AMock()
    _asyncio.run(_vrj128(_bot128))
    _sent128 = [c for c in _bot128.send_message.await_args_list
                if c.kwargs.get("chat_id") == 8881281]
    check("هشدار حجم: زیر ۹۰٪ هیچ پیامی نمی‌آید", len(_sent128) == 0)
    with SessionLocal() as _db128b:
        _db128b.query(UserAccount).filter_by(id=_acc128_id).update(
            {"volume_used_bytes": 900, "download_used_bytes": 900})
        _db128b.commit()
    _bot128 = _AMock()
    _asyncio.run(_vrj128(_bot128))
    _sent128 = [c for c in _bot128.send_message.await_args_list
                if c.kwargs.get("chat_id") == 8881281]
    _txt128w = _sent128[0].kwargs.get("text", "") if _sent128 else ""
    _cbs128w = _markup_cbs(_sent128[0].kwargs.get("reply_markup")) if _sent128 else []
    with SessionLocal() as _db128c:
        _flag128 = _db128c.query(UserAccount.volume_warned_90).filter_by(id=_acc128_id).scalar()
    check("هشدار حجم: روی ۹۰٪ پیام با دکمه تمدید و خرید بسته رزرو می‌آید و علامت می‌خورد",
          len(_sent128) == 1 and "90٪" in _txt128w
          and f"renewacc:{_acc128_id}" in _cbs128w and f"resacc:{_acc128_id}" in _cbs128w
          and _flag128 is True)
    _bot128 = _AMock()
    _asyncio.run(_vrj128(_bot128))
    _sent128b = [c for c in _bot128.send_message.await_args_list
                 if c.kwargs.get("chat_id") == 8881281]
    check("هشدار حجم: در همان دوره دوباره ارسال نمی‌شود", len(_sent128b) == 0)

    # --- ب) تمدید، علامت هشدار را ریست می‌کند ---
    _o128b = orders.create_order(_u128_id, _p128_old.id, "wallet", server_id=server_id,
                                 account_id=_acc128_id, idempotency_key="v128-renew-reset-warn")
    orders.mark_paid(_o128b.id)
    _r128b = provisioning.provision_order(_o128b.id)
    with SessionLocal() as _db128d:
        _flag128b = _db128d.query(UserAccount.volume_warned_90).filter_by(id=_acc128_id).scalar()
    check("تمدید اکانت: علامت هشدار ۹۰٪ ریست و مصرف صفر می‌شود",
          _flag128b is False and _r128b.get("usage_zeroed"))

    # --- ج) ثبت بسته رزرو با سفارش (پروویژنینگ): اکانت فعلی دست نمی‌خورد ---
    _renew128_calls.clear()
    _o128c = orders.create_order(_u128_id, _p128_res.id, "wallet", server_id=server_id,
                                 account_id=_acc128_id, idempotency_key="v128-reserve-attach")
    orders.mark_paid(_o128c.id)
    with SessionLocal() as _db128e:
        _o128c_db = _db128e.get(Order, _o128c.id)
        _snap128 = dict(_o128c_db.commission_snapshot or {})
        _snap128["reserve_account_id"] = _acc128_id
        _o128c_db.commission_snapshot = _snap128
        _db128e.commit()
    _r128c = provisioning.provision_order(_o128c.id)
    with SessionLocal() as _db128f:
        _acc128c = _db128f.get(UserAccount, _acc128_id)
    check("خرید بسته رزرو: روی اکانت ثبت شد و بسته فعلی/مصرف/سرور دست نخورد",
          _acc128c.reserve_product_id == _p128_res.id
          and _acc128c.reserve_duration_days == 45
          and _acc128c.reserve_volume_bytes == 5 * 1024 ** 3
          and _acc128c.product_id == _p128_old.id
          and _renew128_calls == [])

    # --- د) فعال‌سازی خودکار با پرشدن حجم ---
    with SessionLocal() as _db128g:
        _a128d = _db128g.get(UserAccount, _acc128_id)
        _a128d.volume_limit_bytes = 1000; _a128d.volume_used_bytes = 1000
        _a128d.download_used_bytes = 1000; _a128d.upload_used_bytes = 0
        _a128d.volume_warned_90 = True
        _db128g.commit()
    _renew128_calls.clear(); _ensure128_calls.clear()
    _bot128 = _AMock()
    _asyncio.run(_vrj128(_bot128))
    with SessionLocal() as _db128h:
        _acc128d = _db128h.get(UserAccount, _acc128_id)
    _exp128d = _acc128d.expires_at
    if _exp128d is not None and _exp128d.tzinfo is None:
        _exp128d = _exp128d.replace(tzinfo=_dt126.timezone.utc)
    _sent128d = [c.kwargs.get("text", "") for c in _bot128.send_message.await_args_list
                 if c.kwargs.get("chat_id") == 8881281]
    check("فعال‌سازی خودکار رزرو با پرشدن حجم: محصول رزرو جایگزین، مصرف صفر، انقضا از الان",
          _acc128d.product_id == _p128_res.id
          and _acc128d.volume_limit_bytes == 5 * 1024 ** 3
          and _acc128d.volume_used_bytes == 0
          and _acc128d.reserve_product_id is None
          and _acc128d.volume_warned_90 is False
          and _acc128d.status == "active"
          and 44 <= (_exp128d - _dt126.datetime.now(_dt126.timezone.utc)).days <= 45)
    check("فعال‌سازی خودکار رزرو: روی سرور با پروفایل بسته رزرو و همان رمز بازسازی شد و به کاربر خبر رفت",
          _renew128_calls[-1] == (server_id, "warn128acc", "prof128-Prod128Reserve", 3, "Warn128pw")
          and any("بسته رزرو" in t and "Prod128Reserve" in t for t in _sent128d))

    # --- هـ) فعال‌سازی خودکار با انقضای زمانی + عدم فعال‌سازی برای اکانت معلق ---
    with SessionLocal() as _db128i:
        _u128e = User(telegram_id=8881282, first_name="Exp128", status="active")
        _db128i.add(_u128e); _db128i.flush()
        _acc128e = UserAccount(
            user_id=_u128e.id, username="exp128acc",
            password_encrypted=encrypt("Exp128pw"), server_id=server_id,
            product_id=_p128_old.id, status="active", expires_at=_past126,
            volume_limit_bytes=1024 ** 3, volume_used_bytes=10,
            reserve_product_id=_p128_res.id, reserve_duration_days=45,
            reserve_volume_bytes=5 * 1024 ** 3)
        _acc128f = UserAccount(
            user_id=_u128e.id, username="susp128acc",
            password_encrypted=encrypt("Susp128pw"), server_id=server_id,
            product_id=_p128_old.id, status="suspended", expires_at=_past126,
            volume_limit_bytes=1000, volume_used_bytes=1000,
            reserve_product_id=_p128_res.id, reserve_duration_days=45,
            reserve_volume_bytes=5 * 1024 ** 3)
        _db128i.add(_acc128e); _db128i.add(_acc128f); _db128i.commit()
        _acc128e_id, _acc128f_id = _acc128e.id, _acc128f.id
    _renew128_calls.clear()
    _bot128 = _AMock()
    _asyncio.run(_vrj128(_bot128))
    with SessionLocal() as _db128j:
        _acc128e_after = _db128j.get(UserAccount, _acc128e_id)
        _acc128f_after = _db128j.get(UserAccount, _acc128f_id)
    check("فعال‌سازی خودکار رزرو با انقضای زمان انجام شد ولی برای اکانت معلق نه",
          _acc128e_after.product_id == _p128_res.id and _acc128e_after.status == "active"
          and _acc128f_after.product_id == _p128_old.id
          and _acc128f_after.reserve_product_id == _p128_res.id
          and all(c[1] != "susp128acc" for c in _renew128_calls))

    # --- و) رمز ناشناخته و غیرقابل خواندن: فعال‌سازی انجام نمی‌شود (رمز عوض نمی‌شود) ---
    with SessionLocal() as _db128k:
        _u128g = User(telegram_id=8881283, first_name="NoPw128", status="active")
        _db128k.add(_u128g); _db128k.flush()
        _acc128g = UserAccount(
            user_id=_u128g.id, username="nopw128acc", password_encrypted="",
            server_id=server_id, product_id=_p128_res.id, status="active",
            expires_at=_future126, volume_limit_bytes=1000, volume_used_bytes=1000,
            reserve_product_id=_p128_old.id, reserve_duration_days=30,
            reserve_volume_bytes=1024 ** 3)
        _db128k.add(_acc128g); _db128k.commit()
        _acc128g_id = _acc128g.id
    _renew128_calls.clear()
    _bot128 = _AMock()
    _asyncio.run(_vrj128(_bot128))
    with SessionLocal() as _db128l:
        _acc128g_after = _db128l.get(UserAccount, _acc128g_id)
    check("رزرو با رمز ناشناخته: فعال‌سازی به تعویق افتاد، رمز تازه ساخته نشد و رزرو سر جایش ماند",
          _acc128g_after.reserve_product_id == _p128_old.id
          and _acc128g_after.product_id == _p128_res.id
          and not _acc128g_after.password_encrypted
          and _renew128_calls == [])

    # --- ز) خرید رزرو از داخل ربات (دکمه اکانت → انتخاب محصول → پرداخت کیف پول) ---
    with SessionLocal() as _db128m:
        _u128h = User(telegram_id=8881284, first_name="BuyRes128", status="active")
        _db128m.add(_u128h); _db128m.flush()
        _acc128h = UserAccount(
            user_id=_u128h.id, username="buyres128acc",
            password_encrypted=encrypt("BuyRes128pw"), server_id=server_id,
            product_id=_p128_old.id, status="active", expires_at=_future126,
            volume_limit_bytes=1024 ** 3, volume_used_bytes=123)
        _db128m.add(_acc128h); _db128m.commit()
        _u128h_id, _acc128h_id = _u128h.id, _acc128h.id
    wallet.credit(_u128h_id, 10_000_000, "gift", note="تست رزرو 128")
    _ctx128 = _NS(user_data={}, bot=_AMock())
    _d128 = f"resacc:{_acc128h_id}"
    _upd128, _q128 = _fake_cb(_d128, tg=8881284)
    _asyncio.run(_usr_h.handle_callback(_upd128, _ctx128, _d128, 8881284))
    _args128, _kwargs128 = _q128.edit_message_text.call_args
    _mk128 = _kwargs128.get("reply_markup") or (_args128[1] if len(_args128) > 1 else None)
    _cbs128 = _markup_cbs(_mk128) if _mk128 else []
    _d128b = f"reserveprod:{_p128_res.id}"
    _upd128b, _q128b = _fake_cb(_d128b, tg=8881284)
    _asyncio.run(_usr_h.handle_callback(_upd128b, _ctx128, _d128b, 8881284))
    _d128c = "pay_wallet"
    _upd128c, _q128c = _fake_cb(_d128c, tg=8881284)
    _asyncio.run(_usr_h.handle_callback(_upd128c, _ctx128, _d128c, 8881284))
    _txt128c = str(_q128c.edit_message_text.call_args.args[0])
    with SessionLocal() as _db128n:
        _acc128h_after = _db128n.get(UserAccount, _acc128h_id)
    check("خرید رزرو از ربات: با پرداخت کیف پول روی همان اکانت ثبت شد و پیام «بسته رزرو ثبت شد» آمد",
          f"reserveprod:{_p128_res.id}" in _cbs128
          and "بسته رزرو ثبت شد" in _txt128c
          and _acc128h_after.reserve_product_id == _p128_res.id
          and _acc128h_after.product_id == _p128_old.id)

    # --- ح) صفحه اکانت: نمایش رزرو + فعال‌سازی دستی از ربات ---
    _upd128d, _q128d = _fake_cb(f"acc:{_acc128h_id}", tg=8881284)
    _asyncio.run(_usr_h.handle_callback(
        _upd128d, _NS(user_data={}, bot=_AMock()), f"acc:{_acc128h_id}", 8881284))
    _txt128d = str(_q128d.edit_message_text.call_args.args[0])
    _cbs128d = _markup_cbs(_q128d.edit_message_text.call_args.kwargs["reply_markup"])
    _d128e = f"resact:{_acc128h_id}"
    _upd128e, _q128e = _fake_cb(_d128e, tg=8881284)
    _asyncio.run(_usr_h.handle_callback(
        _upd128e, _NS(user_data={}, bot=_AMock()), _d128e, 8881284))
    _txt128e = str(_q128e.edit_message_text.call_args.args[0])
    _renew128_calls.clear()
    _d128f = f"resactok:{_acc128h_id}"
    _upd128f, _q128f = _fake_cb(_d128f, tg=8881284)
    _asyncio.run(_usr_h.handle_callback(
        _upd128f, _NS(user_data={}, bot=_AMock()), _d128f, 8881284))
    _txt128f = str(_q128f.edit_message_text.call_args.args[0])
    with SessionLocal() as _db128o:
        _acc128h_after2 = _db128o.get(UserAccount, _acc128h_id)
    check("صفحه اکانت: بسته رزرو و دکمه فعال‌سازی دستی نشان داده می‌شود و با تأیید همان لحظه فعال می‌شود",
          "Prod128Reserve" in _txt128d and f"resact:{_acc128h_id}" in _cbs128d
          and "Prod128Reserve" in _txt128e
          and "بسته رزرو فعال شد" in _txt128f
          and _acc128h_after2.product_id == _p128_res.id
          and _acc128h_after2.reserve_product_id is None
          and _renew128_calls[-1] == (server_id, "buyres128acc", "prof128-Prod128Reserve", 3, "BuyRes128pw"))
finally:
    um.renew_user = _orig_renew128  # type: ignore
    um.ensure_profile_and_limitation = _orig_ensure128  # type: ignore
    um.get_user_password = _orig_getpw128  # type: ignore



print("== نمایش بسته رزرو همه‌جا: کاربر و مدیر (نسخه 1.3.129) ==")
_p129_old = admin_service.create_product({
    "name": "Prod129Old", "price": 100000, "duration_days": 30,
    "volume_bytes": 1024 ** 3})
_p129_res = admin_service.create_product({
    "name": "Prod129Reserve", "price": 150000, "duration_days": 60,
    "volume_bytes": 2 * 1024 ** 3})
with SessionLocal() as _db129:
    _u129a = User(telegram_id=8881291, first_name="ResA129", username="res129a",
                  status="active", support_admin_id=_akbar_id)
    _u129b = User(telegram_id=8881292, first_name="ResB129", username="res129b",
                  status="active")
    _db129.add(_u129a); _db129.add(_u129b); _db129.flush()
    _acc129a = UserAccount(
        user_id=_u129a.id, username="res129accA",
        password_encrypted=encrypt("Pw129a"), server_id=server_id,
        product_id=_p129_old.id, status="active", expires_at=_future126,
        volume_limit_bytes=1024 ** 3, volume_used_bytes=10,
        reserve_product_id=_p129_res.id, reserve_duration_days=60,
        reserve_volume_bytes=2 * 1024 ** 3)
    _acc129b = UserAccount(
        user_id=_u129b.id, username="res129accB",
        password_encrypted=encrypt("Pw129b"), server_id=server_id,
        product_id=_p129_old.id, status="active", expires_at=_future126,
        volume_limit_bytes=1024 ** 3, volume_used_bytes=10,
        reserve_product_id=_p129_res.id, reserve_duration_days=60,
        reserve_volume_bytes=2 * 1024 ** 3)
    _acc129c = UserAccount(
        user_id=_u129b.id, username="res129accC",
        password_encrypted=encrypt("Pw129c"), server_id=server_id,
        product_id=_p129_old.id, status="active", expires_at=_future126,
        volume_limit_bytes=1024 ** 3, volume_used_bytes=10)
    _db129.add(_acc129a); _db129.add(_acc129b); _db129.add(_acc129c)
    _db129.commit()
    _u129a_id, _u129b_id = _u129a.id, _u129b.id
    _acc129a_id, _acc129b_id, _acc129c_id = _acc129a.id, _acc129b.id, _acc129c.id

def _btn_labels129(_q):
    _mk = _q.edit_message_text.call_args.kwargs.get("reply_markup")
    return [b.text for _r in _mk.inline_keyboard for b in _r] if _mk else []

# ۱) لیست اکانت‌های کاربر: نشان 📦رزرو فقط کنار اکانت دارای رزرو
_upd129, _q129 = _fake_cb("accounts", tg=8881292)
_asyncio.run(_usr_h.handle_callback(_upd129, _NS(user_data={}, bot=_AMock()), "accounts", 8881292))
_labels129 = _btn_labels129(_q129)
check("لیست «اکانت‌های من»: کنار اکانت دارای بسته رزرو نشان 📦رزرو هست و کنار بقیه نیست",
      any("res129accB" in t and "📦رزرو" in t for t in _labels129)
      and any("res129accC" in t and "📦رزرو" not in t for t in _labels129))

# ۲) جزئیات اکانت کاربر: نام + مدت + حجم رزرو
_upd129d, _q129d = _fake_cb(f"acc:{_acc129a_id}", tg=8881291)
_asyncio.run(_usr_h.handle_callback(
    _upd129d, _NS(user_data={}, bot=_AMock()), f"acc:{_acc129a_id}", 8881291))
_txt129d = str(_q129d.edit_message_text.call_args.args[0])
check("جزئیات اکانت کاربر: خط بسته رزرو با نام محصول، مدت و حجم نشان داده می‌شود",
      "بسته رزرو: Prod129Reserve" in _txt129d and "2 ماهه" in _txt129d and "2.0 GB" in _txt129d)

# ۳) صفحه اکانت در پنل مدیریت: خط رزرو
_upd129a2, _q129a2 = _fake_cb(f"adm:acc:{_acc129a_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd129a2, _NS(user_data={}, bot=_AMock()), f"adm:acc:{_acc129a_id}", 111))
_txt129a2 = str(_q129a2.edit_message_text.call_args.args[0])
check("صفحه اکانت مدیر: بسته رزرو با نام محصول نمایش داده می‌شود",
      "بسته رزرو" in _txt129a2 and "Prod129Reserve" in _txt129a2)

# ۴) کارت کاربر مدیر: نشان رزرو در خط اکانت
_upd129u, _q129u = _fake_cb(f"adm:user:{_u129a_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd129u, _NS(user_data={}, bot=_AMock()), f"adm:user:{_u129a_id}", 111))
_txt129u = str(_q129u.edit_message_text.call_args.args[0])
check("کارت کاربر در پنل مدیریت: کنار اکانت دارای رزرو نشان 📦رزرو هست",
      "res129accA" in _txt129u and "📦رزرو" in _txt129u)

# ۵) صفحه اختصاصی «بسته‌های رزرو»: مدیر اصلی همه، مدیر میانی فقط مال خودش
_upd129r, _q129r = _fake_cb("adm_reserves", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd129r, _NS(user_data={}, bot=_AMock()), "adm_reserves", 111))
_txt129r = str(_q129r.edit_message_text.call_args.args[0])
_upd129r2, _q129r2 = _fake_cb("adm_reserves", tg=2001)
_asyncio.run(_adm_h.handle_callback(
    _upd129r2, _NS(user_data={}, bot=_AMock()), "adm_reserves", 2001))
_txt129r2 = str(_q129r2.edit_message_text.call_args.args[0])
check("صفحه «بسته‌های رزرو» مدیر: مدیر اصلی همه رزروها را می‌بیند، میانی فقط کاربران خودش را",
      "res129accA" in _txt129r and "res129accB" in _txt129r and "Prod129Reserve" in _txt129r
      and "res129accA" in _txt129r2 and "res129accB" not in _txt129r2)

# ۶) دکمه صفحه رزروها در خانه پنل مدیریت
_home129_txt, _home129_mk = _adm_h._admin_home_content(111)
_home129_labels = [b.text for _r in _home129_mk.inline_keyboard for b in _r]
check("خانه پنل مدیریت: دکمه «📦 بسته‌های رزرو» هست",
      any("بسته‌های رزرو" in t for t in _home129_labels))

# ۷) فهرست میکروتیک: فلگ has_reserve از پروویژنینگ + نشان در نمای «همه سرورها»
_orig_fetch129 = _prov_exp.um.fetch_existing_users
_orig_vol129 = _prov_exp.um.get_all_volume_limits
_orig_exp129 = _prov_exp.um.get_all_expiries
_orig_starts129 = _prov_exp.um.get_all_starts
_prov_exp.um.fetch_existing_users = lambda _sid: (
    [{"source": "user-manager", "username": "res129accA", "disabled": False, "shared_users": 1},
     {"source": "user-manager", "username": "res129accC", "disabled": False, "shared_users": 1}], [])
_prov_exp.um.get_all_volume_limits = lambda _sid: {}
_prov_exp.um.get_all_expiries = lambda _sid: {}
_prov_exp.um.get_all_starts = lambda _sid: {}
try:
    _d129 = _prov_exp.list_mikrotik_users_for_admin(server_id, live=True)  # ایمپورت سینک روزانه شبیه‌سازی شود (نسخه 1.3.179)
finally:
    _prov_exp.um.fetch_existing_users = _orig_fetch129
    _prov_exp.um.get_all_volume_limits = _orig_vol129
    _prov_exp.um.get_all_expiries = _orig_exp129
    _prov_exp.um.get_all_starts = _orig_starts129
_items129 = {i["username"]: i for i in _d129["items"]}
check("فهرست میکروتیک (پروویژنینگ): اکانت دارای رزرو has_reserve و نام محصول رزرو دارد",
      _items129["res129accA"].get("has_reserve") is True
      and _items129["res129accA"].get("reserve_product_name") == "Prod129Reserve"
      and _items129["res129accC"].get("has_reserve") is False)
_orig_lmfa129 = _adm_h.list_mikrotik_users_for_admin
_adm_h.list_mikrotik_users_for_admin = lambda _sid: {  # type: ignore
    "items": [{"username": "res129accA", "in_bot": True, "bot_account_id": _acc129a_id,
               "disabled": False, "shared_users": 1, "sources": ["user-manager"],
               "expiry_category": "valid", "um_states": [], "um_profiles": [],
               "owner_telegram_id": 8881291, "has_reserve": True,
               "reserve_product_name": "Prod129Reserve"}],
    "errors": [], "server_name": "Srv129"}
try:
    _upd129m, _q129m = _fake_cb("adm:allusersmkt", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd129m, _NS(user_data={}, bot=_AMock()), "adm:allusersmkt", 111))
    _txt129m = str(_q129m.edit_message_text.call_args.args[0])
finally:
    _adm_h.list_mikrotik_users_for_admin = _orig_lmfa129  # type: ignore
check("نمای «همه کاربران میکروتیک»: کنار کاربر دارای رزرو نشان 📦رزرو در متن فهرست هست",
      "res129accA" in _txt129m and "📦رزرو" in _txt129m)

print("== حذف دو پاراگراف «پرداخت و کیف پول» و «اصل معماری» از بالای README (نسخه 1.3.130) ==")
with open(os.path.join(os.path.dirname(__file__), "..", "README.md"), encoding="utf-8") as _f130:
    _readme130 = _f130.read()
check("README: دو پاراگراف «پرداخت و کیف پول» و «اصل معماری» حذف شده‌اند و بعد از معرفی مستقیم نصب می‌آید",
      "**پرداخت و کیف پول:**" not in _readme130
      and "**اصل معماری:**" not in _readme130
      and "دیتابیس منبع حقیقت تجاری" not in _readme130
      and _readme130.index("## ۱) نصب و اجرا") > _readme130.index("زمان‌بند انقضا/مصرف/بکاپ/یادآوری."))


print("== نمایش و ورودی مبالغ به تومان + قیمت تومان روی دکمه محصول (نسخه 1.3.131) ==")
check("تومان: تبدیل ریال به تومان و نام قدیمی rial",
      _common.toman(150000) == "15,000 تومان"
      and _common.toman(12345) == "1,234.5 تومان"
      and _common.rial(150000) == "15,000 تومان")
from app.bot.keyboards import product_list as _product_list131
check("دکمه‌های محصول: قیمت تومان روی دکمه خرید هست",
      "12,300 تومان" in _product_list131([_p125]).inline_keyboard[0][0].text)
check("ورودی تومان ذخیره ریال می‌شود: تغییر دسته‌جمعی قیمت",
      admin_service.parse_price_delta("10000") == 100000
      and admin_service.parse_price_delta("-5000") == -50000)
check("کارت‌به‌کارت: مبلغ راهنما به تومان نمایش داده می‌شود",
      "15,000 تومان" in _common.card_payment_lines(150000))


print("== ایجاد بسته رزرو از پنل مدیریت کنار تمدید/فعال‌سازی (نسخه 1.3.132) ==")
_rp132 = admin_service.create_product({"name": "Reserve132Prod", "price": 500000,
                                       "duration_days": 30, "volume_bytes": 2 * 1024**3})
_future132 = _dt125.datetime.now(_dt125.timezone.utc) + _dt125.timedelta(days=15)
with SessionLocal() as _db132:
    _u132 = User(telegram_id=8881321, first_name="Res132", status="active")
    _db132.add(_u132); _db132.flush()
    _a132 = UserAccount(user_id=_u132.id, username="res132acc", password_encrypted="",
                        server_id=server_id, product_id=None, status="active",
                        concurrent_limit=3, expires_at=_future132)
    _db132.add(_a132); _db132.commit()
    _acc132_id, _acc132_pid = _a132.id, _rp132.id
_upd132d, _q132d = _fake_cb(f"adm:acc:{_acc132_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd132d, _NS(user_data={}, bot=_AMock()), f"adm:acc:{_acc132_id}", 111))
check("صفحه اکانت مدیر اصلی: دکمه ایجاد بسته رزرو کنار کنترل‌های اکانت هست",
      f"adm:accnewreserve:{_acc132_id}" in _markup_cbs(
          _q132d.edit_message_text.call_args.kwargs["reply_markup"]))
_upd132p, _q132p = _fake_cb(f"adm:accnewreserve:{_acc132_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd132p, _NS(user_data={}, bot=_AMock()), f"adm:accnewreserve:{_acc132_id}", 111))
_btntxt132p = [b.text for _r132p in _q132p.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in _r132p]
check("انتخاب محصول رزرو: محصولات فعال با دکمه انتخاب نشان داده می‌شوند",
      any("Reserve132Prod" in _t for _t in _btntxt132p)
      and f"adm:accnewreserveprod:{_acc132_id}:{_acc132_pid}" in _markup_cbs(
          _q132p.edit_message_text.call_args.kwargs["reply_markup"]))
_upd132c, _q132c = _fake_cb(f"adm:accnewreserveprod:{_acc132_id}:{_acc132_pid}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd132c, _NS(user_data={}, bot=_AMock()),
    f"adm:accnewreserveprod:{_acc132_id}:{_acc132_pid}", 111))
check("تأیید ایجاد رزرو: صفحه تأیید با دکمه اجرا نشان داده می‌شود",
      "Reserve132Prod" in str(_q132c.edit_message_text.call_args.args[0])
      and f"adm:accnewreserveadd:{_acc132_id}:{_acc132_pid}" in _markup_cbs(
          _q132c.edit_message_text.call_args.kwargs["reply_markup"]))
_upd132a, _q132a = _fake_cb(f"adm:accnewreserveadd:{_acc132_id}:{_acc132_pid}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd132a, _NS(user_data={}, bot=_AMock()),
    f"adm:accnewreserveadd:{_acc132_id}:{_acc132_pid}", 111))
with SessionLocal() as _db132b:
    _acc132_now = _db132b.get(UserAccount, _acc132_id)
    _res132_ok = (_acc132_now.reserve_product_id == _acc132_pid
                  and _acc132_now.reserve_duration_days == 30
                  and _acc132_now.reserve_volume_bytes == 2 * 1024**3)
check("اجرای ایجاد رزرو: بسته روی اکانت ثبت می‌شود و پیام موفقیت برمی‌گردد",
      _res132_ok and "بسته رزرو" in str(_q132a.edit_message_text.call_args.args[0]))
_upd132b, _q132b = _fake_cb(f"adm:accnewreserveadd:{_acc132_id}:{_acc132_pid}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd132b, _NS(user_data={}, bot=_AMock()),
    f"adm:accnewreserveadd:{_acc132_id}:{_acc132_pid}", 111))
with SessionLocal() as _db132c:
    _acc132_still = _db132c.get(UserAccount, _acc132_id)
check("ایجاد رزرو دوم روی همان اکانت رد می‌شود و رزرو قبلی دست‌نخورده می‌ماند",
      "همین حالا بسته رزرو دارد" in str(_q132b.edit_message_text.call_args.args[0])
      and _acc132_still.reserve_product_id == _acc132_pid)


print("== دکمه‌های جستجوی کاربران ربات و میکروتیک در بخش کاربران (نسخه 1.3.133) ==")
_upd133h, _q133h = _fake_cb("adm:userssplit", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd133h, _NS(user_data={}, bot=_AMock()), "adm:userssplit", 111))
check("بخش کاربران: هیچ دکمه جستجویی در هاب نیست؛ جستجوها داخل فهرست‌ها هستند",
      "adm:usersearch" not in _markup_cbs(
          _q133h.edit_message_text.call_args.kwargs["reply_markup"])
      and "adm:allmktsearch" not in _markup_cbs(
          _q133h.edit_message_text.call_args.kwargs["reply_markup"]))
_ctx133b = _NS(user_data={}, bot=_AMock())
_upd133b, _q133b = _fake_cb("adm:usersearch", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd133b, _ctx133b, "adm:usersearch", 111))
check("جستجوی کاربر ربات از بخش کاربران: حالت دریافت عبارت فعال می‌شود",
      (_ctx133b.user_data.get("state") or {}).get("kind") == "adm_search_user")
_ctx133m = _NS(user_data={}, bot=_AMock())
_upd133m, _q133m = _fake_cb("adm:allmktsearch", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd133m, _ctx133m, "adm:allmktsearch", 111))
check("جستجوی کاربر میکروتیک از بخش کاربران: حالت دریافت عبارت فعال می‌شود",
      (_ctx133m.user_data.get("state") or {}).get("kind") == "adm_allmkt_search")


print("== جستجوی میکروتیک فقط داخل سرور انتخاب‌شده (نسخه 1.3.134) ==")
_upd134s, _q134s = _fake_cb(f"adm:mktlist:{server_id}:1:all", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd134s, _NS(user_data={}, bot=_AMock()), f"adm:mktlist:{server_id}:1:all", 111))
_btntxt134s = [b.text for _r134s in _q134s.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in _r134s]
check("فهرست کاربران یک سرور: دکمه اختصاصی جستجو در همین سرور هست",
      f"adm:mktsearch:{server_id}" in _markup_cbs(
          _q134s.edit_message_text.call_args.kwargs["reply_markup"])
      and any("جستجوی کاربر در این سرور" in _t for _t in _btntxt134s))
_ctx134 = _NS(user_data={}, bot=_AMock())
_upd134, _q134 = _fake_cb(f"adm:mktsearch:{server_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd134, _ctx134, f"adm:mktsearch:{server_id}", 111))
check("جستجوی داخل سرور: حالت دریافت عبارت با همان شماره سرور فعال می‌شود",
      (_ctx134.user_data.get("state") or {}).get("kind") == "adm_mkt_search"
      and (_ctx134.user_data.get("state") or {}).get("sid") == server_id)


print("== جستجوی کاربران ربات داخل فهرست کاربران ربات (نسخه 1.3.135) ==")
_upd135u, _q135u = _fake_cb("adm:users", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd135u, _NS(user_data={}, bot=_AMock()), "adm:users", 111))
check("فهرست کاربران ربات: دکمه جستجو داخل همین فهرست هست",
      "adm:usersearch" in _markup_cbs(
          _q135u.edit_message_text.call_args.kwargs["reply_markup"]))


print("== ساخت کاربر جدید توسط مدیر با انتخاب محصول (نسخه 1.3.136) ==")
_np136 = admin_service.create_product({"name": "NewUser136Prod", "price": 750000,
                                       "duration_days": 30, "volume_bytes": 5 * 1024**3})
_upd136h, _q136h = _fake_cb("adm:userssplit", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd136h, _NS(user_data={}, bot=_AMock()), "adm:userssplit", 111))
check("بخش کاربران: دکمه ساخت کاربر جدید برای مدیر اصلی هست",
      "adm:newuser" in _markup_cbs(
          _q133h.edit_message_text.call_args.kwargs["reply_markup"])
      if False else "adm:newuser" in _markup_cbs(
          _q136h.edit_message_text.call_args.kwargs["reply_markup"]))
_ctx136 = _NS(user_data={}, bot=_AMock())
_upd136p, _q136p = _fake_cb("adm:newuser", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd136p, _ctx136, "adm:newuser", 111))
_btntxt136p = [b.text for _r136p in _q136p.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in _r136p]
check("ساخت کاربر جدید: انتخاب محصول با دکمه‌های محصولات فعال نشان داده می‌شود",
      f"adm:newuserprod:{_np136.id}" in _markup_cbs(
          _q136p.edit_message_text.call_args.kwargs["reply_markup"])
      and any("NewUser136Prod" in _t for _t in _btntxt136p))
_upd136s, _q136s = _fake_cb(f"adm:newuserprod:{_np136.id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd136s, _ctx136, f"adm:newuserprod:{_np136.id}", 111))
check("ساخت کاربر جدید: بعد از محصول، انتخاب سرور نشان داده می‌شود و در حالت ذخیره است",
      f"adm:newusersrv:{server_id}" in _markup_cbs(
          _q136s.edit_message_text.call_args.kwargs["reply_markup"])
      and (_ctx136.user_data.get("state") or {}).get("buf", {}).get("product_id") == _np136.id)
_upd136o, _q136o = _fake_cb(f"adm:newusersrv:{server_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd136o, _ctx136, f"adm:newusersrv:{server_id}", 111))
check("ساخت کاربر جدید: بعد از سرور، مالک (شناسه تلگرام یا -) پرسیده می‌شود",
      ((_ctx136.user_data.get("state") or {}).get("buf") or {}).get("server_id") == server_id
      and "شناسه" in str(_q136o.edit_message_text.call_args.args[0]))
_msg136 = _NS(effective_user=_NS(id=111),
              message=_NS(text="8881321", reply_text=_AMock()))
_asyncio.run(_adm_h.handle_text(_msg136, _ctx136, _ctx136.user_data["state"], "8881321"))
from sqlalchemy import select as _select136
with SessionLocal() as _db136:
    _owner136 = _db136.scalar(_select136(User).where(User.telegram_id == 8881321))
    _acc136 = _db136.scalar(_select136(UserAccount).where(
        UserAccount.user_id == _owner136.id,
        UserAccount.product_id == _np136.id))
check("ساخت کاربر جدید با مالک: اکانت روی سرور با همان محصول ساخته و به کاربر ربات وصل شد",
      _acc136 is not None and _acc136.server_id == server_id
      and _acc136.status == "active"
      and any("کاربر جدید ساخته شد" in str(c.args[0])
              for c in _msg136.message.reply_text.call_args_list))
_ctx136n = _NS(user_data={}, bot=_AMock())
_upd136n1, _q136n1 = _fake_cb(f"adm:newuserprod:{_np136.id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd136n1, _ctx136n, f"adm:newuserprod:{_np136.id}", 111))
_upd136n2, _q136n2 = _fake_cb(f"adm:newusersrv:{server_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd136n2, _ctx136n, f"adm:newusersrv:{server_id}", 111))
_msg136n = _NS(effective_user=_NS(id=111),
               message=_NS(text="-", reply_text=_AMock()))
_asyncio.run(_adm_h.handle_text(_msg136n, _ctx136n, _ctx136n.user_data["state"], "-"))
with SessionLocal() as _db136n:
    _acc136n = _db136n.scalar(_select136(UserAccount).where(
        UserAccount.product_id == _np136.id, UserAccount.user_id.is_(None)))
check("ساخت کاربر جدید بدون مالک: اکانت بدون مالک (قابل Claim) ساخته می‌شود",
      _acc136n is not None and _acc136n.server_id == server_id)


print("== همگام‌سازی خودکار محصولات از پروفایل‌های MikroTik (نسخه 1.3.137) ==")
check("پارس نام پروفایل UM: مدت و حجم از هر دو ترتیب اسم خوانده می‌شود",
      admin_service.parse_um_profile_name("30g-30d") == {"days": 30.0, "gb": 30.0, "unlimited": False}
      and admin_service.parse_um_profile_name("30d-10g")["gb"] == 10.0
      and admin_service.parse_um_profile_name("unlimited-5m")["unlimited"] is True)
check("فرمول قیمت پروفایل: هر گیگ ۵۰۰۰ + هر ماه ۳۰۰۰۰ تومان (پیش‌فرض)",
      admin_service.um_profile_price_toman(30, 30 * 1024**3) == 180000
      and admin_service.um_profile_price_toman(60, 10 * 1024**3) == 110000
      and admin_service.um_profile_price_toman(45, 20 * 1024**3) == 160000)
admin_service.create_product({"name": "Sync137Existing", "price": 999000,
                              "duration_days": 60, "um_profile_name": "60d-60g",
                              "server_ids": [server_id]})
_fake_prof137 = [
    {"name": "30d-30g", "validity": "30d", "validity_seconds": 30 * 86400,
     "starts_when": "first auth", "transfer_limit": 30 * 1024**3,
     "limitations": [{"name": "30d-30g", "transfer_limit": 30 * 1024**3,
                      "rate_rx": "7M", "rate_tx": "7M"}]},
    {"name": "60d-60g", "validity": "60d", "validity_seconds": 60 * 86400,
     "starts_when": "first auth", "transfer_limit": 60 * 1024**3,
     "limitations": [{"name": "60d-60g", "transfer_limit": 60 * 1024**3,
                      "rate_rx": "", "rate_tx": ""}]},
    {"name": "45d-20g", "validity": "45d", "validity_seconds": 45 * 86400,
     "starts_when": "first auth", "transfer_limit": 20 * 1024**3,
     "limitations": [{"name": "45d-20g", "transfer_limit": 20 * 1024**3,
                      "rate_rx": "", "rate_tx": ""}]},
]
_orig_prof137 = _adm_h.um.list_um_profiles_detailed
_adm_h.um.list_um_profiles_detailed = lambda sid: list(_fake_prof137)  # type: ignore
_rates_sync_calls = []
_orig_ensrates_sync = _adm_h.um.ensure_profile_rates
_adm_h.um.ensure_profile_rates = lambda _sid, _n, *a, **k: (_rates_sync_calls.append((_sid, _n)), {"profile": _n, "limitations": [_n], "changed": [_n]})[1]  # type: ignore
try:
    _prev137 = {i["name"]: i for i in admin_service.preview_um_profiles(server_id)}
    _upd137p, _q137p = _fake_cb("adm:prodsync", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd137p, _NS(user_data={}, bot=_AMock()), "adm:prodsync", 111))
    _upd137v, _q137v = _fake_cb(f"adm:prodsyncsrv:{server_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd137v, _NS(user_data={}, bot=_AMock()), f"adm:prodsyncsrv:{server_id}", 111))
    _upd137a, _q137a = _fake_cb(f"adm:prodsyncall:{server_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd137a, _NS(user_data={}, bot=_AMock()), f"adm:prodsyncall:{server_id}", 111))
    _prods137 = {p.name: p for p in admin_service.list_products()}
    _upd137a2, _q137a2 = _fake_cb(f"adm:prodsyncall:{server_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd137a2, _NS(user_data={}, bot=_AMock()), f"adm:prodsyncall:{server_id}", 111))
finally:
    _adm_h.um.list_um_profiles_detailed = _orig_prof137  # type: ignore
check("پیش‌نمایش همگام‌سازی: پروفایل موجود از جدید جدا و قیمت‌ها طبق فرمول است",
      _prev137["30d-30g"]["price_toman"] == 180000
      and _prev137["45d-20g"]["price_toman"] == 160000
      and _prev137["60d-60g"]["exists"] is True
      and _prev137["60d-60g"]["fix_needed"] is True
      and _prev137["60d-60g"]["current_price_rial"] == 999000
      and _prev137["30d-30g"]["exists"] is False
      and f"adm:prodsyncsrv:{server_id}" in _markup_cbs(
          _q137p.edit_message_text.call_args.kwargs["reply_markup"])
      and "180,000 تومان" in str(_q137v.edit_message_text.call_args.args[0])
      and "قیمت فعلی" in str(_q137v.edit_message_text.call_args.args[0]))
check("همگام‌سازی: محصولات جدید با پروفایل متصل و قیمت فرمول ساخته می‌شوند؛ موجود رد می‌شود",
      _prods137["1 ماه - 30 گیگ"].price == 1800000
      and _prods137["1 ماه - 30 گیگ"].um_profile_name == "30d-30g"
      and server_id in _prods137["1 ماه - 30 گیگ"].server_ids
      and _prods137["1 ماه و 15 روز - 20 گیگ"].price == 1600000
      and "محصول جدیدی ساخته نشد" in str(_q137a2.edit_message_text.call_args.args[0]))
check("اصلاح قیمت محصول موجود: قیمت اشتباه محصول متصل به پروفایل با فرمول درست شد",
      _prods137["Sync137Existing"].price == 3600000
      and "قیمت‌های اصلاح‌شده" in str(_q137a.edit_message_text.call_args.args[0]))
_ctx137r = _NS(user_data={}, bot=_AMock())
_upd137r, _q137r = _fake_cb("adm:syncrategb", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd137r, _ctx137r, "adm:syncrategb", 111))
_msg137r = _NS(effective_user=_NS(id=111),
               message=_NS(text="7000", reply_text=_AMock()))
_asyncio.run(_adm_h.handle_text(_msg137r, _ctx137r, _ctx137r.user_data["state"], "7000"))
_rates137 = admin_service.um_profile_rates()
admin_service.set_um_profile_rates(per_gb_toman=5000)
check("تغییر نرخ از پنل: قیمت هر گیگ ذخیره می‌شود و فرمول با نرخ جدید حساب می‌کند",
      (_ctx137r.user_data.get("state") is None)
      and _rates137[0] == 7000
      and admin_service.um_profile_price_toman(30, 30 * 1024**3, per_gb_toman=7000) == 240000
      and any("7,000 تومان" in str(c.args[0])
              for c in _msg137r.message.reply_text.call_args_list))

print("== نام فارسی پروفایل همگام‌شده، حذف تکراری‌ها و قیمت روی دکمه محصول (نسخه 1.3.138) ==")
check("نام نمایشی پروفایل UM: 30g-30d به «1 ماه - 30 گیگ» تبدیل می‌شود",
      admin_service.um_profile_display_name(30, 30 * 1024**3) == "1 ماه - 30 گیگ"
      and admin_service.um_profile_display_name(30, 0, parsed={"unlimited": True}) == "1 ماه - نامحدود"
      and admin_service.um_profile_display_name(1, 1 * 1024**3, validity_seconds=3600) == "1 ساعت - 1 گیگ"
      and admin_service._is_raw_um_name("30g-30d") is True
      and admin_service._is_raw_um_name("بسته اقتصادی") is False)
_dup138 = admin_service.create_product({
    "name": "30g-30d", "price": 1800000, "duration_days": 30,
    "volume_bytes": 30 * 1024**3, "um_profile_name": "30g-30d",
    "server_ids": [server_id]})
_raw138 = admin_service.create_product({
    "name": "90d-30g", "price": 111000, "duration_days": 90,
    "volume_bytes": 30 * 1024**3, "um_profile_name": "90d-30g",
    "server_ids": [server_id]})
_only138 = admin_service.create_product({
    "name": "7d-5g", "price": 550000, "duration_days": 7,
    "volume_bytes": 5 * 1024**3, "um_profile_name": "7d-5g",
    "server_ids": [server_id]})
_only138_id = _only138.id
_fake_prof138 = [
    {"name": "30g-30d", "validity": "30d", "validity_seconds": 30 * 86400,
     "starts_when": "first auth", "transfer_limit": 30 * 1024**3,
     "limitations": [{"name": "30g-30d", "transfer_limit": 30 * 1024**3,
                      "rate_rx": "7M", "rate_tx": "7M"}]},
    {"name": "30d-30g", "validity": "30d", "validity_seconds": 30 * 86400,
     "starts_when": "first auth", "transfer_limit": 32319628902,
     "limitations": [{"name": "30d-30g", "transfer_limit": 32319628902,
                      "rate_rx": "7M", "rate_tx": "7M"}]},
    {"name": "1hour-1g", "validity": "1h", "validity_seconds": 3600,
     "starts_when": "first auth", "transfer_limit": 1 * 1024**3,
     "limitations": [{"name": "1hour-1g", "transfer_limit": 1 * 1024**3,
                      "rate_rx": "", "rate_tx": ""}]},
    {"name": "90d-30g", "validity": "90d", "validity_seconds": 90 * 86400,
     "starts_when": "first auth", "transfer_limit": 30 * 1024**3,
     "limitations": [{"name": "90d-30g", "transfer_limit": 30 * 1024**3,
                      "rate_rx": "", "rate_tx": ""}]},
    {"name": "7d-5g", "validity": "7d", "validity_seconds": 7 * 86400,
     "starts_when": "first auth", "transfer_limit": 5 * 1024**3,
     "limitations": [{"name": "7d-5g", "transfer_limit": 5 * 1024**3,
                      "rate_rx": "", "rate_tx": ""}]},
]
_orig_prof138 = _adm_h.um.list_um_profiles_detailed
_adm_h.um.list_um_profiles_detailed = lambda sid: list(_fake_prof138)  # type: ignore
try:
    _prev138 = {i["display_name"]: i for i in admin_service.preview_um_profiles(server_id)}
    _upd138v, _q138v = _fake_cb(f"adm:prodsyncsrv:{server_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd138v, _NS(user_data={}, bot=_AMock()), f"adm:prodsyncsrv:{server_id}", 111))
    _txt138v = str(_q138v.edit_message_text.call_args.args[0])
    _upd138a, _q138a = _fake_cb(f"adm:prodsyncall:{server_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd138a, _NS(user_data={}, bot=_AMock()), f"adm:prodsyncall:{server_id}", 111))
    _txt138a = str(_q138a.edit_message_text.call_args.args[0])
finally:
    _adm_h.um.list_um_profiles_detailed = _orig_prof138  # type: ignore
_kept138 = [p for p in admin_service.list_products()
            if p.um_profile_name in ("30d-30g", "30g-30d")]
_raw138_after = admin_service.get_product(_raw138.id)
_btn138 = _product_list131(_kept138).inline_keyboard[0][0].text if _kept138 else ""
check("پیش‌نمایش همگام‌سازی: پروفایل‌های تکراری معنایی یکی می‌شوند و محصول تکراری مشخص است",
      _prev138["1 ماه - 30 گیگ"]["duplicate_profiles"] != []
      and _prev138["1 ماه - 30 گیگ"]["exists"] is True
      and any(d["name"] == "30g-30d" for d in _prev138["1 ماه - 30 گیگ"]["duplicate_products"])
      and _prev138["1 ساعت - 1 گیگ"]["price_toman"] == 35000
      and _prev138["3 ماه - 30 گیگ"]["rename_needed"] is True
      and _prev138["3 ماه - 30 گیگ"]["fix_needed"] is True
      and _prev138["7 روز - 5 گیگ"]["rename_needed"] is True
      and _prev138["7 روز - 5 گیگ"]["fix_needed"] is False
      and _txt138v.count("1 ماه - 30 گیگ") == 1
      and "محصول تکراری حذف می‌شود" in _txt138v
      and any("حذف تکراری‌ها" in b.text
              for row in _q138v.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
              for b in row))
check("همگام‌سازی 1.3.138: تکراری حذف، اسم خام فارسی و قیمت محصول اصلاح شد",
      len(_kept138) == 1
      and admin_service.get_product(_dup138.id) is None
      and _raw138_after is not None
      and _raw138_after.name == "3 ماه - 30 گیگ"
      and _raw138_after.price == 2400000
      and admin_service.get_product(_only138_id).name == "7 روز - 5 گیگ"
      and admin_service.get_product(_only138_id).price == 550000
      and "تکراری‌های حذف‌شده" in _txt138a
      and "نام‌های تبدیل‌شده" in _txt138a
      and "90d-30g" in _txt138a)
check("دکمه خرید محصول همگام‌شده: نام فارسی + قیمت تومان روی دکمه است",
      bool(_kept138)
      and "1 ماه - 30 گیگ" in _btn138
      and "180,000 تومان" in _btn138
      and _btn138.count("ماه") == 1 and "روز" not in _btn138)

print("== یکدست‌سازی فرمت نمایش همه محصولات (نسخه 1.3.139) ==")
check("نام یکدست محصول: گیگ-روز بی‌فاصله و برعکس هم به «1 ماه - 20 گیگ» تبدیل می‌شود",
      admin_service.canonical_product_name("20گیگ-30روز", 30, 20 * 1024**3) == "1 ماه - 20 گیگ"
      and admin_service.canonical_product_name("30 گیگ - 30 روز", 30, 30 * 1024**3) == "1 ماه - 30 گیگ"
      and admin_service.canonical_product_name("نامحدود - 3 روز", 3, 0) == "3 روز - نامحدود"
      and admin_service.canonical_product_name("1گیگ-1ساعت", 1, 1 * 1024**3) == "1 ساعت - 1 گیگ"
      and admin_service.canonical_product_name("۲۰گیگ-۳۰روز", 30, 20 * 1024**3) == "1 ماه - 20 گیگ"
      and admin_service.canonical_product_name("20گیگ-1ماه", 30, 20 * 1024**3) == "1 ماه - 20 گیگ"
      and admin_service.canonical_product_name("4 ماه - 30 گیگ", 120, 30 * 1024**3) == "4 ماه - 30 گیگ"
      and admin_service.canonical_product_name("بسته اقتصادی", 30, 0) is None
      and admin_service.canonical_product_name("بسته 30 روزه ویژه", 30, 0) is None)
_norm139a = admin_service.create_product({
    "name": "20گیگ-30روز", "price": 1300000, "duration_days": 30,
    "volume_bytes": 20 * 1024**3})
_norm139b = admin_service.create_product({
    "name": "بسته اقتصادی 139", "price": 1000, "duration_days": 30,
    "volume_bytes": 0})
_norm139c = admin_service.create_product({
    "name": "50گیگ-30روز", "price": 2800000, "duration_days": 30,
    "volume_bytes": 50 * 1024**3})
_res139 = admin_service.normalize_product_names()
_ren139 = {r["id"]: r for r in _res139["renamed"]}
check("یکدست‌سازی نام‌ها در DB: فرم‌های گیگ-روز اصلاح و اسم سفارشی دست‌نخورده می‌ماند",
      _norm139a.id in _ren139
      and admin_service.get_product(_norm139a.id).name == "1 ماه - 20 گیگ"
      and admin_service.get_product(_norm139b.id).name == "بسته اقتصادی 139"
      and admin_service.get_product(_norm139c.id).name == "1 ماه - 50 گیگ")
_btn139 = _product_list131([_norm139c]).inline_keyboard[0][0].text
check("دکمه خرید حتی قبل از یکدست‌سازی DB هم نام یکدست و قیمت نشان می‌دهد",
      "1 ماه - 50 گیگ" in _btn139 and "280,000 تومان" in _btn139)
_fake_prof139 = [
    {"name": "30d-40g", "validity": "30d", "validity_seconds": 30 * 86400,
     "starts_when": "first auth", "transfer_limit": 40 * 1024**3,
     "limitations": [{"name": "30d-40g", "transfer_limit": 40 * 1024**3,
                      "rate_rx": "", "rate_tx": ""}]},
]
_sync139 = admin_service.create_product({
    "name": "40گیگ-30روز", "price": 2300000, "duration_days": 30,
    "volume_bytes": 40 * 1024**3, "um_profile_name": "30d-40g",
    "server_ids": [server_id]})
_orig_prof139 = _adm_h.um.list_um_profiles_detailed
_adm_h.um.list_um_profiles_detailed = lambda sid: list(_fake_prof139)  # type: ignore
try:
    _prev139 = {i["name"]: i for i in admin_service.preview_um_profiles(server_id)}
    _res139s = admin_service.import_um_profiles(server_id)
finally:
    _adm_h.um.list_um_profiles_detailed = _orig_prof139  # type: ignore
check("همگام‌سازی: اسم فارسی گیگ-روز محصول وصل به پروفایل هم یکدست می‌شود",
      _prev139["30d-40g"]["rename_needed"] is True
      and admin_service.get_product(_sync139.id).name == "1 ماه - 40 گیگ"
      and any(r["from"] == "40گیگ-30روز" for r in _res139s["renamed"]))
_upd139p, _q139p = _fake_cb("adm:products", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd139p, _NS(user_data={}, bot=_AMock()), "adm:products", 111))
_norm139d = admin_service.create_product({
    "name": "10گیگ-30روز", "price": 800000, "duration_days": 30,
    "volume_bytes": 10 * 1024**3})
_upd139n, _q139n = _fake_cb("adm:prodnamesnorm", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd139n, _NS(user_data={}, bot=_AMock()), "adm:prodnamesnorm", 111))
_txt139n = str(_q139n.edit_message_text.call_args.args[0])
check("صفحه محصولات: دکمه یکدست‌سازی نام‌ها هست و با زدنش اسم‌ها در DB یکدست می‌شوند",
      "adm:prodnamesnorm" in _markup_cbs(
          _q139p.edit_message_text.call_args.kwargs["reply_markup"])
      and admin_service.get_product(_norm139d.id).name == "1 ماه - 10 گیگ"
      and "یکدست شد" in _txt139n
      and "adm:products" in _markup_cbs(
          _q139n.edit_message_text.call_args.kwargs["reply_markup"]))

print("== حذف زیر ۳۰ روز/نامحدود از محصولات کاربر، مرتب‌سازی خودکار و آپدیت قیمت با نرخ (نسخه 1.3.140) ==")
_v140_short = admin_service.create_product({
    "name": "Vis140Short", "price": 1000, "duration_days": 7,
    "volume_bytes": 5 * 1024**3})
_v140_unlimv = admin_service.create_product({
    "name": "Vis140UnlimVol", "price": 1000, "duration_days": 30,
    "volume_bytes": 0})
_v140_unlimt = admin_service.create_product({
    "name": "Vis140UnlimTime", "price": 1000, "duration_days": 3650,
    "volume_bytes": 10 * 1024**3})
_v140_a = admin_service.create_product({
    "name": "Vis140A30", "price": 1000, "duration_days": 30,
    "volume_bytes": 30 * 1024**3})
_v140_b = admin_service.create_product({
    "name": "Vis140B10", "price": 1000, "duration_days": 30,
    "volume_bytes": 10 * 1024**3})
_v140_c = admin_service.create_product({
    "name": "Vis140C60", "price": 1000, "duration_days": 60,
    "volume_bytes": 20 * 1024**3})
_vis140 = admin_service.user_visible_products(
    [_v140_a, _v140_short, _v140_c, _v140_unlimv, _v140_b, _v140_unlimt])
_btns140 = [b.callback_data for row in
            _product_list131([_v140_a, _v140_short, _v140_b, _v140_unlimv]).inline_keyboard
            for b in row if b.callback_data and b.callback_data.startswith("buy:")]
check("نمایش کاربر: زیر ۳۰ روز و نامحدود (حجم/زمان) حذف و بقیه بر اساس مدت و حجم مرتب‌اند",
      [p.id for p in _vis140] == [_v140_b.id, _v140_a.id, _v140_c.id]
      and not admin_service.is_user_visible_product(_v140_short)
      and not admin_service.is_user_visible_product(_v140_unlimv)
      and not admin_service.is_user_visible_product(_v140_unlimt)
      and _btns140 == [f"buy:{_v140_b.id}", f"buy:{_v140_a.id}"])
_f140 = admin_service.create_product({
    "name": "Formula140Prod", "price": 111000, "duration_days": 30,
    "volume_bytes": 10 * 1024**3, "um_profile_name": "30d-10g140",
    "server_ids": [server_id]})
_m140 = admin_service.create_product({
    "name": "Manual140Prod", "price": 222000, "duration_days": 30,
    "volume_bytes": 10 * 1024**3})
admin_service.set_um_profile_rates(per_gb_toman=6000)
_f140_after6 = admin_service.get_product(_f140.id)
admin_service.set_um_profile_rates(per_gb_toman=5000)
check("تغییر نرخ هر گیگ: همه محصولات فرمولی خودکار با فرمول جدید آپدیت می‌شوند و دستی دست نمی‌خورد",
      _f140_after6.price == 900000
      and admin_service.get_product(_m140.id).price == 222000
      and admin_service.get_product(_f140.id).price == 800000)
_fake_prof140 = [
    {"name": "3d-2g", "validity": "3d", "validity_seconds": 3 * 86400,
     "starts_when": "first auth", "transfer_limit": 2 * 1024**3,
     "limitations": [{"name": "3d-2g", "transfer_limit": 2 * 1024**3,
                      "rate_rx": "", "rate_tx": ""}]},
    {"name": "unlimited", "validity": "30d", "validity_seconds": 30 * 86400,
     "starts_when": "first auth", "transfer_limit": 0,
     "limitations": [{"name": "unlimited", "transfer_limit": 0,
                      "rate_rx": "", "rate_tx": ""}]},
]
_orig_prof140 = _adm_h.um.list_um_profiles_detailed
_adm_h.um.list_um_profiles_detailed = lambda sid: list(_fake_prof140)  # type: ignore
try:
    _prev140 = {i["name"]: i for i in admin_service.preview_um_profiles(server_id)}
    _res140s = admin_service.import_um_profiles(server_id)
finally:
    _adm_h.um.list_um_profiles_detailed = _orig_prof140  # type: ignore
_prods140 = {p.um_profile_name: p for p in admin_service.list_products()}
check("همگام‌سازی: محصول جدید زیر ۳۰ روز/نامحدود ساخته می‌شود اما مخفی از کاربر است",
      _prev140["3d-2g"]["user_visible"] is False
      and _prev140["unlimited"]["user_visible"] is False
      and _prods140["3d-2g"].is_hidden is True
      and _prods140["unlimited"].is_hidden is True
      and _prods140["3d-2g"].name == "3 روز - 2 گیگ")
_ctx140r = _NS(user_data={}, bot=_AMock())
_upd140r, _q140r = _fake_cb("adm:syncrategb", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd140r, _ctx140r, "adm:syncrategb", 111))
_msg140r = _NS(effective_user=_NS(id=111), message=_NS(text="5000", reply_text=_AMock()))
_asyncio.run(_adm_h.handle_text(_msg140r, _ctx140r, _ctx140r.user_data["state"], "5000"))
check("تغییر نرخ از پنل: پیام تأیید می‌گوید محصولات فرمولی با نرخ جدید به‌روز شدند",
      any("به‌روز شدند" in str(c.args[0])
          for c in _msg140r.message.reply_text.call_args_list))

print("== مخفی‌سازی زیر ۳۰ روز/نامحدود در پنل مدیریت + ساخت سکرت PPP (نسخه 1.3.141) ==")
_h141_short = admin_service.create_product({
    "name": "Hide141Short", "price": 1000, "duration_days": 7,
    "volume_bytes": 5 * 1024**3})
_h141_unlim = admin_service.create_product({
    "name": "Hide141Unlim", "price": 1000, "duration_days": 30,
    "volume_bytes": 0})
_h141_ok = admin_service.create_product({
    "name": "Hide141Ok", "price": 1000, "duration_days": 30,
    "volume_bytes": 20 * 1024**3})
_adm141 = [p.id for p in admin_service.admin_visible_products(
    [_h141_short, _h141_unlim, _h141_ok])]
_upd141p, _q141p = _fake_cb("adm:products", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd141p, _NS(user_data={}, bot=_AMock()), "adm:products", 111))
_cbs141p = _markup_cbs(_q141p.edit_message_text.call_args.kwargs["reply_markup"])
check("پنل مدیریت: زیر ۳۰ روز و نامحدود در لیست محصولات مدیریتی هم نمایش داده نمی‌شوند",
      _adm141 == [_h141_ok.id]
      and f"adm:prod:{_h141_short.id}" not in _cbs141p
      and f"adm:prod:{_h141_unlim.id}" not in _cbs141p
      and f"adm:prod:{_h141_ok.id}" in _cbs141p)
_fake_secrets141 = [
    {"name": "hasan", "service": "any", "profile": "hasan", "caller_id": "",
     "local_address": "", "remote_address": "", "comment": ""},
    {"name": "Kar-100", "service": "ovpn", "profile": "IRANACCESS",
     "caller_id": "", "local_address": "", "remote_address": "", "comment": ""},
]
_fake_ppp_profiles141 = ["default", "hasan", "SSTP", "IRANACCESS"]
_created141 = []


def _fake_create141(server_id, name, password, service="any",
                    profile="default", caller_id="", local_address="",
                    remote_address="", comment=""):
    _created141.append({"server_id": server_id, "name": name,
                        "password": password, "service": service,
                        "profile": profile})
    return name


_orig_ls141 = _adm_h.um.list_ppp_secrets
_orig_lp141 = _adm_h.um.list_ppp_profiles
_orig_cr141 = _adm_h.um.create_ppp_secret
_adm_h.um.list_ppp_secrets = lambda sid: list(_fake_secrets141)  # type: ignore
_adm_h.um.list_ppp_profiles = lambda sid: list(_fake_ppp_profiles141)  # type: ignore
_adm_h.um.create_ppp_secret = _fake_create141  # type: ignore
try:
    _ctx141 = _NS(user_data={}, bot=_AMock())
    _upd141h, _q141h = _fake_cb("adm:userssplit", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd141h, _ctx141, "adm:userssplit", 111))
    _hub141_ok = "adm:pppsecret" in _markup_cbs(
        _q141h.edit_message_text.call_args.kwargs["reply_markup"])
    _upd141s, _q141s = _fake_cb("adm:pppsecret", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd141s, _ctx141, "adm:pppsecret", 111))
    _srv141_ok = f"adm:pppsecsrv:{server_id}" in _markup_cbs(
        _q141s.edit_message_text.call_args.kwargs["reply_markup"])
    _upd141v, _q141v = _fake_cb(f"adm:pppsecsrv:{server_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd141v, _ctx141, f"adm:pppsecsrv:{server_id}", 111))
    _cbs141v = _markup_cbs(_q141v.edit_message_text.call_args.kwargs["reply_markup"])
    _tpl141_ok = ("adm:pppstpl:0" in _cbs141v
                  and f"adm:pppmanual:{server_id}" in _cbs141v)
    _upd141t, _q141t = _fake_cb("adm:pppstpl:0", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd141t, _ctx141, "adm:pppstpl:0", 111))
    _msg141a = _NS(effective_user=_NS(id=111),
                   message=_NS(text="new141", reply_text=_AMock()))
    _asyncio.run(_adm_h.handle_text(
        _msg141a, _ctx141, _ctx141.user_data["state"], "new141"))
    _pw_prompt141 = any("رمز سکرت" in str(c.args[0])
                        for c in _msg141a.message.reply_text.call_args_list)
    _msg141b = _NS(effective_user=_NS(id=111),
                   message=_NS(text="-", reply_text=_AMock()))
    _asyncio.run(_adm_h.handle_text(
        _msg141b, _ctx141, _ctx141.user_data["state"], "-"))
    _tpl_done141 = any("سکرت PPP ساخته شد" in str(c.args[0])
                       for c in _msg141b.message.reply_text.call_args_list)
    _state141_clear = _ctx141.user_data.get("state") is None
    _ctx141m = _NS(user_data={}, bot=_AMock())
    _upd141m1, _q141m1 = _fake_cb("adm:pppsecret", tg=111)
    _asyncio.run(_adm_h.handle_callback(_upd141m1, _ctx141m, "adm:pppsecret", 111))
    _upd141m2, _q141m2 = _fake_cb(f"adm:pppsecsrv:{server_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd141m2, _ctx141m, f"adm:pppsecsrv:{server_id}", 111))
    _upd141m3, _q141m3 = _fake_cb(f"adm:pppmanual:{server_id}", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd141m3, _ctx141m, f"adm:pppmanual:{server_id}", 111))
    _msg141m = _NS(effective_user=_NS(id=111),
                   message=_NS(text="manual141", reply_text=_AMock()))
    _asyncio.run(_adm_h.handle_text(
        _msg141m, _ctx141m, _ctx141m.user_data["state"], "manual141"))
    _msg141n = _NS(effective_user=_NS(id=111),
                   message=_NS(text="secret141", reply_text=_AMock()))
    _asyncio.run(_adm_h.handle_text(
        _msg141n, _ctx141m, _ctx141m.user_data["state"], "secret141"))
    _svc141_ok = "adm:pppsvc:any" in _markup_cbs(
        _msg141n.message.reply_text.call_args.kwargs["reply_markup"])
    _upd141svc, _q141svc = _fake_cb("adm:pppsvc:ovpn", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd141svc, _ctx141m, "adm:pppsvc:ovpn", 111))
    _prof141_ok = "adm:pppprof:0" in _markup_cbs(
        _q141svc.edit_message_text.call_args.kwargs["reply_markup"])
    _upd141pr, _q141pr = _fake_cb("adm:pppprof:2", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd141pr, _ctx141m, "adm:pppprof:2", 111))
    _man_done141 = "manual141" in str(
        _q141pr.edit_message_text.call_args.args[0])
finally:
    _adm_h.um.list_ppp_secrets = _orig_ls141  # type: ignore
    _adm_h.um.list_ppp_profiles = _orig_lp141  # type: ignore
    _adm_h.um.create_ppp_secret = _orig_cr141  # type: ignore
check("سکرت PPP با قالب hasan: سرویس/پروفایل قالب کپی و رمز «-» یعنی نام کاربری می‌شود",
      _hub141_ok and _srv141_ok and _tpl141_ok and _pw_prompt141 and _tpl_done141
      and _state141_clear
      and _created141[0] == {"server_id": server_id, "name": "new141",
                             "password": "new141", "service": "any",
                             "profile": "hasan"})
check("سکرت PPP دستی: نام/رمز/سرویس/پروفایل از پنل گرفته و روی سرور ساخته می‌شود",
      _svc141_ok and _prof141_ok and _man_done141
      and _created141[1] == {"server_id": server_id, "name": "manual141",
                             "password": "secret141", "service": "ovpn",
                             "profile": "SSTP"})

print("== نام و قیمت خودکار محصول جدید از روی مدت/حجم (نسخه 1.3.142) ==")
admin_service.set_um_profile_rates(per_gb_toman=5000, monthly_toman=30000)
_ctx142 = _NS(user_data={}, bot=_AMock())
_orig_lp142 = _adm_h.um.list_um_profiles
_orig_ld142 = _adm_h.um.list_um_profiles_detailed
_orig_ex142 = _adm_h.um.ensure_profile_exact
_adm_h.um.list_um_profiles = lambda _sid: []  # type: ignore
_adm_h.um.list_um_profiles_detailed = lambda _sid: []  # type: ignore
_adm_h.um.ensure_profile_exact = lambda _sid, _n, _v, _val="30d": _n  # type: ignore
try:
    _last142 = _fill_prod_new(_ctx142, 4, 30)
finally:
    _adm_h.um.list_um_profiles = _orig_lp142  # type: ignore
    _adm_h.um.list_um_profiles_detailed = _orig_ld142  # type: ignore
    _adm_h.um.ensure_profile_exact = _orig_ex142  # type: ignore
_txt142 = "\n".join(str(c.args[0]) for c in _last142.message.reply_text.call_args_list)
_p142 = _prod_by_name("4 ماه - 30 گیگ")
check("محصول ۴ ماهه ۳۰ گیگ: اسم خودکار «4 ماه - 30 گیگ» و قیمت با فرمول ساخته می‌شود",
      _p142 is not None
      and _p142.duration_days == 120
      and _p142.volume_bytes == 30 * 1024**3
      and _p142.price == 2700000
      and "4 ماه - 30 گیگ" in _txt142
      and "270,000 تومان" in _txt142)

print("== ساخت خودکار پروفایل/لیمیت/لینک وقتی پروفایل روی MikroTik نیست (نسخه 1.3.143) ==")
check("نام توکنی پروفایل خودکار: 120 روز/30 گیگ ← 120d-30g و نامحدود ← unlimited",
      admin_service.um_profile_token_name(120, 30 * 1024**3) == "120d-30g"
      and admin_service.um_profile_token_name(30, 0) == "30d-unlimited")
_ens143 = []


def _fake_ensure143(server_id, profile_name, volume_bytes, validity="30d"):
    _ens143.append({"server_id": server_id, "name": profile_name,
                    "volume": volume_bytes, "validity": validity})
    return profile_name


_orig_ex143 = _adm_h.um.ensure_profile_exact
_orig_lp143b = _adm_h.um.list_um_profiles
_orig_ld143 = _adm_h.um.list_um_profiles_detailed
_adm_h.um.ensure_profile_exact = _fake_ensure143  # type: ignore
_adm_h.um.list_um_profiles = lambda _sid: []  # type: ignore
_adm_h.um.list_um_profiles_detailed = lambda _sid: []  # type: ignore
try:
    _miss143 = admin_service.create_product({
        "name": "MissProf143Prod", "price": 1000, "duration_days": 30,
        "volume_bytes": 10 * 1024**3, "um_profile_name": "MissProf143",
        "server_ids": [server_id]})
    _got143 = provisioning._ensure_bound_profile(server_id, _miss143)  # noqa: SLF001
    _ctx143 = _NS(user_data={}, bot=_AMock())
    _fill_prod_new(_ctx143, 4, 30)
    _ctx143m = _NS(user_data={}, bot=_AMock())
    _fill_prod_new(_ctx143m, 1, 5)
finally:
    _adm_h.um.ensure_profile_exact = _orig_ex143  # type: ignore
    _adm_h.um.list_um_profiles = _orig_lp143b  # type: ignore
    _adm_h.um.list_um_profiles_detailed = _orig_ld143  # type: ignore
_p143auto = _prod_by_name("4 ماه - 30 گیگ")
_p143man = _prod_by_name("1 ماه - 5 گیگ")
check("پروفایل وصل‌شده غایب موقع ساخت/تمدید اکانت خودکار با حجم/مدت محصول ساخته می‌شود",
      _got143 == "MissProf143"
      and _ens143[0]["name"] == "MissProf143"
      and _ens143[0]["volume"] == 10 * 1024**3
      and _ens143[0]["validity"] == "30d")
check("ساخت محصول جدید: پروفایل هم‌مشخصات نبود خودکار توکنی ساخته و وصل می‌شود",
      _p143auto is not None and _p143auto.um_profile_name == "120d-30g"
      and any(c["name"] == "120d-30g" and c["volume"] == 30 * 1024**3
              and c["validity"] == "120d" for c in _ens143)
      and _p143man is not None and _p143man.um_profile_name == "30d-5g"
      and any(c["name"] == "30d-5g" and c["volume"] == 5 * 1024**3
              and c["validity"] == "30d" for c in _ens143))


print("== مدت ماهانه در کل ربات: هر ماه ۳۰ روز (نسخه 1.3.145) ==")
check("برچسب مدت: 30 روز ← 1 ماه، 120 روز ← 4 ماه، 45 روز ← 1 ماه و 15 روز",
      admin_service.duration_days_label(30) == "1 ماه"
      and admin_service.duration_days_label(120) == "4 ماه"
      and admin_service.duration_days_label(45) == "1 ماه و 15 روز"
      and admin_service.duration_days_label(10) == "10 روز"
      and admin_service.duration_days_e_label(60) == "2 ماهه"
      and _common.fmt_duration_days(90) == "3 ماه"
      and _common.fmt_duration_days_e(30) == "1 ماهه")
check("ورودی مدت ماه است: 4 ← 120 روز و رقم فارسی هم پذیرفته می‌شود",
      admin_service.duration_months_to_days("4") == 120
      and admin_service.duration_months_to_days("۴") == 120
      and PROD_FIELD_FA.get("duration_days") == "مدت (ماه)"
      and "تعداد ماه" in PROD_NEW_STEPS[0][1]
      and "4 یعنی 120 روز" in PROD_NEW_STEPS[0][1])
_dur145 = admin_service.create_product({
    "name": "Dur145Prod", "price": 1000, "duration_days": 30,
    "volume_bytes": 5 * 1024**3})
_ok145, _msg145 = admin_service.update_product_field(_dur145.id, "duration_days", "4")
_bad145, _bmsg145 = admin_service.update_product_field(_dur145.id, "duration_days", "x")
check("ویرایش مدت محصول: عدد ماه به روز ذخیره و نام مدت/حجم ماهانه یکدست می‌شود",
      _ok145 and admin_service.get_product(_dur145.id).duration_days == 120
      and not _bad145 and "ماه" in _bmsg145)
_name145 = admin_service.create_product({
    "name": "20گیگ-30روز", "price": 1000, "duration_days": 30,
    "volume_bytes": 20 * 1024**3})
admin_service.update_product_field(_name145.id, "duration_days", "2")
check("با تغییر مدت به ۲ ماه، اسم محصول هم «2 ماه - 20 گیگ» می‌شود",
      admin_service.get_product(_name145.id).duration_days == 60
      and admin_service.get_product(_name145.id).name == "2 ماه - 20 گیگ")


print("== سرعت استاندارد محصول 7M/7M روی همه محصولات (نسخه 1.3.146) ==")
check("ثابت سرعت محصول: دانلود و آپلود 7M",
      um.PRODUCT_RATE_RX == "7M" and um.PRODUCT_RATE_TX == "7M"
      and admin_service.UM_PRODUCT_RATE_RX == "7M"
      and admin_service.UM_PRODUCT_RATE_TX == "7M")
_rate_state146 = {
    "profiles": [{"name": "RateProf146", ".id": "*1"},
                 {"name": "Good146", ".id": "*2"}],
    "limitations": [
        {"name": "RateProf146", "transfer-limit": "1073741824",
         "rate-limit-rx": "2M", "rate-limit-tx": "", ".id": "*9"},
        {"name": "Good146", "transfer-limit": "1073741824",
         "rate-limit-rx": "7M", "rate-limit-tx": "7M", ".id": "*10"}],
    "links": [{"profile": "RateProf146", "limitation": "RateProf146"},
              {"profile": "Good146", "limitation": "Good146"}],
    "calls": [],
}


class _RateApi146:
    def __call__(self, path, **kw):
        _rate_state146["calls"].append((path, kw))
        if path == "/user-manager/profile/print":
            for _r in _rate_state146["profiles"]:
                yield dict(_r)
        elif path == "/user-manager/limitation/print":
            for _r in _rate_state146["limitations"]:
                yield dict(_r)
        elif path == "/user-manager/profile-limitation/print":
            for _r in _rate_state146["links"]:
                yield dict(_r)
        elif path == "/user-manager/limitation/set":
            for _r in _rate_state146["limitations"]:
                if kw.get(".id") == _r.get(".id") or kw.get("numbers") == _r.get("name"):
                    _r["rate-limit-rx"] = kw.get("rate-limit-rx")
                    _r["rate-limit-tx"] = kw.get("rate-limit-tx")
            yield {}
        else:
            yield {}


_rate_api146 = _RateApi146()


@_cm
def _rate_get_api146(sid):
    yield _rate_api146


_orig_api146 = um.get_api
_orig_rates146 = um.ensure_profile_rates
_real_rates146 = _orig_ensrates_sync  # تابع واقعی (استاب بخش سینک فعال است)
um.ensure_profile_rates = _real_rates146  # type: ignore
_orig_limrates146 = um.ensure_limitation_rates
import importlib as _il146
_il146.reload(um)  # ensure_profile_and_limitation در تست‌های قبلی stub شده؛ تابع واقعی برگردد
um.get_api = _rate_get_api146  # type: ignore
_real_rates146 = um.ensure_profile_rates
_orig_limrates146 = um.ensure_limitation_rates
try:
    _rr146 = um.ensure_profile_rates(server_id, "RateProf146")
    _lim146 = next(r for r in _rate_state146["limitations"] if r["name"] == "RateProf146")
    _set146 = [kw for pth, kw in _rate_state146["calls"] if pth == "/user-manager/limitation/set"]
    check("پروفایل موجود با سرعت ناقص: لیمیتیشنش روی MikroTik به 7M/7M اصلاح می‌شود",
          _rr146["changed"] == ["RateProf146"]
          and _lim146["rate-limit-rx"] == "7M" and _lim146["rate-limit-tx"] == "7M"
          and _set146 and _set146[0].get(".id") == "*9"
          and _set146[0].get("rate-limit-rx") == "7M"
          and _set146[0].get("rate-limit-tx") == "7M")
    _rate_state146["calls"] = []
    _rr146b = um.ensure_profile_rates(server_id, "Good146")
    check("پروفایل سالم از قبل 7M: دست‌نخورده می‌ماند",
          _rr146b["changed"] == []
          and not [1 for pth, _ in _rate_state146["calls"] if pth == "/user-manager/limitation/set"])
    _rate_state146["calls"] = []
    um.ensure_profile_exact(server_id, "New146", 5 * 1024**3, "30d")
    _newlim146 = [kw for pth, kw in _rate_state146["calls"]
                  if pth == "/user-manager/limitation/add"]
    check("پروفایل تازه‌ساخته ربات: لیمیتیشن با سرعت 7M/7M ساخته می‌شود",
          bool(_newlim146) and _newlim146[0].get("rate-limit-rx") == "7M"
          and _newlim146[0].get("rate-limit-tx") == "7M")
    _rate_state146["calls"] = []
    um.ensure_profile_and_limitation(server_id, "Legacy146Prod", 5 * 1024**3, "30d")
    _leglim146 = [kw for pth, kw in _rate_state146["calls"]
                  if pth == "/user-manager/limitation/add"]
    check("پروفایل خودکار قدیمی (vpn-): لیمیتیشن با سرعت 7M/7M ساخته می‌شود",
          bool(_leglim146) and _leglim146[0].get("name") == "vpn-Legacy146Prod-lim"
          and _leglim146[0].get("rate-limit-rx") == "7M"
          and _leglim146[0].get("rate-limit-tx") == "7M")
    _lim146["rate-limit-rx"] = "1M"
    _lim146["rate-limit-tx"] = ""
    _bound146 = admin_service.create_product({
        "name": "Bound146Prod", "price": 1000, "duration_days": 30,
        "volume_bytes": 1024**3, "um_profile_name": "RateProf146",
        "server_ids": [server_id]})
    _got146 = provisioning._ensure_bound_profile(server_id, _bound146)  # noqa: SLF001
    check("مسیر فروش/تمدید سبک است: پروفایل موجود دست نمی‌خورد (اصلاح سرعت در سینک روزانه)",
          _got146 == "RateProf146"
          and _lim146["rate-limit-rx"] == "1M" and _lim146["rate-limit-tx"] == "")
finally:
    um.get_api = _orig_api146  # type: ignore
_fake_rates146 = [
    {"name": "Ok146", "validity": "30d", "validity_seconds": 30 * 86400,
     "starts_when": "first auth", "transfer_limit": 1024**3,
     "limitations": [{"name": "Ok146", "transfer_limit": 1024**3,
                      "rate_rx": "7M", "rate_tx": "7M"}]},
    {"name": "Bad146", "validity": "60d", "validity_seconds": 60 * 86400,
     "starts_when": "first auth", "transfer_limit": 2 * 1024**3,
     "limitations": [{"name": "Bad146", "transfer_limit": 2 * 1024**3,
                      "rate_rx": "2M", "rate_tx": ""}]},
]
_orig_ld146 = _adm_h.um.list_um_profiles_detailed
_adm_h.um.list_um_profiles_detailed = lambda sid: list(_fake_rates146)  # type: ignore
try:
    _prev146 = {i["name"]: i for i in admin_service.preview_um_profiles(server_id)}
finally:
    _adm_h.um.list_um_profiles_detailed = _orig_ld146  # type: ignore
check("پیش‌نمایش سینک: پروفایل بدون 7M/7M برای اصلاح سرعت مشخص می‌شود",
      _prev146["Ok146"]["rate_ok"] is True
      and _prev146["Ok146"]["rate_fix_needed"] is False
      and _prev146["Bad146"]["rate_fix_needed"] is True)
_fixall_calls146 = []
um.ensure_profile_rates = lambda _sid, _n, *a, **k: (_fixall_calls146.append(("p", _sid, _n)), {"profile": _n, "limitations": [_n], "changed": [_n] if _n == "FixAll146" else []})[1]  # type: ignore
um.ensure_limitation_rates = lambda _sid, _n, *a, **k: (_fixall_calls146.append(("l", _sid, _n)), True)[1]  # type: ignore
try:
    admin_service.create_product({
        "name": "FixAll146Prod", "price": 1000, "duration_days": 30,
        "volume_bytes": 1024**3, "um_profile_name": "FixAll146",
        "server_ids": [server_id]})
    admin_service.create_product({
        "name": "FixAllLegacy146", "price": 1000, "duration_days": 30,
        "volume_bytes": 1024**3})
    _fixall146 = admin_service.fix_all_product_profile_rates(server_id)
finally:
    um.ensure_profile_rates = _real_rates146  # type: ignore
    um.ensure_limitation_rates = _orig_limrates146  # type: ignore
check("اصلاح سراسری محصولات: پروفایل وصل‌شده و لیمیت قدیمی vpn- هر دو اصلاح می‌شوند",
      any(c["profile"] == "FixAll146" for c in _fixall146["changed"])
      and any(c["limitation"] == "vpn-FixAllLegacy146-lim" and not c["profile"]
              for c in _fixall146["changed"])
      and ("p", server_id, "FixAll146") in _fixall_calls146)
with open(os.path.join(os.path.dirname(__file__), "..", "app", "scheduler", "jobs.py"),
          encoding="utf-8") as _f:
    _jobs146_src = _f.read()
check("اصلاح سرعت محصولات در سینک روزانه ساعت ۲۴ اجرا می‌شود (جاب پس‌زمینه)",
      'id="daily_mikrotik_sync"' in _jobs146_src
      and "repair_profile_rates_job" in _jobs146_src)
print("== حجم (transfer-limit) دقیقاً مطابق محصول روی MikroTik (نسخه 1.3.147) ==")
check("ابزار اعمال حجم روی پروفایل/لیمیت وجود دارد",
      callable(getattr(um, "ensure_profile_volume", None))
      and callable(getattr(um, "ensure_limitation_volume", None))
      and callable(getattr(um, "_set_limitation_volume_on_api", None)))
_vol_state147 = {
    "profiles": [{"name": "VolBad147", ".id": "*21"},
                 {"name": "VolHuman147", ".id": "*22"},
                 {"name": "VolGood147", ".id": "*23"},
                 {"name": "vpn-VolLeg147", ".id": "*24"}],
    "limitations": [
        {"name": "VolBad147", "transfer-limit": "536870912",
         "rate-limit-rx": "7M", "rate-limit-tx": "7M", ".id": "*31"},
        {"name": "VolHuman147", "transfer-limit": "986.6MiB",
         "download-limit": "100MB", "upload-limit": "",
         "rate-limit-rx": "7M", "rate-limit-tx": "7M", ".id": "*32"},
        {"name": "VolGood147", "transfer-limit": "1073741824",
         "rate-limit-rx": "7M", "rate-limit-tx": "7M", ".id": "*33"},
        {"name": "vpn-VolLeg147-lim", "transfer-limit": "1073741824",
         "rate-limit-rx": "7M", "rate-limit-tx": "7M", ".id": "*34"}],
    "links": [{"profile": "VolBad147", "limitation": "VolBad147"},
              {"profile": "VolHuman147", "limitation": "VolHuman147"},
              {"profile": "VolGood147", "limitation": "VolGood147"}],
    "calls": [],
}


class _VolApi147:
    def __call__(self, path, **kw):
        _vol_state147["calls"].append((path, kw))
        if path == "/user-manager/profile/print":
            for _r in _vol_state147["profiles"]:
                yield dict(_r)
        elif path == "/user-manager/limitation/print":
            for _r in _vol_state147["limitations"]:
                yield dict(_r)
        elif path == "/user-manager/profile-limitation/print":
            for _r in _vol_state147["links"]:
                yield dict(_r)
        elif path == "/user-manager/limitation/set":
            for _r in _vol_state147["limitations"]:
                if kw.get(".id") == _r.get(".id") or kw.get("numbers") == _r.get("name"):
                    for _k in ("transfer-limit", "download-limit", "upload-limit",
                               "rate-limit-rx", "rate-limit-tx"):
                        if _k in kw:
                            _r[_k] = kw[_k]
            yield {}
        elif path == "/user-manager/limitation/add":
            _vol_state147["limitations"].append(dict(kw))
            yield {}
        elif path == "/user-manager/profile/add":
            _vol_state147["profiles"].append(dict(kw))
            yield {}
        else:
            yield {}


_vol_api147 = _VolApi147()


@_cm
def _vol_get_api147(sid):
    yield _vol_api147


def _vollim147(_n):
    return next(r for r in _vol_state147["limitations"] if r["name"] == _n)


_il147 = _il146  # importlib از بخش 1.3.146
_il147.reload(um)  # توابع واقعی جدید برگردند (استاب‌های قبلی کنار بروند)
_orig_api147 = um.get_api
um.get_api = _vol_get_api147  # type: ignore
try:
    _vr147 = um.ensure_profile_volume(server_id, "VolBad147", 2 * 1024**3)
    check("پروفایل موجود با حجم اشتباه: transfer-limit دقیقاً برابر حجم محصول می‌شود",
          _vr147.get("volume_changed") == ["VolBad147"]
          and int(_vollim147("VolBad147")["transfer-limit"]) == 2 * 1024**3)
    _vr147b = um.ensure_profile_rates(server_id, "VolBad147", volume_bytes=2 * 1024**3)
    check("حجم درست از قبل: دوباره دست نمی‌خورد (idempotent)",
          _vr147b.get("volume_changed") == [] and _vr147b.get("changed") == [])
    _vr147c = um.ensure_profile_volume(server_id, "VolHuman147", 1024**3)
    _lh147 = _vollim147("VolHuman147")
    check("حجم انسانی/جداگانه دانلود-آپلود روی لیمیت: به transfer-limit دقیق محصول تبدیل می‌شود",
          _vr147c.get("volume_changed") == ["VolHuman147"]
          and int(_lh147["transfer-limit"]) == 1024**3
          and _lh147.get("download-limit") == "0B")
    _vol_state147["calls"] = []
    _vr147d = um.ensure_profile_rates(server_id, "VolGood147", volume_bytes=1024**3)
    check("پروفایل با حجم و سرعت درست: هیچ set روی MikroTik نمی‌شود",
          _vr147d.get("changed") == []
          and not [1 for pth, _ in _vol_state147["calls"] if pth.endswith("/set")])
    _vollim147("VolBad147")["transfer-limit"] = "1073741824"
    um.ensure_profile_exact(server_id, "VolBad147", 3 * 1024**3, "30d")
    check("ensure_profile_exact روی لیمیت هم‌نام موجود هم حجم را اصلاح می‌کند",
          int(_vollim147("VolBad147")["transfer-limit"]) == 3 * 1024**3)
    _vol_state147["calls"] = []
    um.ensure_profile_exact(server_id, "VolNew147", 4 * 1024**3, "30d")
    _add147 = [kw for pth, kw in _vol_state147["calls"] if pth == "/user-manager/limitation/add"]
    check("پروفایل تازه‌ساخته: لیمیت با transfer-limit دقیق محصول ساخته می‌شود",
          bool(_add147) and int(_add147[0].get("transfer-limit") or 0) == 4 * 1024**3)
    um.ensure_profile_and_limitation(server_id, "VolLeg147", 5 * 1024**3, "30d")
    check("لیمیت قدیمی vpn- موجود: حجمش هم مطابق محصول اصلاح می‌شود",
          int(_vollim147("vpn-VolLeg147-lim")["transfer-limit"]) == 5 * 1024**3)
    _vollim147("VolBad147")["transfer-limit"] = "1073741824"
    _boundprod147 = admin_service.create_product({
        "name": "Bound147Prod", "price": 1000, "duration_days": 30,
        "volume_bytes": 6 * 1024**3, "um_profile_name": "VolBad147",
        "server_ids": [server_id]})
    provisioning._ensure_bound_profile(server_id, _boundprod147)  # noqa: SLF001
    check("مسیر فروش/تمدید سبک است: حجم پروفایل موجود دست نمی‌خورد (اصلاح حجم در سینک روزانه)",
          int(_vollim147("VolBad147")["transfer-limit"]) == 1024**3)
    _vollim147("VolBad147")["transfer-limit"] = "1073741824"
    _lv147 = um.ensure_limitation_volume(server_id, "VolBad147", 2 * 1024**3)
    check("ensure_limitation_volume روی یک لیمیت مشخص درست کار می‌کند",
          _lv147 is True
          and int(_vollim147("VolBad147")["transfer-limit"]) == 2 * 1024**3)
finally:
    um.get_api = _orig_api147  # type: ignore
_fake_vol147 = [
    {"name": "VolOk147", "validity": "30d", "validity_seconds": 30 * 86400,
     "starts_when": "first auth", "transfer_limit": 1024**3,
     "limitations": [{"name": "VolOk147", "transfer_limit": 1024**3,
                      "rate_rx": "7M", "rate_tx": "7M"}]},
    {"name": "VolMismatch147", "validity": "60d", "validity_seconds": 60 * 86400,
     "starts_when": "first auth", "transfer_limit": 2 * 1024**3,
     "limitations": [{"name": "VolMismatch147", "transfer_limit": 2 * 1024**3,
                      "rate_rx": "7M", "rate_tx": "7M"}]},
]
admin_service.create_product({
    "name": "SyncVol147Prod", "price": 1000, "duration_days": 60,
    "volume_bytes": 5 * 1024**3, "um_profile_name": "VolMismatch147",
    "server_ids": [server_id]})
_orig_ld147 = _adm_h.um.list_um_profiles_detailed
_adm_h.um.list_um_profiles_detailed = lambda sid: list(_fake_vol147)  # type: ignore
try:
    _prev147 = {i["name"]: i for i in admin_service.preview_um_profiles(server_id)}
finally:
    _adm_h.um.list_um_profiles_detailed = _orig_ld147  # type: ignore
check("پیش‌نمایش سینک: ناهماهنگی حجم لیمیت با حجم محصول مشخص و هدف درست تعیین می‌شود",
      _prev147["VolOk147"]["volume_fix_needed"] is False
      and _prev147["VolOk147"]["volume_target_bytes"] == 1024**3
      and _prev147["VolMismatch147"]["volume_fix_needed"] is True
      and _prev147["VolMismatch147"]["volume_target_bytes"] == 5 * 1024**3)
_fixvol_calls147 = []
um.ensure_profile_rates = lambda _sid, _n, *a, **k: (_fixvol_calls147.append(("p", _sid, _n, k.get("volume_bytes"))), {"profile": _n, "limitations": [_n], "changed": [_n] if _n == "FixVol147Prof" else [], "rate_changed": [], "volume_changed": [_n] if _n == "FixVol147Prof" else []})[1]  # type: ignore
um.ensure_limitation_rates = lambda _sid, _n, *a, **k: (_fixvol_calls147.append(("l", _sid, _n, k.get("volume_bytes"))), True)[1]  # type: ignore
try:
    admin_service.create_product({
        "name": "FixVol147Prod", "price": 1000, "duration_days": 30,
        "volume_bytes": 7 * 1024**3, "um_profile_name": "FixVol147Prof",
        "server_ids": [server_id]})
    admin_service.create_product({
        "name": "FixVolLegacy147", "price": 1000, "duration_days": 30,
        "volume_bytes": 8 * 1024**3})
    _fixvol147 = admin_service.fix_all_product_profile_rates(server_id)
finally:
    _il147.reload(um)  # type: ignore
check("اصلاح سراسری: حجم هر محصول (پروفایل وصل‌شده و لیمیت قدیمی vpn-) روی MikroTik اعمال می‌شود",
      ("p", server_id, "FixVol147Prof", 7 * 1024**3) in _fixvol_calls147
      and ("l", server_id, "vpn-FixVolLegacy147-lim", 8 * 1024**3) in _fixvol_calls147
      and any(c["profile"] == "FixVol147Prof" and c["volume_bytes"] == 7 * 1024**3
              for c in _fixvol147.get("volume_changed") or []))
print("== ورود ماه و حجم فقط عدد صحیح مثبت (نسخه 1.3.148) ==")


def _int_rejected(fn, raw):
    try:
        fn(raw)
        return False
    except ValueError:
        return True


check("عدد صحیح مثبت: صحیح و رقم فارسی قبول؛ اعشار/صفر/منفی/متن/خالی رد",
      admin_service.parse_positive_int("30", "حجم (گیگابایت)") == 30
      and admin_service.parse_positive_int("۳۰", "حجم (گیگابایت)") == 30
      and admin_service.parse_positive_int(" 12 ", "حجم (گیگابایت)") == 12
      and _int_rejected(lambda r: admin_service.parse_positive_int(r, "حجم"), "1.5")
      and _int_rejected(lambda r: admin_service.parse_positive_int(r, "حجم"), "2.0")
      and _int_rejected(lambda r: admin_service.parse_positive_int(r, "حجم"), "1٫5")
      and _int_rejected(lambda r: admin_service.parse_positive_int(r, "حجم"), "0")
      and _int_rejected(lambda r: admin_service.parse_positive_int(r, "حجم"), "-5")
      and _int_rejected(lambda r: admin_service.parse_positive_int(r, "حجم"), "abc")
      and _int_rejected(lambda r: admin_service.parse_positive_int(r, "حجم"), ""))
check("ماه فقط صحیح مثبت: 3 ← 90 روز؛ 1.5 و 0 و منفی رد می‌شوند",
      admin_service.duration_months_to_days("3") == 90
      and _int_rejected(admin_service.duration_months_to_days, "1.5")
      and _int_rejected(admin_service.duration_months_to_days, "0")
      and _int_rejected(admin_service.duration_months_to_days, "-2"))
_vol148prod = admin_service.create_product({
    "name": "Vol148Prod", "price": 1000, "duration_days": 30,
    "volume_bytes": 5 * 1024**3})
_okv148, _msgv148 = admin_service.update_product_field(_vol148prod.id, "volume_gb", "20")
_bv1_148, _bm1_148 = admin_service.update_product_field(_vol148prod.id, "volume_gb", "2.5")
_bv2_148, _bm2_148 = admin_service.update_product_field(_vol148prod.id, "volume_gb", "0")
_bv3_148, _bm3_148 = admin_service.update_product_field(_vol148prod.id, "volume_gb", "-5")
check("ویرایش حجم محصول: صحیح مثبت ذخیره می‌شود و اعشار/صفر/منفی رد و مقدار قبلی می‌ماند",
      _okv148 and admin_service.get_product(_vol148prod.id).volume_bytes == 20 * 1024**3
      and not _bv1_148 and not _bv2_148 and not _bv3_148
      and admin_service.get_product(_vol148prod.id).volume_bytes == 20 * 1024**3
      and "صحیح مثبت" in _bm1_148 and "صحیح مثبت" in _bm2_148)
_okd148, _msgd148 = admin_service.update_product_field(_vol148prod.id, "duration_days", "2")
_bd148, _bdm148 = admin_service.update_product_field(_vol148prod.id, "duration_days", "1.5")
check("ویرایش مدت محصول: ماه صحیح مثبت ذخیره و ماه اعشاری رد می‌شود",
      _okd148 and admin_service.get_product(_vol148prod.id).duration_days == 60
      and not _bd148 and "صحیح مثبت" in _bdm148
      and admin_service.get_product(_vol148prod.id).duration_days == 60)


def _buf_create_rejected(buf):
    try:
        _adm_h._create_product_from_new_buf(buf, "-")  # noqa: SLF001
        return False
    except ValueError:
        return True


check("ساخت محصول از بافر مراحل: ماه/حجم اعشاری یا صفر رد می‌شود",
      _buf_create_rejected({"duration_months": "1", "volume_gb": "2.5"})
      and _buf_create_rejected({"duration_months": "1", "volume_gb": "0"})
      and _buf_create_rejected({"duration_months": "1.5", "volume_gb": "10"})
      and _buf_create_rejected({"duration_months": "0", "volume_gb": "10"}))
_p148ok = _adm_h._create_product_from_new_buf(  # noqa: SLF001
    {"duration_months": "2", "volume_gb": "30"}, "-")
check("ساخت محصول با ماه و حجم صحیح مثبت درست انجام می‌شود",
      _p148ok.duration_days == 60 and _p148ok.volume_bytes == 30 * 1024**3)
check("متن مراحل و برچسب حجم: فقط صحیح مثبت (بدون اشاره به صفر=نامحدود)",
      "فقط عدد صحیح مثبت" in PROD_NEW_STEPS[0][1]
      and "فقط عدد صحیح مثبت" in PROD_NEW_STEPS[1][1]
      and "نامحدود" not in PROD_NEW_STEPS[1][1]
      and PROD_FIELD_FA.get("volume_gb") == "حجم (گیگابایت)")
_u148 = _NS(effective_user=_NS(id=111),
            message=_NS(text="1.5", reply_text=_AMock()))
_c148 = _NS(user_data={"state": {"kind": "adm_prod_new", "step": 0, "buf": {}}},
            bot=_AMock())
_asyncio.run(_adm_h.handle_text(_u148, _c148, _c148.user_data["state"], "1.5"))
_st148 = _c148.user_data.get("state") or {}
check("ساخت محصول: ماه اعشاری همان‌جا رد می‌شود و مرحله جلو نمی‌رود",
      "صحیح مثبت" in str(_u148.message.reply_text.call_args.args[0])
      and _st148.get("kind") == "adm_prod_new" and int(_st148.get("step") or 0) == 0)
_u148.message = _NS(text="2", reply_text=_AMock())
_asyncio.run(_adm_h.handle_text(_u148, _c148, _c148.user_data["state"], "2"))
_st148 = _c148.user_data.get("state") or {}
check("ساخت محصول: ماه صحیح قبول و به مرحله حجم می‌رود",
      int(_st148.get("step") or 0) == 1
      and str((_st148.get("buf") or {}).get("duration_months")) == "2")
_vol_stay148 = True
for _badvol148 in ("2.5", "0", "-3"):
    _u148.message = _NS(text=_badvol148, reply_text=_AMock())
    _asyncio.run(_adm_h.handle_text(_u148, _c148, _c148.user_data["state"], _badvol148))
    _st148 = _c148.user_data.get("state") or {}
    _vol_stay148 = (_vol_stay148 and int(_st148.get("step") or 0) == 1
                    and "صحیح مثبت" in str(_u148.message.reply_text.call_args.args[0]))
check("ساخت محصول: حجم اعشاری/صفر/منفی در مرحله حجم رد می‌شود و همان‌جا می‌ماند",
      _vol_stay148)
print("== حذف کامل قابلیت کنترل از راه دور (نسخه 1.3.150) ==")
_root150 = os.path.join(os.path.dirname(__file__), "..")
check("فایل دستیار و گیت آی‌دی صاحب ربات حذف شده‌اند",
      not os.path.exists(os.path.join(_root150, "app", "services", "ai_agent.py"))
      and not hasattr(admin_service, "is_remote_owner")
      and not hasattr(admin_service, "REMOTE_OWNER_TG_ID"))
_src150 = ""
for _rel150 in ("app/bot/admin_handlers.py", "app/bot/common.py",
                "app/services/admin_service.py"):
    with open(os.path.join(_root150, _rel150), encoding="utf-8") as _f:
        _src150 += _f.read()
check("هیچ ارجاعی به قابلیت کنترل از راه دور در کد باقی نمانده است",
      "adm:remote" not in _src150 and "ai_agent" not in _src150
      and "is_remote_owner" not in _src150)
_home150, _kb150 = _adm_h._admin_home_content(107314655)  # noqa: SLF001
check("دکمه کنترل از راه دور نه در پنل هست نه در منوی اصلی",
      "adm:remote" not in _markup_cbs(_kb150)
      and "adm:remote" not in _markup_cbs(_common.build_main_keyboard(107314655)))
print("== کامنت کاربر: خواندن از MikroTik و اضافه‌کردن روی آن (نسخه 1.3.151) ==")
with SessionLocal() as db:
    db.add(User(telegram_id=888151, first_name="Cmt"))
    db.commit()
    _cmt_uid = db.query(User).filter_by(telegram_id=888151).first().id
    _cmt_a = UserAccount(user_id=_cmt_uid, username="vpn151a", password_encrypted="",
                         server_id=server_id, status="active", is_imported=True,
                         volume_limit_bytes=10 * 1024 ** 3)
    _cmt_b = UserAccount(user_id=_cmt_uid, username="vpn151b", password_encrypted="",
                         server_id=server_id, status="active", is_imported=True,
                         volume_limit_bytes=10 * 1024 ** 3)
    db.add_all([_cmt_a, _cmt_b]); db.commit()
    _cmt_a_id, _cmt_b_id = _cmt_a.id, _cmt_b.id
_mt_comments151 = {"vpn151a": "کامنت روی میکروتیک ۱۵۱", "vpn151b": ""}
_pushed151 = []
_old_guc151 = provisioning.um.get_user_comment
_old_suc151 = provisioning.um.set_user_comment
def _guc151(sid, uname):
    return _mt_comments151.get(str(uname).strip())
def _suc151(sid, uname, comment):
    _pushed151.append((str(uname), str(comment)))
    _mt_comments151[str(uname)] = str(comment)
    return True
provisioning.um.get_user_comment = _guc151
provisioning.um.set_user_comment = _suc151
try:
    _r151 = provisioning.refresh_account_comment(_cmt_a_id)
    with SessionLocal() as db:
        _151a_cmt = db.get(UserAccount, _cmt_a_id).comment
    check("کامنت MikroTik در ربات خوانده و ذخیره می‌شود",
          _r151["comment"] == "کامنت روی میکروتیک ۱۵۱" and _r151["source"] == "mikrotik"
          and _151a_cmt == "کامنت روی میکروتیک ۱۵۱")
    _r151b = provisioning.set_account_comment_for_admin(_cmt_b_id, "یادداشت مدیر ۱۵۱")
    with SessionLocal() as db:
        _151b_cmt = db.get(UserAccount, _cmt_b_id).comment
    check("میکروتیک کامنت نداشت: کامنت ربات روی MikroTik اضافه شد",
          _r151b["pushed"] is True and ("vpn151b", "یادداشت مدیر ۱۵۱") in _pushed151
          and _151b_cmt == "یادداشت مدیر ۱۵۱")
    _r151c = provisioning.set_account_comment_for_admin(_cmt_a_id, "متن مدیر")
    check("نسخه 1.3.179: متن مدیر در ربات ذخیره و روی MikroTik نوشته می‌شود (بدون خواندن لحظه‌ای)",
          _r151c["source"] == "bot" and _r151c["comment"] == "متن مدیر"
          and ("vpn151a", "متن مدیر") in _pushed151)
    _mt_comments151["vpn151b"] = ""
    _pushed151.clear()
    _r151d = provisioning.set_account_comment_for_admin(_cmt_b_id, "-")
    check("ارسال «-» کامنت ربات را پاک می‌کند",
          _r151d["comment"] == "" and not _pushed151)
finally:
    provisioning.um.get_user_comment = _old_guc151
    provisioning.um.set_user_comment = _old_suc151

class _FakeCmtApi151:
    def __init__(self):
        self.um_users = [{"name": "vpn151um", "disabled": "no", "shared-users": "2",
                          ".id": "*U151", "comment": "کامنت UM روی روتر"}]
        self.secrets = [{"name": "vpn151ppp", "disabled": "no", ".id": "*P151",
                         "comment": "کامنت PPP روی روتر"}]
        self.calls = []
    def __call__(self, path, **kw):
        self.calls.append((path, kw))
        if path == "/user-manager/user/print":
            for u in self.um_users:
                yield dict(u)
        elif path == "/ppp/secret/print":
            for s in self.secrets:
                yield dict(s)
        elif path == "/user-manager/user/add":
            self.um_users.append({
                "name": kw.get("name") or kw.get("username"),
                "shared-users": kw.get("shared-users"), ".id": "*N151",
                "comment": kw.get("comment", "")})
            yield {".id": "*N151"}
        elif path == "/user-manager/user/set":
            for u in self.um_users:
                if u.get(".id") == kw.get(".id"):
                    u["comment"] = kw.get("comment", u.get("comment"))
            yield {}
        elif path == "/ppp/secret/set":
            for s in self.secrets:
                if s.get(".id") == kw.get(".id"):
                    s["comment"] = kw.get("comment", s.get("comment"))
            yield {}
        else:
            yield {}

_cmt_fake151 = _FakeCmtApi151()
@_cm
def _fake_cmt_get_api151(sid):
    yield _cmt_fake151
_old_ga151 = um.get_api
um.get_api = _fake_cmt_get_api151
try:
    check("خواندن کامنت یک کاربر UM از روتر",
          um.get_user_comment(server_id, "vpn151um") == "کامنت UM روی روتر")
    check("خواندن کامنت کاربر PPP از روتر",
          um.get_user_comment(server_id, "vpn151ppp") == "کامنت PPP روی روتر")
    check("کاربر ناموجود کامنت None می‌دهد",
          um.get_user_comment(server_id, "vpn151xx") is None)
    _all151 = um.get_all_user_comments(server_id)
    check("نقشه کامنت همه کاربران ساخته می‌شود",
          _all151.get("vpn151um") == "کامنت UM روی روتر"
          and _all151.get("vpn151ppp") == "کامنت PPP روی روتر")
    check("ست کامنت روی UM اجرا می‌شود",
          um.set_user_comment(server_id, "vpn151um", "جدید151") is True
          and _cmt_fake151.um_users[0]["comment"] == "جدید151")
    check("ست کامنت روی PPP Secret اجرا می‌شود",
          um.set_user_comment(server_id, "vpn151ppp", "ppp151") is True
          and _cmt_fake151.secrets[0]["comment"] == "ppp151")
    _us151, _es151 = um.fetch_existing_users(server_id)
    _by151 = {u["username"]: u for u in _us151}
    check("fetch_existing_users کامنت UM و PPP را برمی‌گرداند",
          _by151["vpn151um"].get("comment") == "جدید151"
          and _by151["vpn151ppp"].get("comment") == "ppp151")
    um.create_user(server_id, "vpn151new", "pw151", "prof151", 2, comment="سلام151")
    check("ساخت کاربر با کامنت روی روتر ذخیره می‌شود",
          any(u.get("comment") == "سلام151" for u in _cmt_fake151.um_users))
finally:
    um.get_api = _old_ga151

_root151 = os.path.join(os.path.dirname(__file__), "..")
def _read151(rel):
    with open(os.path.join(_root151, rel), encoding="utf-8") as f:
        return f.read()
check("ستون comment در مدل و مهاجرت SQLite/PostgreSQL هست",
      "comment: Mapped[str]" in _read151("app/models.py")
      and _read151("app/database.py").count('"comment": "TEXT"') == 2)
check("کارت اکانت کامنت را برمی‌گرداند",
      '"comment": str(getattr(a, "comment"' in _read151("app/services/admin_service.py"))
check("صفحه اکانت دکمه و فلو ثبت کامنت دارد",
      "adm:acccomment:" in _read151("app/bot/admin_handlers.py")
      and "adm_acc_comment" in _read151("app/bot/admin_handlers.py")
      and "💬 کامنت:" in _read151("app/bot/admin_handlers.py"))
check("سینک دوره‌ای کامنت‌ها را دوطرفه می‌کند",
      "get_all_user_comments(server_id)" in _read151("app/scheduler/jobs.py")
      and "um.set_user_comment(server_id" in _read151("app/scheduler/jobs.py"))
check("ایمپورت، کامنت MikroTik را در اکانت ربات ذخیره می‌کند",
      'comment=str(m.get("comment")' in _read151("app/services/provisioning.py")
      and 'comment=str(item.get("comment")' in _read151("app/services/provisioning.py"))
print("== نمایش کامنت اکانت در اعلان رسید تمدید (نسخه 1.3.152) ==")
_pr152 = admin_service.create_product({
    "name": "Receipt152Prod", "price": 333000, "duration_days": 30,
    "volume_bytes": 1024 ** 3})
with SessionLocal() as _db152:
    _u152 = User(telegram_id=8881520, first_name="Renew152", username="renew152", status="active")
    _db152.add(_u152); _db152.flush(); _u152_id = _u152.id
    _a152 = UserAccount(user_id=_u152_id, username="vpn152acc", password_encrypted="",
                        server_id=server_id, status="active", is_imported=True,
                        volume_limit_bytes=10 * 1024 ** 3,
                        comment="مشتری VIP — تمدید ماهانه ۱۵۲")
    _db152.add(_a152); _db152.flush(); _a152_id = _a152.id; _db152.commit()
_o152 = orders.create_order(_u152_id, _pr152.id, "card", server_id=server_id,
                            account_id=_a152_id, idempotency_key="v152-receipt-cmt")
_bot152 = _AMock()
_upd152 = _NS(
    message=_NS(photo=[_NS(file_id="FID152")], from_user=_NS(id=8881520),
                reply_text=_AMock()),
    effective_user=_NS(id=8881520))
_ctx152 = _NS(user_data={}, bot=_bot152)
_asyncio.run(_bot_main.receipt_handler(_upd152, _ctx152))
_sent152 = [c.kwargs.get("text", "") for c in _bot152.send_message.await_args_list]
check("اعلان رسید تمدید: کامنت اکانت در پیام مدیر هست",
      any("مشتری VIP — تمدید ماهانه ۱۵۲" in t and "💬 کامنت اکانت" in t for t in _sent152))
_root152 = os.path.join(os.path.dirname(__file__), "..")
def _read152(rel):
    with open(os.path.join(_root152, rel), encoding="utf-8") as f:
        return f.read()
check("اعلان رسید: کامنت از دیتابیس می‌آید و برایش به MikroTik وصل نمی‌شود (1.3.179)",
      "💬 کامنت اکانت" in _read152("app/bot/main.py")
      and "refresh_account_comment" not in _read152("app/bot/main.py"))
check("فهرست رسیدهای در انتظار مدیر کامنت اکانت را نشان می‌دهد",
      "💬 کامنت:" in _read152("app/bot/admin_handlers.py")
      and "_cmt_part152" in _read152("app/bot/admin_handlers.py"))
print("== کامنت مستقیم روی کاربر MikroTik از لیست کاربران (نسخه 1.3.153) ==")
with SessionLocal() as _db153:
    _db153.add(User(telegram_id=888153, first_name="Cmt153"))
    _db153.commit()
    _u153_id = _db153.query(User).filter_by(telegram_id=888153).first().id
    _a153 = UserAccount(user_id=_u153_id, username="vpn153acc", password_encrypted="",
                        server_id=server_id, status="active", is_imported=True,
                        volume_limit_bytes=10 * 1024 ** 3, comment="")
    _db153.add(_a153); _db153.commit()
    _a153_id = _a153.id
_mt153 = {"vpn153only": "", "vpn153acc": ""}
_pushed153 = []
_old_guc153 = provisioning.um.get_user_comment
_old_suc153 = provisioning.um.set_user_comment
provisioning.um.get_user_comment = lambda sid, uname: _mt153.get(str(uname).strip())
def _suc153(sid, uname, comment):
    _pushed153.append((str(uname), str(comment)))
    _mt153[str(uname)] = str(comment)
    return True
provisioning.um.set_user_comment = _suc153
try:
    _r153a = provisioning.set_server_user_comment_for_admin(
        server_id, "vpn153only", "یادداشت فقط میکروتیک ۱۵۳")
    check("کاربر فقط-MikroTik (بدون اکانت ربات): کامنت مستقیم روی سرور اضافه شد",
          _r153a["pushed"] is True and _r153a["account_id"] is None
          and ("vpn153only", "یادداشت فقط میکروتیک ۱۵۳") in _pushed153)
    _r153b = provisioning.set_server_user_comment_for_admin(
        server_id, "vpn153acc", "یادداشت اکانت ۱۵۳")
    with SessionLocal() as _db153b:
        _c153b = _db153b.get(UserAccount, _a153_id).comment
    check("کاربر دارای اکانت ربات: کامنت هم روی MikroTik رفت هم در ربات ذخیره شد",
          _r153b["pushed"] is True and _r153b["account_id"] == _a153_id
          and _c153b == "یادداشت اکانت ۱۵۳")
    _mt153["vpn153acc"] = "کامنت سرور ۱۵۳"
    _pushed153.clear()
    _r153c = provisioning.set_server_user_comment_for_admin(
        server_id, "vpn153acc", "متن مدیر")
    check("نسخه 1.3.179: از لیست هم متن مدیر در ربات و روی MikroTik ثبت می‌شود",
          _r153c["source"] == "bot" and _r153c["comment"] == "متن مدیر"
          and ("vpn153acc", "متن مدیر") in _pushed153)
    _r153d = provisioning.set_server_user_comment_for_admin(server_id, "vpn153acc", "-")
    with SessionLocal() as _db153d:
        _c153d = _db153d.get(UserAccount, _a153_id).comment
    check("ارسال «-» از لیست: کامنت MikroTik و ربات پاک می‌شود",
          ("vpn153acc", "") in _pushed153 and _c153d == "")
finally:
    provisioning.um.get_user_comment = _old_guc153
    provisioning.um.set_user_comment = _old_suc153
_root153 = os.path.join(os.path.dirname(__file__), "..")
def _read153(rel):
    with open(os.path.join(_root153, rel), encoding="utf-8") as f:
        return f.read()
_src153 = _read153("app/bot/admin_handlers.py")
check("دکمه 💬 کامنت در هر دو لیست کاربران MikroTik هست",
      '"💬 کامنت", f"adm:mktcmt:' in _src153
      and '"💬 کامنت", f"adm:allmktcmt:' in _src153)
check("کال‌بک و فلو ثبت کامنت از لیست‌ها برقرار است",
      "_mkt_comment_prompt_admin" in _src153
      and "_allmkt_comment_prompt_admin" in _src153
      and '"adm_mkt_comment"' in _src153)
check("بودجه دکمه‌های نمای یکجا با دکمه کامنت به‌روز شده است",
      '_nb = 3 if items[_bj].get("bot_account_id") else 2' in _src153)
print("== خواندن کامنت از MikroTik در همه مسیرها (نسخه 1.3.154) ==")
_root154 = os.path.join(os.path.dirname(__file__), "..")
def _read154(rel):
    with open(os.path.join(_root154, rel), encoding="utf-8") as f:
        return f.read()
check("صفحه اکانت کامنت را از دیتابیس می‌خواند؛ خواندن لحظه‌ای از MikroTik حذف شده (1.3.179)",
      "refresh_account_comment, acc_id" not in _read154("app/bot/admin_handlers.py")
      and 'if not c.get("comment")' not in _read154("app/bot/admin_handlers.py"))
check("اعلان رسید تمدید کامنت را از دیتابیس می‌خواند (1.3.179)",
      "refresh_account_comment" not in _read154("app/bot/main.py")
      and "and not _acc_cmt152" not in _read154("app/bot/main.py"))
check("فهرست‌های MikroTik کامنت زنده سرور را می‌خوانند و در ربات ذخیره می‌کنند",
      '_cmt_updates151' in _read154("app/services/provisioning.py")
      and '"comment": str(u.get("comment") or "")' in _read154("app/mikrotik/user_manager.py"))
print("== درخواست تأیید مدیریت مستقیم از نتیجه جستجو (نسخه 1.3.155) ==")
with SessionLocal() as _db155:
    _db155.add(User(telegram_id=888155, first_name="Finder155"))
    _db155.commit()
    _u155_id = _db155.query(User).filter_by(telegram_id=888155).first().id
    _a155 = UserAccount(user_id=None, username="vpn155found", password_encrypted="",
                        server_id=server_id, status="active", is_imported=True,
                        volume_limit_bytes=10 * 1024 ** 3)
    _db155.add(_a155); _db155.commit()
    _a155_id = _a155.id
_upd155, _q155 = _fake_cb("claim", tg=888155)
_ctx155 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_text(_upd155, _ctx155, {"kind": "claim_username"}, "vpn155found"))
_155cbs = _markup_cbs(_upd155.message.reply_text.call_args.kwargs.get("reply_markup"))
check("نتیجه جستجو دکمه درخواست تأیید مدیریت دارد",
      f"claimpick:{_a155_id}" in _155cbs and f"claimidv:{_a155_id}" in _155cbs)
_upd155b, _q155b = _fake_cb(f"claimidv:{_a155_id}", tg=888155)
_ctx155b = _NS(user_data={}, bot=_AMock())
_asyncio.run(_usr_h.handle_callback(_upd155b, _ctx155b, f"claimidv:{_a155_id}", 888155))
_155txt = str(_q155b.edit_message_text.call_args.args[0])
with SessionLocal() as _db155c:
    _row155 = _db155c.get(UserAccount, _a155_id)
    _pend155 = provisioning.get_pending_identity_request(_a155_id)
check("دکمه تأیید مدیریت: اکانت ثبت و درخواست تأیید هویت همان لحظه ساخته شد",
      "درخواست تأیید مدیریت برای مدیر ارسال گردید" in _155txt
      and _row155.user_id == _u155_id and _row155.search_claimed
      and _pend155 is not None and _pend155["account_id"] == _a155_id)
_upd155c, _q155c = _fake_cb(f"claimidv:{_a155_id}", tg=888155)
_asyncio.run(_usr_h.handle_callback(_upd155c, _ctx155b, f"claimidv:{_a155_id}", 888155))
_155txt2 = str(_q155c.edit_message_text.call_args.args[0])
check("ضربه دوم روی تأیید مدیریت: درخواست تکراری ساخته نمی‌شود",
      "قبلاً ارسال شده" in _155txt2)
print("== اعداد فارسی + بازگشت درصدی تمدید بدون معرف به کیف پول (نسخه 1.3.156) ==")
check("en_digits ارقام فارسی و عربی را انگلیسی می‌کند",
      _common.en_digits("۱۲۳۴۵") == "12345" and _common.en_digits("١٢٣") == "123"
      and _common.en_digits("a۱۲b") == "a12b")
from app.models import WalletTransaction as _WT156
_pr156 = admin_service.create_product({
    "name": "Cashback156Prod", "price": 200000, "duration_days": 30,
    "volume_bytes": 1024 ** 3})
admin_service.set_setting("renewal_cashback_percent", "10")
with SessionLocal() as _db156:
    _db156.add(User(telegram_id=888156, first_name="NoRef156"))
    _db156.commit()
    _u156_id = _db156.query(User).filter_by(telegram_id=888156).first().id
    _a156 = UserAccount(user_id=_u156_id, username="vpn156acc", password_encrypted="",
                        server_id=server_id, status="active",
                        volume_limit_bytes=10 * 1024 ** 3)
    _db156.add(_a156); _db156.commit(); _a156_id = _a156.id
wallet.credit(_u156_id, 1_000_000, "gift", note="تست کش‌بک ۱۵۶")
_bal_before156 = wallet.get_balance(_u156_id)
_o156 = orders.create_order(_u156_id, _pr156.id, "wallet", server_id=server_id,
                            account_id=_a156_id, idempotency_key="v156-cashback")
orders.mark_paid(_o156.id)
orders.settle_commissions(_o156.id)  # فراخوانی دوباره: نباید دوباره واریز شود
with SessionLocal() as _db156b:
    _snap156 = _db156b.get(Order, _o156.id).commission_snapshot or {}
    _cb_count156 = (_db156b.query(_WT156)
                    .filter_by(ref_type="renewal_cashback", ref_id=_o156.id).count())
_bal_after156 = wallet.get_balance(_u156_id)
check("تمدید بدون معرف: درصد در اسنپ‌شات و یک‌بار به کیف پول واریز شد (Idempotent)",
      float(_snap156.get("renewal_cashback_percent") or 0) == 10.0
      and int(_snap156.get("renewal_cashback_amount") or 0) == 20000
      and _cb_count156 == 1 and _bal_after156 - _bal_before156 == 20000)
with SessionLocal() as _db156c:
    _db156c.add(User(telegram_id=888157, first_name="Ref156"))
    _db156c.commit()
    _ref156_id = _db156c.query(User).filter_by(telegram_id=888157).first().id
    _db156c.add(User(telegram_id=888158, first_name="WithRef156", referrer_id=_ref156_id))
    _db156c.commit()
    _u156b_id = _db156c.query(User).filter_by(telegram_id=888158).first().id
    _a156b = UserAccount(user_id=_u156b_id, username="vpn156accb", password_encrypted="",
                         server_id=server_id, status="active",
                         volume_limit_bytes=10 * 1024 ** 3)
    _db156c.add(_a156b); _db156c.commit(); _a156b_id = _a156b.id
_o156b = orders.create_order(_u156b_id, _pr156.id, "wallet", server_id=server_id,
                             account_id=_a156b_id, idempotency_key="v156-cashback-ref")
orders.mark_paid(_o156b.id)
_o156c = orders.create_order(_u156_id, _pr156.id, "wallet", server_id=server_id,
                             idempotency_key="v156-cashback-first")
orders.mark_paid(_o156c.id)
with SessionLocal() as _db156d:
    _cb_ref156 = (_db156d.query(_WT156)
                  .filter_by(ref_type="renewal_cashback", ref_id=_o156b.id).count())
    _cb_first156 = (_db156d.query(_WT156)
                    .filter_by(ref_type="renewal_cashback", ref_id=_o156c.id).count())
check("کاربر دارای معرف و خرید اول: کش‌بک تمدید تعلق نمی‌گیرد",
      _cb_ref156 == 0 and _cb_first156 == 0)
_root156 = os.path.join(os.path.dirname(__file__), "..")
def _read156(rel):
    with open(os.path.join(_root156, rel), encoding="utf-8") as f:
        return f.read()
check("ورودی‌های عددی کاربر و مدیر ارقام فارسی را می‌گیرند",
      "common.en_digits(text)" in _read156("app/bot/user_handlers.py")
      and "common.en_digits(str(raw))" in _read156("app/bot/admin_handlers.py"))
check("درصد کش‌بک در تنظیمات پنل و مانده کیف پول در اعلان/لیست رسید هست",
      "adm:setcard:renewal_cashback_percent" in _read156("app/bot/admin_handlers.py")
      and "مانده کیف پول خریدار" in _read156("app/bot/main.py")
      and "مانده کیف پول:" in _read156("app/bot/admin_handlers.py"))
admin_service.set_setting("renewal_cashback_percent", "0")
print("== لینک دعوت استاندارد + هدیه رزرو معرف (نسخه 1.3.157) ==")
from app.models import AuditLog as _AL157
with SessionLocal() as _db157:
    _db157.add(User(telegram_id=888170, first_name="Inviter157"))
    _db157.add(User(telegram_id=888171, first_name="Invitee157"))
    _db157.commit()
    _inviter157_id = _db157.query(User).filter_by(telegram_id=888170).first().id
    _invitee157_id = _db157.query(User).filter_by(telegram_id=888171).first().id
_ref_ok157 = referral_svc.set_referrer_by_telegram_id(_invitee157_id, 888170)
with SessionLocal() as _db157b:
    _invitee_row157 = _db157b.get(User, _invitee157_id)
check("معرف از لینک دعوت (payload تلگرامی) ثبت می‌شود؛ تکراری/خودارجاعی رد می‌شود",
      _ref_ok157 is True and _invitee_row157.referrer_id == _inviter157_id
      and referral_svc.set_referrer_by_telegram_id(_invitee157_id, 888170) is False
      and referral_svc.set_referrer_by_telegram_id(_inviter157_id, 888170) is False)
_gift_prod157 = admin_service.create_product({
    "name": "InviteGift30x30", "price": 150000, "duration_days": 30,
    "volume_bytes": 30 * 1024 ** 3})
_buy_prod157 = admin_service.create_product({
    "name": "InviteBuy157", "price": 100000, "duration_days": 30,
    "volume_bytes": 1024 ** 3})
admin_service.set_setting("referral_renewal_gift_every", "3")
with SessionLocal() as _db157c:
    _db157c.add(User(telegram_id=888180, first_name="GiftRef157"))
    _db157c.commit()
    _gref157_id = _db157c.query(User).filter_by(telegram_id=888180).first().id
    _gacc157 = UserAccount(user_id=_gref157_id, username="vpngiftref", password_encrypted="",
                           server_id=server_id, status="active",
                           volume_limit_bytes=10 * 1024 ** 3)
    _db157c.add(_gacc157); _db157c.commit(); _gacc157_id = _gacc157.id
_sent157 = []
_old_send157 = orders._send_telegram_text157
orders._send_telegram_text157 = lambda tg, txt: _sent157.append((tg, txt))
try:
    _inv_ids157, _inv_acc157 = [], []
    for _i157 in range(5):
        with SessionLocal() as _dbi157:
            _uu157 = User(telegram_id=888190 + _i157, first_name=f"Inv{_i157}",
                          referrer_id=_gref157_id)
            _dbi157.add(_uu157); _dbi157.commit()
            _inv_ids157.append(_uu157.id)
            _aa157 = UserAccount(user_id=_uu157.id, username=f"vpninv{_i157}",
                                 password_encrypted="", server_id=server_id,
                                 status="active", volume_limit_bytes=10 * 1024 ** 3)
            _dbi157.add(_aa157); _dbi157.commit()
            _inv_acc157.append(_aa157.id)
    for _i157 in range(5):
        _o157 = orders.create_order(_inv_ids157[_i157], _buy_prod157.id, "wallet",
                                    server_id=server_id,
                                    idempotency_key=f"v157-buy{_i157}")
        orders.mark_paid(_o157.id)
        if _i157 == 3:
            with SessionLocal() as _dbm157:
                _mid157 = _dbm157.get(UserAccount, _gacc157_id).reserve_product_id
            check("قبل از پنجمین خرید دعوت‌شده هدیه‌ای داده نشده است", _mid157 is None)
    with SessionLocal() as _dbf157:
        _racc157 = _dbf157.get(UserAccount, _gacc157_id)
        _gifts157 = [g for g in _dbf157.query(_AL157).filter_by(action="invite_gift_granted").all()
                     if (g.detail or {}).get("referrer_user_id") == _gref157_id]
    check("بعد از ۵ خرید دعوت‌شده: پلن ۳۰ گیگ رایگان در رزرو معرف فعال و اعلان هدیه ارسال شد",
          _racc157.reserve_product_id is not None
          and _racc157.reserve_duration_days == 30
          and _racc157.reserve_volume_bytes == 30 * 1024 ** 3
          and len(_gifts157) == 1
          and (_gifts157[0].detail or {}).get("kind") == "purchases"
          and any(tg == 888180 and "هدیه دعوت‌های شما" in txt for tg, txt in _sent157))
    with SessionLocal() as _dbr157:
        _dbr157.get(UserAccount, _gacc157_id).reserve_product_id = None
        _dbr157.commit()
    for _i157 in range(3):
        _o157r = orders.create_order(_inv_ids157[_i157], _buy_prod157.id, "wallet",
                                     server_id=server_id, account_id=_inv_acc157[_i157],
                                     idempotency_key=f"v157-renew{_i157}")
        orders.mark_paid(_o157r.id)
    with SessionLocal() as _dbr2_157:
        _racc157b = _dbr2_157.get(UserAccount, _gacc157_id)
        _rgifts157 = [g for g in _dbr2_157.query(_AL157).filter_by(action="invite_gift_granted").all()
                      if (g.detail or {}).get("referrer_user_id") == _gref157_id
                      and (g.detail or {}).get("kind") == "renewals"]
    check("با رسیدن مجموع تمدید دعوت‌شده‌ها به آستانه (تنظیم‌پذیر)، هدیه دوباره به معرف داده شد",
          _racc157b.reserve_product_id is not None and len(_rgifts157) == 1
          and int((_rgifts157[0].detail or {}).get("milestone") or 0) == 3)
finally:
    orders._send_telegram_text157 = _old_send157
    admin_service.set_setting("referral_renewal_gift_every", "15")
_root157 = os.path.join(os.path.dirname(__file__), "..")
def _read157(rel):
    with open(os.path.join(_root157, rel), encoding="utf-8") as f:
        return f.read()
check("همه لینک‌های دعوت با فرمت استاندارد ref_ ساخته می‌شوند و دکمه تنظیم عدد ۱۵ هست",
      "?start=ref_{tg_id}" in _read157("app/bot/user_handlers.py")
      and "?start=ref_{seller.telegram_id}" in _read157("app/bot/user_handlers.py")
      and "?start=ref_{s.telegram_id}" in _read157("app/bot/admin_handlers.py")
      and "start=ref=" not in _read157("app/bot/user_handlers.py")
      and "start=ref=" not in _read157("app/bot/admin_handlers.py")
      and "adm:setcard:referral_renewal_gift_every" in _read157("app/bot/admin_handlers.py"))
print("== قابل کپی شدن لینک دعوت کاربر (نسخه 1.3.158) ==")
_upd158, _q158 = _fake_cb("referral", tg=888012)
_ctx158 = _NS(user_data={}, bot=_AMock())
_ctx158.bot.get_me = _AMock(return_value=_NS(username="TestBot"))
_asyncio.run(_usr_h.handle_callback(_upd158, _ctx158, "referral", 888012))
_158args = _q158.edit_message_text.call_args
_158txt = str(_158args.args[0])
_158kb = _158args.kwargs.get("reply_markup")
_158copies = [b.copy_text.text for _row158 in _158kb.inline_keyboard for b in _row158
              if getattr(b, "copy_text", None)]
check("لینک دعوت کاربر داخل <code> است و دکمه «📋 کپی لینک دعوت» دارد",
      "<code>https://t.me/TestBot?start=ref_888012</code>" in _158txt
      and _158copies == ["https://t.me/TestBot?start=ref_888012"]
      and _158args.kwargs.get("parse_mode") == "HTML")
print("== تعیین معرف کاربر از پنل مدیریت (نسخه 1.3.159) ==")
with SessionLocal() as _db159:
    _db159.add(User(telegram_id=888210, first_name="RefA159", username="reftg159"))
    _db159.add(User(telegram_id=888211, first_name="UserB159", username="userb159"))
    _db159.add(User(telegram_id=888212, first_name="UserC159", username="userc159"))
    _db159.commit()
    _ua159_id = _db159.query(User).filter_by(telegram_id=888210).first().id
    _ub159_id = _db159.query(User).filter_by(telegram_id=888211).first().id
    _uc159_id = _db159.query(User).filter_by(telegram_id=888212).first().id
_found159 = referral_svc.find_user_for_admin_ref("888210")
_found159b = referral_svc.find_user_for_admin_ref("@reftg159", exclude_user_id=_ub159_id)
_ok159a, _msg159a = referral_svc.admin_set_referrer(_ub159_id, _ua159_id, 111)
_card159 = admin_service.get_user_card(_ub159_id)
check("مدیر معرف کاربر را تعیین کرد و در کارت کاربر نمایش داده می‌شود",
      _found159 is not None and _found159.id == _ua159_id
      and _found159b is not None and _found159b.id == _ua159_id
      and _ok159a and (_card159.get("referrer") or {}).get("telegram_id") == 888210)
_ok_self159, _ = referral_svc.admin_set_referrer(_ua159_id, _ua159_id, 111)
_ok_cycle159, _ = referral_svc.admin_set_referrer(_ua159_id, _ub159_id, 111)
check("خودارجاعی و چرخه معرف رد می‌شود",
      _ok_self159 is False and _ok_cycle159 is False)
_ok_clear159, _msg159c = referral_svc.admin_set_referrer(_ub159_id, None, 111)
with SessionLocal() as _db159b:
    _brow159 = _db159b.get(User, _ub159_id)
    _aud159 = (_db159b.query(_AL157)
               .filter_by(entity="user", entity_id=_ub159_id).count())
check("پاک‌کردن معرف از پنل مدیریت انجام و در لاگ ثبت شد",
      _ok_clear159 and _brow159.referrer_id is None and _aud159 >= 2)
_upd159, _q159 = _fake_cb(f"adm:userref:{_ub159_id}", tg=111)
_ctx159 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd159, _ctx159, f"adm:userref:{_ub159_id}", 111))
_159state = _ctx159.user_data.get("state") or {}
_159prompt = str(_q159.edit_message_text.call_args.args[0])
check("دکمه «تعیین معرف» در کارت کاربر فلو تعیین معرف را باز می‌کند",
      _159state.get("kind") == "adm_user_referrer" and "معرف فعلی" in _159prompt
      and "adm:userref:" in _read157("app/bot/admin_handlers.py"))
_upd159b = _NS(message=_NS(text="۸۸۸۲۱۰", reply_text=_AMock()), effective_user=_NS(id=111))
_asyncio.run(_adm_h.handle_text(_upd159b, _ctx159, _ctx159.user_data["state"], "۸۸۸۲۱۰"))
with SessionLocal() as _db159z:
    _brow159z = _db159z.get(User, _ub159_id)
check("تعیین معرف از پنل با آیدی تلگرام فارسی هم انجام شد",
      _brow159z.referrer_id == _ua159_id)
print("== جستجوی کاربر در تعیین معرف + ارقام فارسی در کل ربات (نسخه 1.3.160) ==")
with SessionLocal() as _db160:
    _db160.add(User(telegram_id=888240, first_name="Target160", username="target160"))
    _db160.add(User(telegram_id=888241, first_name="RefSearchA160", username="refsearcha160"))
    _db160.add(User(telegram_id=888242, first_name="RefSearchB160", username="refsearchb160"))
    _db160.commit()
    _t160_id = _db160.query(User).filter_by(telegram_id=888240).first().id
    _b160_id = _db160.query(User).filter_by(telegram_id=888242).first().id
_srch160 = referral_svc.search_users_for_ref("refsearchb", exclude_user_id=_t160_id)
check("جستجوی بخشی از نام کاربر برای انتخاب معرف کار می‌کند",
      [c["id"] for c in _srch160] == [_b160_id])
_ctx160 = _NS(user_data={"state": {"kind": "adm_user_referrer", "user_id": _t160_id}},
              bot=_AMock())
_upd160 = _NS(message=_NS(text="refsearchb", reply_text=_AMock()),
              effective_user=_NS(id=111))
_asyncio.run(_adm_h.handle_text(_upd160, _ctx160, _ctx160.user_data["state"], "refsearchb"))
_160cbs = _markup_cbs(_upd160.message.reply_text.call_args.kwargs.get("reply_markup"))
check("متن جستجو در تعیین معرف، لیست انتخاب کاربر نشان می‌دهد",
      f"adm:refpick:{_t160_id}:{_b160_id}" in _160cbs)
_upd160b, _q160b = _fake_cb(f"adm:refpick:{_t160_id}:{_b160_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(
    _upd160b, _NS(user_data={}, bot=_AMock()),
    f"adm:refpick:{_t160_id}:{_b160_id}", 111))
with SessionLocal() as _db160b:
    _trow160 = _db160b.get(User, _t160_id)
check("انتخاب از لیست جستجو معرف کاربر را تعیین کرد", _trow160.referrer_id == _b160_id)
with SessionLocal() as _db160c:
    _db160c.add(User(telegram_id=888250, first_name="FaDigits160"))
    _db160c.commit()
_upd160c = _NS(message=_NS(text="۵۰۰۰۰", reply_text=_AMock()),
               effective_user=_NS(id=888250))
_ctx160c = _NS(user_data={"state": {"kind": "charge_amount"}}, bot=_AMock())
_asyncio.run(_bot_main.text_handler(_upd160c, _ctx160c))
_160ctxt = str(_upd160c.message.reply_text.call_args.args[0])
check("عدد فارسی در کل ربات مثل انگلیسی قبول می‌شود (شارژ کیف پول با رقم فارسی)",
      "شماره سفارش" in _160ctxt and "باید عدد باشد" not in _160ctxt)
print("== دکمه جستجوی کاربر در صفحه تعیین معرف (نسخه 1.3.161) ==")
with SessionLocal() as _db161:
    _a160_id = _db161.query(User).filter_by(telegram_id=888241).first().id
_upd161, _q161 = _fake_cb(f"adm:userref:{_t160_id}", tg=111)
_ctx161 = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd161, _ctx161, f"adm:userref:{_t160_id}", 111))
_161cbs = _markup_cbs(_q161.edit_message_text.call_args.kwargs.get("reply_markup"))
check("صفحه تعیین معرف دکمه «🔍 جستجوی کاربر» دارد",
      f"adm:refsearch:{_t160_id}" in _161cbs)
_upd161b, _q161b = _fake_cb(f"adm:refsearch:{_t160_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd161b, _ctx161, f"adm:refsearch:{_t160_id}", 111))
_161state = _ctx161.user_data.get("state") or {}
check("دکمه جستجو فلو جستجوی کاربر را باز می‌کند",
      _161state.get("kind") == "adm_user_ref_search")
_upd161c = _NS(message=_NS(text="refsearcha", reply_text=_AMock()),
               effective_user=_NS(id=111))
_asyncio.run(_adm_h.handle_text(_upd161c, _ctx161, _ctx161.user_data["state"], "refsearcha"))
_161cbs2 = _markup_cbs(_upd161c.message.reply_text.call_args.kwargs.get("reply_markup"))
check("نتیجه جستجو با دکمه انتخاب معرف نمایش داده می‌شود",
      f"adm:refpick:{_t160_id}:{_a160_id}" in _161cbs2)
print("== جستجو و انتخاب معرف توسط کاربر + قفل تغییر معرف (نسخه 1.3.162) ==")
with SessionLocal() as _db162:
    _db162.add(User(telegram_id=888260, first_name="PickerRef160", username="pickerref160"))
    _db162.add(User(telegram_id=888261, first_name="PickUser160", username="pickuser160"))
    _db162.add(User(telegram_id=888262, first_name="NoRefYet160", username="norefyet160"))
    _db162.commit()
    _cand162_id = _db162.query(User).filter_by(telegram_id=888260).first().id
    _pu162_id = _db162.query(User).filter_by(telegram_id=888261).first().id
_ctx162 = _NS(user_data={"state": {"kind": "ref_ask"}}, bot=_AMock())
_upd162 = _NS(message=_NS(text="pickerref", reply_text=_AMock()),
              effective_user=_NS(id=888261))
_asyncio.run(_usr_h.handle_text(_upd162, _ctx162, _ctx162.user_data["state"], "pickerref"))
_162cbs = _markup_cbs(_upd162.message.reply_text.call_args.kwargs.get("reply_markup"))
check("کاربر با جستجو در کاربران معرفش را از لیست انتخاب می‌کند",
      "refpick:888260" in _162cbs)
_upd162b, _q162b = _fake_cb("refpick:888260", tg=888261)
_asyncio.run(_usr_h.handle_callback(_upd162b, _NS(user_data={}, bot=_AMock()),
                                    "refpick:888260", 888261))
with SessionLocal() as _db162b:
    _pu162_row = _db162b.get(User, _pu162_id)
check("انتخاب از لیست جستجو معرف کاربر را ثبت کرد",
      _pu162_row.referrer_id == _cand162_id)
_ctx162c = _NS(user_data={"state": {"kind": "ref_ask"}}, bot=_AMock())
_upd162c = _NS(message=_NS(text="@pickerref160", reply_text=_AMock()),
               effective_user=_NS(id=888261))
_asyncio.run(_usr_h.handle_text(_upd162c, _ctx162c, _ctx162c.user_data["state"],
                                "@pickerref160"))
_162ctxt = str(_upd162c.message.reply_text.call_args.args[0])
_upd162d, _q162d = _fake_cb("refpick:888262", tg=888261)
_asyncio.run(_usr_h.handle_callback(_upd162d, _NS(user_data={}, bot=_AMock()),
                                    "refpick:888262", 888261))
with SessionLocal() as _db162d:
    _pu162_row2 = _db162d.get(User, _pu162_id)
check("کاربر نمی‌تواند معرفش را عوض کند (فقط مدیریت)",
      "قبلاً ثبت شده" in _162ctxt and "فقط توسط مدیریت" in _162ctxt
      and _pu162_row2.referrer_id == _cand162_id)
_upd162e, _q162e = _fake_cb("referral", tg=888262)
_ctx162e = _NS(user_data={}, bot=_AMock())
_ctx162e.bot.get_me = _AMock(return_value=_NS(username="TestBot"))
_asyncio.run(_usr_h.handle_callback(_upd162e, _ctx162e, "referral", 888262))
_162ecbs = _markup_cbs(_q162e.edit_message_text.call_args.kwargs.get("reply_markup"))
_upd162f, _q162f = _fake_cb("referral", tg=888261)
_ctx162f = _NS(user_data={}, bot=_AMock())
_ctx162f.bot.get_me = _AMock(return_value=_NS(username="TestBot"))
_asyncio.run(_usr_h.handle_callback(_upd162f, _ctx162f, "referral", 888261))
_162fcbs = _markup_cbs(_q162f.edit_message_text.call_args.kwargs.get("reply_markup"))
check("پنل معرفی: کاربر بدون معرف دکمه «ثبت معرف من» دارد، دارای معرف ندارد",
      "setref" in _162ecbs and "setref" not in _162fcbs)
print("== جستجوی معرف در کاربران میکروتیک (نام اکانت) (نسخه 1.3.163) ==")
with SessionLocal() as _db163:
    _db163.add(User(telegram_id=888270, first_name="Owner163", username="owner163"))
    _db163.add(User(telegram_id=888271, first_name="Target163", username="target163"))
    _db163.add(User(telegram_id=888272, first_name="Picker163", username="picker163"))
    _db163.commit()
    _owner163_id = _db163.query(User).filter_by(telegram_id=888270).first().id
    _target163_id = _db163.query(User).filter_by(telegram_id=888271).first().id
    _picker163_id = _db163.query(User).filter_by(telegram_id=888272).first().id
    _db163.add(UserAccount(user_id=_owner163_id, username="vpnowner270",
                           password_encrypted="", server_id=server_id, status="active",
                           volume_limit_bytes=10 * 1024 ** 3))
    _db163.add(UserAccount(user_id=None, username="vpnorphan270",
                           password_encrypted="", server_id=server_id, status="active",
                           is_imported=True, volume_limit_bytes=10 * 1024 ** 3))
    _db163.commit()
_srch163 = referral_svc.search_users_for_ref("vpnowner270", exclude_user_id=_target163_id)
_srch163p = referral_svc.search_users_for_ref("vpnowner", exclude_user_id=_target163_id)
_srch163o = referral_svc.search_users_for_ref("vpnorphan270", exclude_user_id=_target163_id)
_found163 = referral_svc.find_user_for_admin_ref("vpnowner270", exclude_user_id=_target163_id)
check("جستجوی معرف نام اکانت میکروتیک را پیدا و صاحبش را برمی‌گرداند",
      [c["id"] for c in _srch163] == [_owner163_id]
      and [c["id"] for c in _srch163p] == [_owner163_id]
      and _found163 is not None and _found163.id == _owner163_id
      and _srch163o == [])
# مسیر پنل مدیریت: نام اکانت میکروتیک مستقیم معرف کاربر هدف می‌شود
_ctx163 = _NS(user_data={"state": {"kind": "adm_user_referrer", "user_id": _target163_id}},
              bot=_AMock())
_upd163 = _NS(message=_NS(text="vpnowner270", reply_text=_AMock()),
              effective_user=_NS(id=111))
_asyncio.run(_adm_h.handle_text(_upd163, _ctx163, _ctx163.user_data["state"], "vpnowner270"))
with SessionLocal() as _db163b:
    _trow163 = _db163b.get(User, _target163_id)
check("مدیر با نام اکانت میکروتیک معرف کاربر را تعیین کرد",
      _trow163.referrer_id == _owner163_id)
# مسیر کاربر: بخشی از نام اکانت میکروتیک → لیست انتخاب صاحب اکانت
_ctx163c = _NS(user_data={"state": {"kind": "ref_ask"}}, bot=_AMock())
_upd163c = _NS(message=_NS(text="vpnowner", reply_text=_AMock()),
               effective_user=_NS(id=888272))
_asyncio.run(_usr_h.handle_text(_upd163c, _ctx163c, _ctx163c.user_data["state"], "vpnowner"))
_163ccbs = _markup_cbs(_upd163c.message.reply_text.call_args.kwargs.get("reply_markup"))
check("کاربر هم با نام اکانت میکروتیک معرفش را از لیست انتخاب می‌کند",
      "refpick:888270" in _163ccbs)
print("== جستجو در همه کاربران یکجا (ربات + میکروتیک زنده) (نسخه 1.3.164) ==")
with SessionLocal() as _db164:
    _owner164_id = _db164.query(User).filter_by(telegram_id=888270).first().id
    _target164_id = _db164.query(User).filter_by(telegram_id=888271).first().id
    _acc_owner164_id = _db164.query(UserAccount).filter_by(username="vpnowner270").first().id
    _acc_orphan164_id = _db164.query(UserAccount).filter_by(username="vpnorphan270").first().id
    _db164.add(User(telegram_id=888273, first_name="AdminReuse164", username="adminreuse164"))
    _db164.add(User(telegram_id=888274, first_name="UserPickMt164", username="userpickmt164"))
    _db164.commit()
    _reuse164_id = _db164.query(User).filter_by(telegram_id=888273).first().id
    _upick164_id = _db164.query(User).filter_by(telegram_id=888274).first().id
with SessionLocal() as _db164brand:
    _db164brand.add(UserAccount(user_id=None, username="vpnbrand270", password_encrypted="",
                                server_id=server_id, status="active", is_imported=True))
    _db164brand.commit()
    _acc_brand164_id = _db164brand.query(UserAccount).filter_by(username="vpnbrand270").first().id
_orig_fetch164 = um.fetch_existing_users
def _fake_fetch164(sid):
    raise AssertionError("search_all_users_for_ref نباید زنده از MikroTik بخواند (1.3.179)")
um.fetch_existing_users = _fake_fetch164
try:
    _res164a = referral_svc.search_all_users_for_ref("vpnbrand270", exclude_user_id=_target164_id)
    _res164b = referral_svc.search_all_users_for_ref("vpnorphan270", exclude_user_id=_target164_id)
    _res164c = referral_svc.search_all_users_for_ref("vpnowner270", exclude_user_id=_target164_id)
    check("جستجوی یکجا (دیتابیس): اکانت ایمپورت‌شده میکروتیک هم در نتایج می‌آید",
          [m["username"] for m in _res164a["mikrotik_users"]] == ["vpnbrand270"]
          and _res164a["mikrotik_users"][0]["account_id"] == _acc_brand164_id
          and [m["username"] for m in _res164b["mikrotik_users"]] == ["vpnorphan270"]
          and _res164b["mikrotik_users"][0]["account_id"] == _acc_orphan164_id
          and _res164c["mikrotik_users"] == []
          and any(c["id"] == _owner164_id for c in _res164c["bot_users"]))
    _upd164, _q164 = _fake_cb(f"adm:refpickmt:{_target164_id}:{server_id}:vpnbrand270", tg=111)
    _asyncio.run(_adm_h.handle_callback(
        _upd164, _NS(user_data={}, bot=_AMock()),
        f"adm:refpickmt:{_target164_id}:{server_id}:vpnbrand270", 111))
    with SessionLocal() as _db164b:
        _t164 = _db164b.get(User, _target164_id)
        _ph164 = _db164b.get(User, _t164.referrer_id) if _t164.referrer_id else None
    check("انتخاب کاربر میکروتیک: در کاربران ربات آورده شد و معرف تعیین گردید",
          _ph164 is not None and _ph164.telegram_id < 0
          and _ph164.first_name == "vpnbrand270")
    _ph_id164 = _ph164.id
    _ok164, _msg164r = referral_svc.admin_set_referrer_to_mikrotik_user(
        _reuse164_id, server_id, "vpnbrand270", 111)
    with SessionLocal() as _db164c:
        _p164 = _db164c.get(User, _reuse164_id)
        _ph_brand164 = (_db164c.query(User)
                        .filter(User.telegram_id < 0, User.first_name == "vpnbrand270").count())
    check("همان کاربر میکروتیک دوباره ساخته نمی‌شود (یک رکورد ربات برایش)",
          _ok164 and _p164.referrer_id == _ph_id164 and _ph_brand164 == 1)
    _ctx164 = _NS(user_data={"state": {"kind": "ref_ask"}}, bot=_AMock())
    _upd164c = _NS(message=_NS(text="vpnorphan270", reply_text=_AMock()),
                   effective_user=_NS(id=888274))
    _asyncio.run(_usr_h.handle_text(_upd164c, _ctx164, _ctx164.user_data["state"],
                                    "vpnorphan270"))
    _164ccbs = _markup_cbs(_upd164c.message.reply_text.call_args.kwargs.get("reply_markup"))
    _upd164d, _q164d = _fake_cb(f"refpickmt:{server_id}:vpnorphan270", tg=888274)
    _asyncio.run(_usr_h.handle_callback(
        _upd164d, _NS(user_data={}, bot=_AMock()),
        f"refpickmt:{server_id}:vpnorphan270", 888274))
    with SessionLocal() as _db164d:
        _u164 = _db164d.get(User, _upick164_id)
        _orphan_acc164 = _db164d.get(UserAccount, _acc_orphan164_id)
        _ph2_164 = _db164d.get(User, _u164.referrer_id) if _u164.referrer_id else None
    check("کاربر با جستجو معرف میکروتیکی انتخاب کرد و اکانتش به رکورد ربات او وصل شد",
          f"refpickmt:{server_id}:vpnorphan270" in _164ccbs
          and _ph2_164 is not None and _ph2_164.first_name == "vpnorphan270"
          and _orphan_acc164.user_id == _ph2_164.id)
finally:
    um.fetch_existing_users = _orig_fetch164


print("== بدون تخفیف مستقیم؛ بازگشت به کیف پول بعد از خرید + سؤال صریح کیف پول + جزئیات مالی رسید مدیر (نسخه 1.3.165) ==")
from pathlib import Path as _Path165
admin_service.set_setting("referral_enabled", "true")
admin_service.set_setting("referral_reward_percent", "10")
admin_service.set_setting("referral_discount_percent", "10")
with SessionLocal() as _db165:
    _ref165 = User(telegram_id=8883651, first_name="معرف۱۶۵")
    _db165.add(_ref165); _db165.flush()
    _buy165 = User(telegram_id=8883652, first_name="خریدار۱۶۵",
                   username="buyer165", referrer_id=_ref165.id, status="active")
    _db165.add(_buy165); _db165.commit()
    _ref165_id, _buy165_id = _ref165.id, _buy165.id
    _price165 = int(_db165.get(Product, product_id).price)
wallet.credit(_buy165_id, 50000, "gift", note="موجودی تست ۱۶۵")
_exp165 = int(_price165 * 10 / 100)
# ۱) سؤال صریح بله/نه در صفحه تأیید خرید و اعمال انتخاب کاربر
_upd165, _q165 = _fake_cb("x", tg=8883652)
_ctx165 = _NS(user_data={"buy_pid": product_id}, bot=_AMock())
_asyncio.run(_usr_h._show_confirm(_upd165, _ctx165))
_txt165 = str(_q165.edit_message_text.call_args.args[0])
_cbs165 = _markup_cbs(_q165.edit_message_text.call_args.kwargs.get("reply_markup"))
_upd165y, _q165y = _fake_cb("usewallet:yes", tg=8883652)
_asyncio.run(_usr_h.handle_callback(_upd165y, _ctx165, "usewallet:yes", 8883652))
_txt165y = str(_q165y.edit_message_text.call_args.args[0])
_upd165n, _q165n = _fake_cb("usewallet:no", tg=8883652)
_asyncio.run(_usr_h.handle_callback(_upd165n, _ctx165, "usewallet:no", 8883652))
_txt165n = str(_q165n.edit_message_text.call_args.args[0])
check("صفحه تأیید خرید صریح می‌پرسد از کیف پول کم کند؟ و بله/نه اعمال می‌شود",
      "usewallet:yes" in _cbs165 and "usewallet:no" in _cbs165
      and "از مبلغ خرید کم کنم؟" in _txt165
      and "پاسخ شما «بله» است" in _txt165y
      and "پاسخ شما «نه» است" in _txt165n
      and _ctx165.user_data.get("use_wallet_balance") is False)
# ۲) تخفیف مستقیم نیست: مبلغ کامل، واریز بازگشت/پاداش فقط پس از خرید موفق
_bal165_buy_pre = wallet.get_balance(_buy165_id)
_bal165_ref_pre = wallet.get_balance(_ref165_id)
_o165 = orders.create_order(_buy165_id, product_id, "wallet", server_id=server_id,
                            idempotency_key="v165-nodirect")
_snap165o = _o165.commission_snapshot or {}
_bal165_buy_mid = wallet.get_balance(_buy165_id)
orders.mark_paid(_o165.id)
check("خرید با معرف تخفیف مستقیم ندارد (مبلغ کامل) و هر دو مبلغ پس از خرید به کیف پول واریز می‌شود",
      _o165.amount == _price165
      and int(_snap165o.get("referral_discount_amount") or 0) == _exp165
      and _bal165_buy_mid == _bal165_buy_pre
      and wallet.get_balance(_buy165_id) == _bal165_buy_pre + _exp165
      and wallet.get_balance(_ref165_id) == _bal165_ref_pre + _exp165)
# ۳) اعلان رسید مدیر با کسر از کیف پول: بلوک جزئیات مالی کامل
_o165c = orders.create_order(_buy165_id, product_id, "card", server_id=server_id,
                             idempotency_key="v165-receipt-wallet")
orders.apply_wallet_deduction(_o165c.id, 20000)
_bot165 = _AMock()
_upd165r = _NS(message=_NS(photo=[_NS(file_id="FID165")],
                           from_user=_NS(id=8883652), reply_text=_AMock()),
               effective_user=_NS(id=8883652))
_asyncio.run(_bot_main.receipt_handler(_upd165r, _NS(user_data={}, bot=_bot165)))
_texts165 = [c.kwargs.get("text", "") for c in _bot165.send_message.await_args_list]
check("اعلان رسید مدیر (با کسر کیف پول) جزئیات مالی کامل دارد",
      any("جزئیات مالی سفارش" in t and _common.rial(_price165) in t
          and _common.rial(_price165 - 20000) in t
          and "کسر از کیف پول خریدار" in t and "مانده کیف پول خریدار" in t
          and "پس از تأیید رسید" in t for t in _texts165))
# ۴) رسید بدون کیف پول صریح است + متن پنل/تنظیمات ادعای تخفیف مستقیم نمی‌کند
_o165d = orders.create_order(_buy165_id, product_id, "card", server_id=server_id,
                             idempotency_key="v165-receipt-nowallet")
_bot165d = _AMock()
_upd165rd = _NS(message=_NS(photo=[_NS(file_id="FID165D")],
                            from_user=_NS(id=8883652), reply_text=_AMock()),
                effective_user=_NS(id=8883652))
_asyncio.run(_bot_main.receipt_handler(_upd165rd, _NS(user_data={}, bot=_bot165d)))
_texts165d = [c.kwargs.get("text", "") for c in _bot165d.send_message.await_args_list]
_src165u = _Path165("app/bot/user_handlers.py").read_text(encoding="utf-8")
_src165a = _Path165("app/bot/admin_handlers.py").read_text(encoding="utf-8")
check("رسید بدون کیف پول صریحاً عدم استفاده را می‌گوید و پنل/تنظیمات تخفیف مستقیم را وعده نمی‌دهند",
      any("از کیف پول استفاده نشده است" in t and _common.rial(_price165) in t
          for t in _texts165d)
      and "تخفیفی که دعوت‌شده‌های شما می‌گیرند" not in _src165u
      and "بازگشت به کیف پول دعوت‌شده" in _src165u
      and "بازگشت کیف پول خریدار با معرف" in _src165a
      and "تخفیف خریدار با معرف (٪)" not in _src165a)


print("== حالت نما (Preview): نمای کاربر و مدیر میانی فقط برای مدیر اصلی (نسخه 1.3.166) ==")
_txt166_main, _kb166_main = _adm_h._admin_home_content(111)
_cbs166_main = _markup_cbs(_kb166_main)
_txt166_mid, _kb166_mid = _adm_h._admin_home_content(2001)
_cbs166_mid = _markup_cbs(_kb166_mid)
_ctx166deny = _NS(user_data={}, bot=_AMock())
_upd166deny, _q166deny = _fake_cb("adm:pvselfuser", tg=2001)
_asyncio.run(_adm_h.handle_callback(_upd166deny, _ctx166deny, "adm:pvselfuser", 2001))
_upd166dm, _q166dm = _fake_cb("adm:pvdemo", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd166dm, _NS(user_data={}, bot=_AMock()), "adm:pvdemo", 111))
_txt166dm = str(_q166dm.edit_message_text.call_args.args[0])
_cbs166dm = _markup_cbs(_q166dm.edit_message_text.call_args.kwargs.get("reply_markup"))
check("در خانه پنل فقط یک دکمه «نمای دمو» است و هر چهار نما داخل آن‌اند؛ مدیر میانی وارد نمی‌شود",
      "adm:pvdemo" in _cbs166_main
      and not any(c in _cbs166_main for c in
                  ("adm:pvselfuser", "adm:pvusers", "adm:pvmidauto", "adm:pvmids"))
      and "نمای دمو" in _txt166dm
      and all(c in _cbs166dm for c in
              ("adm:pvselfuser", "adm:pvusers", "adm:pvmidauto", "adm:pvmids"))
      and not any(c.startswith("adm:pv") for c in _cbs166_mid)
      and "pv" not in _ctx166deny.user_data)
_upd166u, _q166u = _fake_cb(f"adm:pvu:{_buy94_id}", tg=111)
_ctx166u = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd166u, _ctx166u, f"adm:pvu:{_buy94_id}", 111))
_txt166u = str(_q166u.edit_message_text.call_args.args[0])
_cbs166u = _markup_cbs(_q166u.edit_message_text.call_args.kwargs.get("reply_markup"))
_pv166u = _ctx166u.user_data.get("pv") or {}
check("ورود به نمای کاربر مشخص: حالت نما ثبت و خانه کاربری با بنر و دکمه خروج نمایش داده می‌شود",
      _pv166u.get("kind") == "user" and _pv166u.get("tg") == 94102
      and _pv166u.get("real_tg") == 111
      and "حالت نما" in _txt166u and "pv:exit" in _cbs166u)
_upd166w, _q166w = _fake_cb("wallet", tg=111)
_asyncio.run(_usr_h.handle_callback(_upd166w, _ctx166u, "wallet", 94102))
_txt166w = str(_q166w.edit_message_text.call_args.args[0])
_upd166g, _q166g = _fake_cb("adm:pvselfuser", tg=111)
_ctx166g = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd166g, _ctx166g, "adm:pvselfuser", 111))
_txt166g = str(_q166g.edit_message_text.call_args.args[0])
_cbs166g = _markup_cbs(_q166g.edit_message_text.call_args.kwargs.get("reply_markup"))
check("در نمای کاربر صفحات واقعی کاربر با داده او باز می‌شود و نمای کلی (خودم) منوی ساده کاربری است",
      "کیف پول من" in _txt166w
      and (_ctx166g.user_data.get("pv") or {}).get("generic") is True
      and "حالت نما" in _txt166g and "pv:exit" in _cbs166g
      and not any(c.startswith("adm:") for c in _cbs166g)
      and "seller" not in _cbs166g)
_upd166m, _q166m = _fake_cb("adm:pvmidauto", tg=111)
_ctx166m = _NS(user_data={}, bot=_AMock())
_asyncio.run(_adm_h.handle_callback(_upd166m, _ctx166m, "adm:pvmidauto", 111))
_txt166m = str(_q166m.edit_message_text.call_args.args[0])
_cbs166m = _markup_cbs(_q166m.edit_message_text.call_args.kwargs.get("reply_markup"))
_pv166m = _ctx166m.user_data.get("pv") or {}
_upd166x, _q166x = _fake_cb("pv:exit", tg=111)
_asyncio.run(_bot_main.button(_upd166x, _ctx166m))
_txt166x = str(_q166x.edit_message_text.call_args.args[0])
check("نمای خودکار مدیر میانی پنل محدودشده او را نشان می‌دهد و خروج به پنل مدیریت اصلی برمی‌گردد",
      _pv166m.get("kind") == "mid" and _pv166m.get("tg") in (2001, 2002)
      and "حالت نما" in _txt166m and "pv:exit" in _cbs166m
      and "pv" not in _ctx166m.user_data and "پنل مدیریت" in _txt166x)


print("== جستجو بر اساس کامنت اکانت (نسخه 1.3.168) ==")
with SessionLocal() as _db168:
    _u168 = User(telegram_id=8883681, first_name="جستجوی کامنت",
                 username="cmtsearch168", status="active")
    _db168.add(_u168); _db168.flush(); _u168_id = _u168.id
    _db168.add(UserAccount(user_id=_u168.id, username="cmtacc168",
                           password_encrypted="", server_id=server_id,
                           status="active",
                           comment="مشتری VIP168 شعبه تهران - پرداخت نقدی"))
    _db168.add(UserAccount(user_id=None, username="orphancmt168",
                           password_encrypted="", server_id=server_id,
                           status="active", comment="اکانت تست شعبه اصفهان168"))
    _db168.commit()
_ids168a = [r["id"] for r in admin_service.search_users("شعبه تهران")]
_ids168b = [r["id"] for r in admin_service.search_users("VIP168")]
_ids168c = [r["id"] for r in admin_service.search_users("شعبهتهران")]
check("جستجوی کاربر با بخشی از کامنت اکانت (با فاصله، لاتین و بدون فاصله) کاربر را پیدا می‌کند",
      _u168_id in _ids168a and _u168_id in _ids168b and _u168_id in _ids168c)
check("جستجوی اکانت بدون مالک با بخشی از کامنت هم پیدا می‌شود",
      any(a.get("username") == "orphancmt168"
          for a in admin_service.search_unclaimed_accounts("شعبه اصفهان168"))
      and any(a.get("username") == "orphancmt168"
              for a in admin_service.search_unclaimed_accounts("اصفهان168")))
check("جستجوی انتخاب معرف با بخشی از کامنت صاحب اکانت را می‌آورد",
      _u168_id in [c["id"] for c in referral_svc.search_users_for_ref("پرداخت نقدی")])
_items168 = [{"username": "aa1", "comment": "یادداشت شعبه شیراز"},
             {"username": "bb2", "comment": "مطلب دیگر"}]
check("فیلتر جستجوی فهرست میکروتیک (یک سرور و همه سرورها) با کامنت کاربر را پیدا می‌کند",
      [i["username"] for i in _adm_h._mkt_filtered_items({"items": _items168}, "q_شعبهشیراز")] == ["aa1"]
      and [i["username"] for i in _adm_h._allmkt_filtered(_items168, "q_شعبهشیراز")] == ["aa1"])


print("== اصلاح جستجوی نمای کاربر مشخص: نام کامل و @ (نسخه 1.3.169) ==")
with SessionLocal() as _db169:
    _u169 = User(telegram_id=8883691, first_name="علیرضا", last_name="محمدی",
                 username="alimohammadi169", phone_number="09121112233", status="active")
    _db169.add(_u169); _db169.commit(); _u169_id = _u169.id
check("جستجوی انتخاب معرف نام کامل و @یوزرنیم را پیدا می‌کند",
      _u169_id in [c["id"] for c in referral_svc.search_users_for_ref("علیرضا محمدی")]
      and _u169_id in [c["id"] for c in referral_svc.search_users_for_ref("@alimohammadi169")])
_ctx169 = _NS(user_data={"state": {"kind": "adm_pv_user_search"}}, bot=_AMock())
_upd169 = _NS(message=_NS(text="علیرضا محمدی", reply_text=_AMock(), message_id=9),
              effective_user=_NS(id=111), effective_chat=_NS(id=111))
_asyncio.run(_bot_main.text_handler(_upd169, _ctx169))
_cbs169 = _markup_cbs(_upd169.message.reply_text.call_args.kwargs.get("reply_markup"))
check("جستجو در نمای کاربر مشخص با نام کامل نتیجه و دکمه ورود به نما می‌دهد",
      f"adm:pvu:{_u169_id}" in _cbs169)


print("== جستجوی نمای کاربر مشخص با یوزرنیم اکانت/کامنت: ربات، بدون مالک و فقط میکروتیک (نسخه 1.3.170) ==")
with SessionLocal() as _db170:
    _own170 = User(telegram_id=8883701, first_name="Owner170", username="telowner170",
                   status="active")
    _db170.add(_own170); _db170.flush(); _own170_id = _own170.id
    _db170.add(UserAccount(user_id=_own170.id, username="vpnuser_admin1_mvvt3e",
                           password_encrypted="", server_id=server_id,
                           status="active", comment="Fatehi"))
    _orph170 = UserAccount(user_id=None, username="vpnuser_admin1_orphan170",
                           password_encrypted="", server_id=server_id,
                           status="active", comment="FatehiOrphan170")
    _db170.add(_orph170); _db170.commit(); _orph170_id = _orph170.id

def _pv_search_cbs170(_q170):
    _ctx170 = _NS(user_data={"state": {"kind": "adm_pv_user_search"}}, bot=_AMock())
    _upd170 = _NS(message=_NS(text=_q170, reply_text=_AMock(), message_id=11),
                  effective_user=_NS(id=111), effective_chat=_NS(id=111))
    _asyncio.run(_bot_main.text_handler(_upd170, _ctx170))
    return _markup_cbs(_upd170.message.reply_text.call_args.kwargs.get("reply_markup"))

check("جستجوی نمای کاربر مشخص با یوزرنیم کامل اکانت و با پیشوند vpnuser نتیجه می‌دهد",
      f"adm:pvu:{_own170_id}" in _pv_search_cbs170("vpnuser_admin1_mvvt3e")
      and f"adm:pvu:{_own170_id}" in _pv_search_cbs170("vpnuser"))
check("جستجوی نمای کاربر مشخص با کامنت Fatehi صاحب اکانت را پیدا می‌کند",
      f"adm:pvu:{_own170_id}" in _pv_search_cbs170("Fatehi"))
_cbs170orph = _pv_search_cbs170("vpnuser_admin1_orphan170")
_ctx170o = _NS(user_data={}, bot=_AMock())
_upd170o, _q170o = _fake_cb(f"adm:pvacc:{_orph170_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd170o, _ctx170o, f"adm:pvacc:{_orph170_id}", 111))
_txt170o = str(_q170o.edit_message_text.call_args.args[0])
_pv170o = _ctx170o.user_data.get("pv") or {}
with SessionLocal() as _db170b:
    _orph_acc170 = _db170b.get(UserAccount, _orph170_id)
    _ph170 = (_db170b.get(User, _orph_acc170.user_id)
              if _orph_acc170 and _orph_acc170.user_id else None)
check("اکانت بدون مالک هم در جستجو می‌آید و نما برایش ساخته می‌شود (placeholder میکروتیک)",
      f"adm:pvacc:{_orph170_id}" in _cbs170orph
      and _pv170o.get("kind") == "user"
      and int(_pv170o.get("tg") or 0) < 0
      and "حالت نما" in _txt170o
      and _ph170 is not None
      and int(_ph170.telegram_id) == int(_pv170o.get("tg") or 0)
      and _orph_acc170.user_id == _ph170.id)
with SessionLocal() as _db170live:
    _db170live.add(UserAccount(user_id=None, username="vpnuser_admin1_live170",
                               password_encrypted="", server_id=server_id,
                               status="active", is_imported=True, comment="FatehiLive170"))
    _db170live.commit()
_orig_fetch170 = um.fetch_existing_users
def _fake_fetch170(sid):
    raise AssertionError("search_all_users_for_ref نباید زنده از MikroTik بخواند (1.3.179)")
um.fetch_existing_users = _fake_fetch170
try:
    _live170a = referral_svc.search_all_users_for_ref("FatehiLive170")["mikrotik_users"]
    _live170b = referral_svc.search_all_users_for_ref("vpnuser_admin1_live170")["mikrotik_users"]
finally:
    um.fetch_existing_users = _orig_fetch170
check("جستجوی دیتابیس (سینک روزانه) با نام کاربری و با کامنت کاربر ایمپورت‌شده را پیدا می‌کند",
      [m["username"] for m in _live170a] == ["vpnuser_admin1_live170"]
      and [m["username"] for m in _live170b] == ["vpnuser_admin1_live170"]
      and _live170a[0].get("comment") == "FatehiLive170")


print("== تشخیص علت خالی بودن جستجوی نما (نسخه 1.3.171) ==")
_ctx171 = _NS(user_data={"state": {"kind": "adm_pv_user_search"}}, bot=_AMock())
_upd171 = _NS(message=_NS(text="zzznomatchx", reply_text=_AMock(), message_id=12),
              effective_user=_NS(id=111), effective_chat=_NS(id=111))
_asyncio.run(_bot_main.text_handler(_upd171, _ctx171))
_txt171 = str(_upd171.message.reply_text.call_args.args[0])
_res171 = referral_svc.search_all_users_for_ref("vpnuser_admin1_mvvt3e")
check("وقتی جستجوی نما خالی است علت بررسی در پاسخ می‌آید و خطای سرورها برگردانده می‌شود",
      "یافت نشد" in _txt171 and "بررسی شد" in _txt171
      and "live_errors" in _res171)


print("== کامنت فقط روی MikroTik و مالک placeholder در جستجوی نمای کاربر مشخص (نسخه 1.3.172) ==")
with SessionLocal() as _db172:
    _own172 = User(telegram_id=8883721, first_name="Owner172", username="telowner172",
                   status="active")
    _db172.add(_own172); _db172.flush(); _own172_id = _own172.id
    _phu172 = User(telegram_id=-8883722, first_name="vpnuser_admin1_ph172",
                   username=None, status="active")
    _db172.add(_phu172); _db172.flush(); _phu172_id = _phu172.id
    _stale172 = UserAccount(user_id=None, username="vpnuser_admin1_stale172",
                            password_encrypted="", server_id=server_id,
                            status="active", comment="FatehiStale172")
    _db172.add(_stale172); _db172.flush(); _stale172_id = _stale172.id
    _db172.add(UserAccount(user_id=_phu172.id, username="vpnuser_admin1_ph172",
                           password_encrypted="", server_id=server_id,
                           status="active", comment="FatehiPh172"))
    _db172.add(UserAccount(user_id=_own172.id, username="vpnuser_admin1_owner172",
                           password_encrypted="", server_id=server_id,
                           status="active", comment="FatehiOwner172"))
    _db172.commit()

def _fake_fetch172(sid):
    raise AssertionError("search_all_users_for_ref نباید زنده از MikroTik بخواند (1.3.179)")

_orig_fetch172 = um.fetch_existing_users
um.fetch_existing_users = _fake_fetch172
try:
    _cbs_stale172 = _pv_search_cbs170("FatehiStale172")
    _cbs_ph172 = _pv_search_cbs170("FatehiPh172")
    _cbs_owner172 = _pv_search_cbs170("FatehiOwner172")
finally:
    um.fetch_existing_users = _orig_fetch172
check("کامنتِ آمده از سینک روزانه، اکانت بدون مالک را در نمای کاربر مشخص می‌آورد",
      f"adm:pvacc:{_stale172_id}" in _cbs_stale172)
check("کاربر placeholder میکروتیک با کامنت سینک روزانه در نمای کاربر مشخص می‌آید",
      f"adm:pvu:{_phu172_id}" in _cbs_ph172)
check("کاربر تلگرامی با کامنت سینک روزانه در نمای کاربر مشخص می‌آید",
      f"adm:pvu:{_own172_id}" in _cbs_owner172)
_ctx172p = _NS(user_data={}, bot=_AMock())
_upd172p, _q172p = _fake_cb(f"adm:pvu:{_phu172_id}", tg=111)
_asyncio.run(_adm_h.handle_callback(_upd172p, _ctx172p, f"adm:pvu:{_phu172_id}", 111))
_pv172p = _ctx172p.user_data.get("pv") or {}
check("نمای کاربر placeholder میکروتیک از انتخاب‌گر جستجو باز می‌شود",
      _pv172p.get("kind") == "user" and int(_pv172p.get("tg") or 0) == -8883722)


print("== مقاوم‌سازی تأیید رسید در برابر خطای پروویژنینگ/ثبت نهایی/نمایش (نسخه 1.3.173) ==")
from app.models import WalletTransaction as _WT173
with SessionLocal() as _db173:
    _db173.add(User(telegram_id=8883731, first_name="ProvFail173", status="active"))
    _db173.add(User(telegram_id=8883732, first_name="PayFail173", status="active"))
    _db173.add(User(telegram_id=8883733, first_name="ShowFail173", status="active"))
    _db173.add(User(telegram_id=8883734, first_name="SettleRetry173", status="active"))
    _db173.commit()
    _u173a_id = _db173.query(User).filter_by(telegram_id=8883731).first().id
    _u173b_id = _db173.query(User).filter_by(telegram_id=8883732).first().id
    _u173c_id = _db173.query(User).filter_by(telegram_id=8883733).first().id
    _u173d_id = _db173.query(User).filter_by(telegram_id=8883734).first().id
_orig_prov173 = _adm_h.provision_order
_orig_mark173 = _adm_h.mark_paid
_orig_show173 = _adm_h._show_pending_receipts

_o173a = orders.create_order(_u173a_id, product_id, "card", idempotency_key="v173-provfail")
with SessionLocal() as _db173a:
    _db173a.add(_PR(order_id=_o173a.id, user_id=_u173a_id, photo_file_id="PH173A", status="pending"))
    _db173a.commit()
    _rc173a_id = _db173a.query(_PR).filter_by(order_id=_o173a.id).first().id
def _boom_prov173(_oid):
    raise RuntimeError("boom-prov-173")
_adm_h.provision_order = _boom_prov173  # type: ignore
try:
    _upd173a, _q173a = _fake_cb(f"receipt:{_rc173a_id}:a", tg=111)
    _ctx173a = _NS(user_data={}, bot=_AMock())
    _asyncio.run(_adm_h._review_receipt(_upd173a, _ctx173a, _rc173a_id, "a", 111))
finally:
    _adm_h.provision_order = _orig_prov173  # type: ignore
_txt173a = str(_q173a.edit_message_text.call_args.args[0])
with SessionLocal() as _db173a2:
    _st173a = _db173a2.get(_PR, _rc173a_id).status
check("خطای عمومی پروویژنینگ هنگام تأیید رسید، علت دقیق را به مدیر نشان می‌دهد و رسید در انتظار می‌ماند",
      "فعال‌سازی سرویس ناموفق بود" in _txt173a and "boom-prov-173" in _txt173a
      and _st173a == "pending")

_o173b = orders.create_order(_u173b_id, product_id, "card", idempotency_key="v173-payfail")
with SessionLocal() as _db173b:
    _db173b.add(_PR(order_id=_o173b.id, user_id=_u173b_id, photo_file_id="PH173B", status="pending"))
    _db173b.commit()
    _rc173b_id = _db173b.query(_PR).filter_by(order_id=_o173b.id).first().id
def _boom_mark173(_oid, paid_by=None):
    raise RuntimeError("boom-pay-173")
_adm_h.provision_order = lambda _oid: {  # type: ignore
    "username": "vpn173b", "password": "Pw173B", "server_id": server_id,
    "server_name": "DE-1", "host": "127.0.0.1", "ovpn_port": 1194, "ovpn_proto": "tcp",
    "expires_at": _dt.now(_tz.utc), "volume_limit_bytes": 0, "concurrent_limit": 3}
_adm_h.mark_paid = _boom_mark173  # type: ignore
try:
    _upd173b, _q173b = _fake_cb(f"receipt:{_rc173b_id}:a", tg=111)
    _ctx173b = _NS(user_data={}, bot=_AMock())
    _asyncio.run(_adm_h._review_receipt(_upd173b, _ctx173b, _rc173b_id, "a", 111))
    _txt173b1 = str(_q173b.edit_message_text.call_args.args[0])
    _adm_h.mark_paid = _orig_mark173  # type: ignore
    _upd173b2, _q173b2 = _fake_cb(f"receipt:{_rc173b_id}:a", tg=111)
    _ctx173b2 = _NS(user_data={}, bot=_AMock())
    _asyncio.run(_adm_h._review_receipt(_upd173b2, _ctx173b2, _rc173b_id, "a", 111))
finally:
    _adm_h.provision_order = _orig_prov173  # type: ignore
    _adm_h.mark_paid = _orig_mark173  # type: ignore
with SessionLocal() as _db173b2:
    _st173b = _db173b2.get(_PR, _rc173b_id).status
    _tx173b = (_db173b2.query(_WT173)
               .filter_by(user_id=_u173b_id, ref_type="receipt", ref_id=_rc173b_id).count())
check("خطای ثبت نهایی بعد از پروویژنینگ علت را نشان می‌دهد و تأیید دوباره رسید را کامل می‌کند",
      "سرویس فعال شد ولی ثبت نهایی" in _txt173b1 and "boom-pay-173" in _txt173b1
      and _st173b == "approved" and _tx173b == 1)

_o173c = orders.create_wallet_charge_order(_u173c_id, 43210)
with SessionLocal() as _db173c:
    _db173c.add(_PR(order_id=_o173c.id, user_id=_u173c_id, photo_file_id="PH173C", status="pending"))
    _db173c.commit()
    _rc173c_id = _db173c.query(_PR).filter_by(order_id=_o173c.id).first().id
async def _boom_show173(*_a, **_k):
    raise RuntimeError("boom-show-173")
_adm_h._show_pending_receipts = _boom_show173  # type: ignore
try:
    _upd173c, _q173c = _fake_cb(f"receipt:{_rc173c_id}:a", tg=111)
    _ctx173c = _NS(user_data={}, bot=_AMock())
    _asyncio.run(_adm_h._review_receipt(_upd173c, _ctx173c, _rc173c_id, "a", 111))
finally:
    _adm_h._show_pending_receipts = _orig_show173  # type: ignore
_txt173c = str(_q173c.edit_message_text.call_args.args[0])
with SessionLocal() as _db173c2:
    _st173c = _db173c2.get(_PR, _rc173c_id).status
check("خطای نمایش فهرست بعد از تأیید، تأیید انجام‌شده را خراب نمی‌کند",
      "کیف پول شارژ شد" in _txt173c and _st173c == "approved")

_o173d = orders.create_order(_u173d_id, product_id, "wallet", server_id=server_id,
                             idempotency_key="v173-settle-retry")
with SessionLocal() as _db173d:
    _o173d_db = _db173d.get(Order, _o173d.id)
    _o173d_db.status = "paid"
    _db173d.commit()
    _db173d.add(Commission(order_id=_o173d.id, beneficiary_user_id=_u173d_id,
                           type="referrer", rate=10.0, amount=17345, status="pending"))
    _db173d.commit()
orders.mark_paid(_o173d.id)
with SessionLocal() as _db173d2:
    _comm173d = _db173d2.query(Commission).filter_by(order_id=_o173d.id).first()
    _tx173d = (_db173d2.query(_WT173)
               .filter_by(user_id=_u173d_id, ref_type="commission", ref_id=_o173d.id).count())
check("فراخوانی دوباره mark_paid روی سفارش paid، تسویه جاافتاده را کامل می‌کند",
      _comm173d is not None and _comm173d.status == "paid" and _tx173d == 1)


print("== بازخورد فوری «در حال ساخت» و سقف زمانی هنگام تأیید رسید خرید جدید (نسخه‌های 1.3.174/1.3.277) ==")
import time as _time174
with SessionLocal() as _db174:
    _db174.add(User(telegram_id=8883741, first_name="SlowProv174", status="active"))
    _db174.commit()
    _u174_id = _db174.query(User).filter_by(telegram_id=8883741).first().id
_o174 = orders.create_order(_u174_id, product_id, "card", idempotency_key="v174-slowprov")
with SessionLocal() as _db174b:
    _db174b.add(_PR(order_id=_o174.id, user_id=_u174_id, photo_file_id="PH174", status="pending"))
    _db174b.commit()
    _rc174_id = _db174b.query(_PR).filter_by(order_id=_o174.id).first().id
def _slow_prov174(_oid):
    _time174.sleep(1.0)
    return {"username": "vpn174slow", "password": "Pw174", "server_id": server_id,
            "server_name": "DE-1", "host": "127.0.0.1", "ovpn_port": 1194, "ovpn_proto": "tcp",
            "expires_at": _dt.now(_tz.utc), "volume_limit_bytes": 0, "concurrent_limit": 3}
_orig_prov174 = _adm_h.provision_order
_orig_timeout174 = _adm_h._RECEIPT_PROVISION_TIMEOUT_SEC
_adm_h.provision_order = _slow_prov174  # type: ignore
_adm_h._RECEIPT_PROVISION_TIMEOUT_SEC = 0.2
try:
    _upd174, _q174 = _fake_cb(f"receipt:{_rc174_id}:a", tg=111)
    _ctx174 = _NS(user_data={}, bot=_AMock())
    _asyncio.run(_adm_h._review_receipt(_upd174, _ctx174, _rc174_id, "a", 111))
finally:
    _adm_h.provision_order = _orig_prov174  # type: ignore
    _adm_h._RECEIPT_PROVISION_TIMEOUT_SEC = _orig_timeout174
_edits174 = [str(_c.args[0]) for _c in _q174.edit_message_text.call_args_list]
with SessionLocal() as _db174c:
    _st174 = _db174c.get(_PR, _rc174_id).status
check("کلیک تأیید خرید جدید همان لحظه وضعیت «در حال ساخت» می‌گیرد، بدون پیام بررسی میانی، و بعد از سقف زمانی علت را می‌گوید (نسخه 1.3.277)",
      bool(_edits174) and "در حال ساخت سرویس" in _edits174[0]
      and all("در حال بررسی رسید" not in _t for _t in _edits174)
      and any("طول کشید" in _t for _t in _edits174)
      and _st174 == "pending")


print("== تلاش دوباره روی تایم‌اوت خواندن و حافظه پروتکل موفق MikroTik (نسخه 1.3.175) ==")
class _FakeConn175:
    def close(self):
        pass
_srv175 = admin_service.create_server({
    "name": "RETRY175", "host": "127.0.0.1", "api_port": 28728,
    "api_ssl_port": 28729, "use_ssl": False, "username": "admin",
    "password": "pw175", "location_id": 1})
_calls175 = []
_plain_tries175 = [0]
def _fake_conn175(host, port, username, password, login_method, ssl_wrapper, **_kw):
    _calls175.append((port, ssl_wrapper is not None, _kw.get("timeout")))
    if ssl_wrapper is not None:
        raise OSError("ssl refused 175")
    _plain_tries175[0] += 1
    if _plain_tries175[0] == 1:
        raise TimeoutError("The read operation timed out")
    return _FakeConn175()
_orig_conn175 = _mt83.connect
_mt83.connect = _fake_conn175
try:
    with _mt83.get_api(_srv175.id) as _api175:
        _ok175a = isinstance(_api175, _FakeConn175)
    _calls175_first = list(_calls175)
    _calls175.clear()
    with _mt83.get_api(_srv175.id) as _api175b:
        _ok175b = isinstance(_api175b, _FakeConn175)
finally:
    _mt83.connect = _orig_conn175
check("تایم‌اوت خواندن یک‌بار دیگر روی همان پروتکل تلاش می‌شود و پروتکل موفق برای دفعات بعد به خاطر سپرده می‌شود",
      _ok175a and _calls175_first == [(28728, False, 15), (28728, False, 15)]
      and _ok175b and _calls175 == [(28728, False, 15)])
admin_service.delete_server(_srv175.id)


print("== پیام کامل خطای اتصال و تلاش دوباره کل پروویژنینگ روی تایم‌اوت (نسخه 1.3.176) ==")
_srv176 = admin_service.create_server({
    "name": "ERR176", "host": "127.0.0.1", "api_port": 28728,
    "api_ssl_port": 28729, "use_ssl": True, "username": "admin",
    "password": "pw176", "location_id": 1})
def _fake_all_refused176(host, port, username, password, login_method, ssl_wrapper, **_kw):
    raise OSError("refused176")
_orig_conn176 = _mt83.connect
_mt83.connect = _fake_all_refused176
_msg176 = ""
try:
    with _mt83.get_api(_srv176.id):
        pass
except _MtErr as _e176:
    _msg176 = str(_e176)
finally:
    _mt83.connect = _orig_conn176
check("خطای اتصال MikroTik، نتیجه هر دو پورت API و API-SSL را جداگانه نشان می‌دهد",
      "API-SSL پورت 28729" in _msg176 and "API پورت 28728" in _msg176
      and "refused176" in _msg176)
admin_service.delete_server(_srv176.id)

with SessionLocal() as _db176:
    _db176.add(User(telegram_id=8883761, first_name="ProvRetry176", status="active"))
    _db176.commit()
    _u176_id = _db176.query(User).filter_by(telegram_id=8883761).first().id
_o176 = orders.create_order(_u176_id, product_id, "card", idempotency_key="v176-provretry")
with SessionLocal() as _db176b:
    _db176b.add(_PR(order_id=_o176.id, user_id=_u176_id, photo_file_id="PH176", status="pending"))
    _db176b.commit()
    _rc176_id = _db176b.query(_PR).filter_by(order_id=_o176.id).first().id
_prov_calls176 = [0]
def _flaky_prov176(_oid):
    _prov_calls176[0] += 1
    if _prov_calls176[0] == 1:
        raise _MtErr("خطا در اتصال به ایران: timed out")
    return {"username": "vpn176retry", "password": "Pw176", "server_id": server_id,
            "server_name": "DE-1", "host": "127.0.0.1", "ovpn_port": 1194, "ovpn_proto": "tcp",
            "expires_at": _dt.now(_tz.utc), "volume_limit_bytes": 0, "concurrent_limit": 3}
_orig_prov176 = _adm_h.provision_order
_adm_h.provision_order = _flaky_prov176  # type: ignore
try:
    _upd176, _q176 = _fake_cb(f"receipt:{_rc176_id}:a", tg=111)
    _ctx176 = _NS(user_data={}, bot=_AMock())
    _asyncio.run(_adm_h._review_receipt(_upd176, _ctx176, _rc176_id, "a", 111))
finally:
    _adm_h.provision_order = _orig_prov176  # type: ignore
_txt176 = str(_q176.edit_message_text.call_args.args[0])
with SessionLocal() as _db176c:
    _st176 = _db176c.get(_PR, _rc176_id).status
check("تایم‌اوت پروویژنینگ هنگام تأیید رسید یک بار دیگر تلاش می‌شود و این بار رسید تأیید کامل می‌شود",
      _prov_calls176[0] == 2 and _st176 == "approved"
      and "تأیید و سرویس فعال شد" in _txt176)


print("== مهلت خواندن عملیات بعد از اتصال و چاپ یک‌باره کاربران UM (نسخه 1.3.177) ==")
class _Sock177:
    def __init__(self):
        self.timeouts = []
    def settimeout(self, value):
        self.timeouts.append(value)
class _Transport177:
    def __init__(self):
        self.sock = _Sock177()
class _Protocol177:
    def __init__(self):
        self.transport = _Transport177()
class _Conn177:
    def __init__(self):
        self.protocol = _Protocol177()
    def close(self):
        pass
    def __call__(self, path, **_kw):
        return iter([])
_fake177 = _Conn177()
_orig_conn177 = _mt83.connect
_mt83.connect = lambda host, port, username, password, login_method, ssl_wrapper, **_kw: _fake177
try:
    with _mt83.get_api(server_id) as _api177:
        _ok177 = _api177 is _fake177
finally:
    _mt83.connect = _orig_conn177
check("بعد از اتصال موفق، مهلت خواندن سوکت برای عملیات سنگین روی ۱۲۰ ثانیه ست می‌شود (نسخه 1.3.180)",
      _ok177 and _fake177.protocol.transport.sock.timeouts == [120])

_print_calls177 = []
def _fake_api177(path, **_kw):
    _print_calls177.append(path)
    return iter([{"name": "someoneelse177"}, {"username": "target177", ".id": "*9"}])
_found177 = um._find_um_user(_fake_api177, "target177")
check("یافتن کاربر UM: با نبود پشتیبانی از فیلتر سمت سرور به چاپ کامل برمی‌گردد و هر دو نام فیلد پیدا می‌شود (نسخه 1.3.180)",
      _print_calls177 == ["/user-manager/user", "/user-manager/user/print",
                          "/user-manager/user", "/user-manager/user/print"]
      and len(_found177) == 1 and _found177[0].get(".id") == "*9")


print("== اولویت دروازهٔ API هنگام پروویژنینگ/تأیید رسید (نسخه 1.3.178) ==")
_gate178_sid = 987651
_gate178_order = []
_gate178_rel = threading.Event()
_gate178_in = threading.Event()
def _gate178_hold(priority, name, first=False):
    _mt83._gate_acquire(_gate178_sid, priority=priority)
    _gate178_order.append(name)
    if first:
        _gate178_in.set()
        _gate178_rel.wait(timeout=10)
    _mt83._gate_release(_gate178_sid)
_t178a = threading.Thread(target=_gate178_hold, args=(False, "first", True), daemon=True)
_t178a.start()
_gate178_in.wait(timeout=5)
_t178b = threading.Thread(target=_gate178_hold, args=(False, "normal"), daemon=True)
_t178b.start()
time.sleep(0.25)
_t178c = threading.Thread(target=_gate178_hold, args=(True, "prio"), daemon=True)
_t178c.start()
time.sleep(0.25)
_gate178_rel.set()
for _t178 in (_t178a, _t178b, _t178c):
    _t178.join(timeout=10)
with _mt83.priority_api_mode():
    _prio_inside178 = _mt83._api_priority_active()
check("هنگام پروویژنینگ، ارتباط اولویت‌دار (تأیید رسید) از ارتباط خواندنی عادی جلو می‌افتد",
      _gate178_order == ["first", "prio", "normal"] and _prio_inside178
      and not _mt83._api_priority_active())
print("== سینک روزانه ساعت ۲۴، تبدیل کاربران MikroTik به اکانت ربات و حذف خواندن زنده (نسخه 1.3.179) ==")
_sched179 = _jobs.start_scheduler(schedule_backup=False)
try:
    _job179 = _sched179.get_job("daily_mikrotik_sync")
    _trig179txt = str(_job179.trigger) if _job179 else ""
    check("دیباگ 1.3.181: همه جاب‌های پس‌زمینه خاموش‌اند؛ هیچ جاب زمان‌بندی‌شده‌ای (سینک روزانه ساعت ۰۰:۰۰/انقضا/تمدید خودکار/بکاپ) ثبت نشده است",
          _jobs.BACKGROUND_JOBS_ENABLED is False
          and _job179 is None
          and _sched179.get_job("expiry") is None
          and _sched179.get_job("autorenew") is None
          and _sched179.get_job("backup") is None
          and _sched179.get_job("sync") is None
          and _sched179.get_job("repair_concurrent") is None
          and _sched179.get_job("repair_profile_rates") is None)
finally:
    _sched179.shutdown(wait=False)
with SessionLocal() as _db179:
    _db179.add(User(telegram_id=8881791, first_name="Daily179", status="active"))
    _db179.commit()
    _u179_id = _db179.query(User).filter_by(telegram_id=8881791).first().id
    _a179 = UserAccount(user_id=_u179_id, username="daily179acc", password_encrypted="x",
                        server_id=server_id, status="active", volume_limit_bytes=0,
                        download_used_bytes=0, upload_used_bytes=0, volume_used_bytes=0)
    _db179.add(_a179); _db179.commit()
    _a179_id = _a179.id
_o_stats179 = _jobs.um.get_all_user_stats
_o_cmt179 = _jobs.um.get_all_user_comments
_o_lim179 = _jobs.um.get_all_volume_limits
_o_exp179 = _jobs.um.get_all_expiries
_o_sta179 = _jobs.um.get_all_starts
_o_fet179 = _jobs.um.fetch_existing_users
_jobs.um.get_all_user_stats = lambda sid: {"daily179acc": {"total-download": "1024", "total-upload": "512"}}  # type: ignore
_jobs.um.get_all_user_comments = lambda sid: {}  # type: ignore
_jobs.um.get_all_volume_limits = lambda sid: {}  # type: ignore
_jobs.um.get_all_expiries = lambda sid: {}  # type: ignore
_jobs.um.get_all_starts = lambda sid: {}  # type: ignore
_jobs.um.fetch_existing_users = lambda sid: ([  # type: ignore
    {"source": "user-manager", "username": "daily179acc", "disabled": False,
     "shared_users": 3, "comment": "کامنت روزانه ۱۷۹"},
    {"source": "user-manager", "username": "mtuser179new", "disabled": False,
     "shared_users": 2, "comment": "کاربر تازه میکروتیک ۱۷۹"}], [])
try:
    _jobs.sync_usage_job()
finally:
    _jobs.um.get_all_user_stats = _o_stats179  # type: ignore
    _jobs.um.get_all_user_comments = _o_cmt179  # type: ignore
    _jobs.um.get_all_volume_limits = _o_lim179  # type: ignore
    _jobs.um.get_all_expiries = _o_exp179  # type: ignore
    _jobs.um.get_all_starts = _o_sta179  # type: ignore
    _jobs.um.fetch_existing_users = _o_fet179  # type: ignore
with SessionLocal() as _db179b:
    _r179 = _db179b.get(UserAccount, _a179_id)
    _new179 = _db179b.query(UserAccount).filter_by(username="mtuser179new").first()
    check("سینک روزانه: مصرف به‌روز شد و کاربر تازه MikroTik به اکانت ربات ایمپورت‌شده تبدیل شد",
          _r179.download_used_bytes == 1024 and _r179.upload_used_bytes == 512
          and _r179.volume_used_bytes == 1536
          and _new179 is not None and _new179.user_id is None
          and bool(_new179.is_imported) and _new179.status == "active"
          and _new179.concurrent_limit == 2
          and _new179.comment == "کاربر تازه میکروتیک ۱۷۹")
_o_fet179b = um.fetch_existing_users
def _boom179(_sid):
    raise AssertionError("خواندن زنده در جستجو/فهرست ممنوع است (1.3.179)")
um.fetch_existing_users = _boom179  # type: ignore
try:
    _res179 = referral_svc.search_all_users_for_ref("mtuser179new")
    _lst179 = provisioning.list_mikrotik_users_for_admin(server_id)
finally:
    um.fetch_existing_users = _o_fet179b  # type: ignore
check("جستجو و فهرست کاربران سرور از دیتابیس می‌آیند و زنده از MikroTik نمی‌خوانند",
      {m["username"] for m in _res179["mikrotik_users"]} == {"mtuser179new"}
      and _res179["live_errors"] == []
      and _lst179["live"] is False
      and any(i["username"] == "mtuser179new" and i["in_bot"] for i in _lst179["items"]))
_gate179_rel = threading.Event()
def _hold179():
    _mt83._gate_acquire(987652, priority=False)
    _gate179_rel.wait(timeout=10)
    _mt83._gate_release(987652)
_t179 = threading.Thread(target=_hold179, daemon=True)
_t179.start()
time.sleep(0.3)
_gate179_err = ""
try:
    _mt83._gate_acquire(987652, priority=True, timeout=1)
except Exception as _e179:
    _gate179_err = str(_e179)
_gate179_rel.set()
_t179.join(timeout=10)
check("دروازه API سقف انتظار دارد و پس از مهلت با خطای مشخص timeout برمی‌گردد (گیر بی‌نهایت ندارد)",
      "timeout" in _gate179_err)

print("== چاپ فیلترشده سمت سرور در یافتن/ساخت کاربر UM و خطای مرحله‌دار تایم‌اوت (نسخه 1.3.180) ==")
class _Query180:
    def __init__(self, api, base):
        self.api, self.base, self.words = api, base, []
    def where(self, *args):
        for _a180 in args:
            self.words.extend(list(_a180))
        return self
    def __iter__(self):
        self.api.calls.append(("filtered", self.base, tuple(self.words)))
        if self.base in self.api.timeout_bases:
            raise TimeoutError("The read operation timed out")
        _rows = list(self.api.tables.get(self.base, []))
        for _w180 in self.words:
            if _w180.startswith("?=") and "=" in _w180[2:]:
                _k180, _v180 = _w180[2:].split("=", 1)
                _rows = [r for r in _rows if str(r.get(_k180)) == _v180]
        return iter(_rows)
class _FakePath180:
    def __init__(self, api, path):
        self.api, self.path = api, path
    def select(self, *keys):
        return _Query180(self.api, self.path)
    def __iter__(self):
        self.api.calls.append(("FULL", self.path))
        return iter(list(self.api.tables.get(self.path, [])))
_FakePath180.__name__ = "Path"
_FakePath180.__module__ = "librouteros.api"
class _Api180:
    def __init__(self, tables):
        self.tables = tables
        self.calls = []
        self.timeout_bases = set()
        self.timeout_add = False
    def __call__(self, path, **kw):
        if kw:
            self.calls.append(("exec", path, dict(kw)))
            if path == "/user-manager/user/add":
                if self.timeout_add:
                    raise TimeoutError("The read operation timed out")
                self.tables.setdefault("/user-manager/user", []).append(
                    {"name": kw.get("name") or kw.get("username"), ".id": "*new180"})
            elif path == "/user-manager/user-profile/add":
                self.tables.setdefault("/user-manager/user-profile", []).append(
                    {"user": kw.get("user"), "profile": kw.get("profile"), ".id": "*p180"})
            return iter([])
        return _FakePath180(self, path)
    def close(self):
        pass
_tables180 = {"/user-manager/user": [{"name": "name180user", ".id": "*1"},
                                     {"username": "old180user", ".id": "*2"}],
              "/user-manager/user-profile": []}
_api180 = _Api180(_tables180)
_found180a = um._find_um_user(_api180, "name180user")
_fq180a = [c for c in _api180.calls if c[0] == "filtered"]
_found180b = um._find_um_user(_api180, "old180user")
_fq180b = [c for c in _api180.calls if c[0] == "filtered"]
_found180c = um._find_um_user(_api180, "ghost180user")
_full180 = [c for c in _api180.calls if c[0] == "FULL"]
check("یافتن کاربر UM: چاپ فیلترشده سمت سرور با name وگرنه username، بدون چاپ کامل جدول (نسخه 1.3.180)",
      len(_found180a) == 1 and _found180a[0].get(".id") == "*1"
      and _fq180a == [("filtered", "/user-manager/user", ("?=name=name180user",))]
      and len(_found180b) == 1 and _found180b[0].get(".id") == "*2"
      and ("filtered", "/user-manager/user", ("?=username=old180user",)) in _fq180b
      and _found180c == [] and _full180 == [])
_api180.timeout_bases = {"/user-manager/user"}
_api180.calls.clear()
_err180 = ""
try:
    um._find_um_user(_api180, "name180user")
except Exception as _e180:
    _err180 = str(_e180)
_api180.timeout_bases = set()
check("تایم‌اوت خواندن کاربران: خطای مرحله‌دار timeout و بدون برگشت به چاپ کامل روی سوکت مرده (نسخه 1.3.180)",
      "timeout" in _err180 and "یافتن" in _err180
      and len([c for c in _api180.calls if c[0] == "filtered"]) == 1
      and not [c for c in _api180.calls if c[0] == "FULL"])
from contextlib import contextmanager as _cm180
_api180b = _Api180({"/user-manager/user": [{"name": "someone180", ".id": "*0"}],
                    "/user-manager/user-profile": []})
@_cm180
def _fake_get_api180(_sid, priority=False):
    yield _api180b
_orig_get_api180 = um.get_api
um.get_api = _fake_get_api180
try:
    _created180 = um.create_user(server_id, "fresh180user", "pw180x", "prof180", 3)
    _adds180 = [c for c in _api180b.calls if c[0] == "exec" and c[1] == "/user-manager/user/add"]
    _full180b = [c for c in _api180b.calls
                 if c[0] == "FULL" and c[1] in ("/user-manager/user/print",
                                                 "/user-manager/user-profile/print")]
    _act180 = any(c[0] == "exec" and c[1] == "/user-manager/user-profile/activate-user-profile"
                  for c in _api180b.calls)
    check("ساخت کاربر (مسیر تأیید رسید): فقط کوئری فیلترشده + ساخت و فعال‌سازی پروفایل، بدون چاپ کامل (نسخه 1.3.180)",
          _created180 == "fresh180user" and len(_adds180) == 1
          and _adds180[0][2].get("name") == "fresh180user" and _act180 and _full180b == [])
    _api180b.timeout_add = True
    _api180b.calls.clear()
    _err180b = ""
    try:
        um.create_user(server_id, "fresh180user2", "pw180y", "prof180", 3)
    except Exception as _e180b:
        _err180b = str(_e180b)
    _adds180b = [c for c in _api180b.calls if c[0] == "exec" and c[1] == "/user-manager/user/add"]
    check("تایم‌اوت هنگام ساخت کاربر: خطای مرحله‌دار و بدون تلاش فرم دوم روی سوکت مرده (نسخه 1.3.180)",
          "timeout" in _err180b and "ساخت کاربر" in _err180b and len(_adds180b) == 1)
finally:
    um.get_api = _orig_get_api180


print("== دیباگ 1.3.181: همه جاب‌های پس‌زمینه خاموش، فقط تأیید رسید و ساخت کاربر ==")
_sched181 = _jobs.start_scheduler(schedule_backup=True)
try:
    _jobs181_ok = (_jobs.BACKGROUND_JOBS_ENABLED is False
                   and _sched181.get_job("daily_mikrotik_sync") is None
                   and _sched181.get_job("expiry") is None
                   and _sched181.get_job("autorenew") is None
                   and _sched181.get_job("backup") is None)
finally:
    _sched181.shutdown(wait=False)
check("حالت دیباگ: با schedule_backup=True هم هیچ جاب پس‌زمینه‌ای ثبت نمی‌شود (فقط تأیید رسید و ساخت کاربر فعال است)",
      _jobs181_ok)



print("== انتخاب نسخه خاص از داخل ربات (بک‌پورت) ==")
check("نگاشت نمایش نسخه بک‌پورت درست است",
      _updater.display_version("1.3.271") == ("1.3.176", True)
      and _updater.display_version("1.3.279") == ("1.3.279", False)
      and _updater.display_version("1.3.184") == ("1.3.184", False))
check("اعتبارسنجی فرمت نسخه در بک‌پورت",
      _updater.is_valid_version("1.3.271") and not _updater.is_valid_version("../x"))
_ctx = _NS(user_data={}, bot=_AMock())
_old_lrv = _updater.list_recent_versions
_updater.list_recent_versions = lambda limit=100: ["1.3.271", "1.3.176", "1.3.279"]
try:
    _upd, _q = _fake_cb("adm:versions")
    _asyncio.run(_adm_h.handle_callback(_upd, _ctx, "adm:versions", 111))
    _cbs = [b.callback_data for row in _q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
    check("پیکر نسخه در بک‌پورت: بک‌پورت هست، اصلِ بدون انتخاب نسخه حذف شده",
          "adm:ver:1.3.271:0" in _cbs and "adm:ver:1.3.176:0" not in _cbs
          and "adm:ver:1.3.279:0" in _cbs)
finally:
    _updater.list_recent_versions = _old_lrv

check("نسخه بک‌پورت درست ست شده است", APP_VERSION == "1.3.277")

print(f"\n🎉 همه تست‌ها پاس شدند ({len(passed)} مورد). DB تست: {_tmp}/app.db")
