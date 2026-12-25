"""تست هسته سیستم: init_db، کیف پول (Ledger)، سفارش+پورسانت، پروویژنینگ Mock، ربات.

اجرا:  python tests/test_core.py
میکروتیک با Mock جایگزین شده؛ منطق DB/حسابداری/Idempotency واقعاً تست می‌شود.
"""
import os
import sys
import tempfile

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
def _fake_create(server_id, username, password, profile, concurrent=3, customer="admin"):
    calls["create"] += 1
    return username
um.create_user = _fake_create  # type: ignore

r1 = provisioning.provision_order(o1.id)
check("اکانت ساخته شد", r1["username"].startswith("vpn") and len(r1["username"]) <= 27)
r2 = provisioning.provision_order(o1.id)
check("پروویژنینگ تکراری = همان اکانت (بدون فروش مضاعف)",
      r2["username"] == r1["username"] and calls["create"] == 1)
with SessionLocal() as db:
    acc = db.query(UserAccount).filter_by(order_id=o1.id).first()
    check("رکورد اکانت در DB ثبت شد", acc is not None)
    acc_id, expiry1 = acc.id, acc.expires_at

print("== تمدید (Mock) ==")
def _fake_renew(server_id, username, profile_name, concurrent=3):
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
um.import_existing_users = lambda sid: [  # type: ignore
    {"username": "olduser1", "disabled": False, "shared_users": "2"},
    {"username": r1["username"], "disabled": False, "shared_users": "3"},
    {"username": "olduser1", "disabled": True, "shared_users": "1"},
]
imp = provisioning.import_server_users(server_id, 111)
check("Import بدون تکرار انجام شد", imp["imported"] == 1 and imp["skipped"] == 2)
with SessionLocal() as db:
    old_acc = db.query(UserAccount).filter_by(username="olduser1").first()
    check("اکانت واردشده بدون مالک ثبت شد", old_acc.user_id is None and old_acc.concurrent_limit == 2)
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
check("ویرایش محصول از سرویس مدیریت", ok_edit and admin_service.get_product(new_prod.id).price == 99999)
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

print(f"\n🎉 همه تست‌ها پاس شدند ({len(passed)} مورد). DB تست: {_tmp}/app.db")
