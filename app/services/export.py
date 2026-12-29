"""خروجی Excel (.xlsx) گزارش‌ها با openpyxl."""
from __future__ import annotations
import io
from datetime import timezone

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import or_, select

from app.database import SessionLocal
from app.models import (
    Commission, MikroTikServer, Order, Product, Seller, User, UserAccount,
    WalletTransaction,
)
from app.services import wallet as wallet_svc

_HEADER_FILL = PatternFill("solid", fgColor="D9E2F3")
_HEADER_FONT = Font(bold=True)


def _toman(n):
    """مبلغ داخلی (ریال) به تومان برای خروجی اکسل (نسخه 1.3.131)."""
    v = int(n or 0)
    return v // 10 if v % 10 == 0 else v / 10


def _fmt_dt(dt) -> str:
    if dt is None:
        return ""
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    from app.bot.common import fmt_dt as _bot_fmt_dt
    return _bot_fmt_dt(dt, False, with_seconds=True)


def _finish(wb: Workbook, ws, title: str) -> bytes:
    ws.title = title[:31]
    for row in ws[1]:
        row.fill = _HEADER_FILL
        row.font = _HEADER_FONT
    for col in ws.columns:
        letter = get_column_letter(col[0].column)
        width = max(10, min(42, max(len(str(c.value or "")) for c in col) + 2))
        ws.column_dimensions[letter].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_excel(kind: str, support_admin_id=None) -> bytes:
    wb = Workbook()
    ws = wb.active
    if support_admin_id is not None:
        from app.services.admin_service import backfill_support_admins
        backfill_support_admins()
    with SessionLocal() as db:
        if kind == "users":
            ws.append(["شناسه تلگرام", "نام", "نام خانوادگی", "نام کاربری تلگرام",
                       "تاریخ عضویت", "وضعیت", "مجموع خرید (تومان)", "موجودی کیف پول (تومان)",
                       "معرف (شناسه تلگرام)", "تمدید خودکار"])
            _uq = select(User).order_by(User.id)
            if support_admin_id is not None:
                _uq = _uq.where(User.support_admin_id == support_admin_id)
            users = db.scalars(_uq).all()
            ref_map = {u.id: u.telegram_id for u in users}
            for u in users:
                ws.append([u.telegram_id, u.first_name or "", u.last_name or "",
                           u.username or "", _fmt_dt(u.joined_at), u.status,
                           _toman(u.total_purchases), _toman(wallet_svc.compute_balance(db, u.id)),
                           ref_map.get(u.referrer_id or 0, ""),
                           "بله" if u.auto_renew else "خیر"])
            return _finish(wb, ws, "کاربران")

        if kind == "orders":
            ws.append(["شماره سفارش", "کاربر (تلگرام)", "محصول", "اکانت", "سرور",
                       "مبلغ (تومان)", "روش پرداخت", "وضعیت", "فروشنده",
                       "تاریخ ثبت", "تاریخ پرداخت", "آرشیو"])
            _oq = select(Order).order_by(Order.id)
            if support_admin_id is not None:
                _oq = (_oq.join(User, User.id == Order.user_id)
                       .where(or_(User.support_admin_id == support_admin_id,
                                  Order.support_admin_id == support_admin_id)))
            rows = db.scalars(_oq).all()
            for o in rows:
                u = db.get(User, o.user_id)
                p = db.get(Product, o.product_id) if o.product_id else None
                a = db.get(UserAccount, o.account_id) if o.account_id else None
                s = db.get(MikroTikServer, o.server_id) if o.server_id else None
                sl = db.get(Seller, o.seller_id) if o.seller_id else None
                ws.append([o.id, u.telegram_id if u else o.user_id,
                           p.name if p else "شارژ کیف پول",
                           a.username if a else "", s.name if s else "",
                           _toman(o.amount), o.payment_method, o.status,
                           (sl.full_name or str(sl.telegram_id)) if sl else "",
                           _fmt_dt(o.created_at), _fmt_dt(o.paid_at),
                           "بله" if o.archived else "خیر"])
            return _finish(wb, ws, "سفارش‌ها")

        if kind == "transactions":
            ws.append(["ردیف", "کاربر (تلگرام)", "نوع", "مبلغ (تومان)",
                       "موجودی پس از تراکنش (تومان)", "مرجع", "شماره مرجع", "یادداشت", "تاریخ"])
            _tq = select(WalletTransaction).order_by(WalletTransaction.id)
            if support_admin_id is not None:
                _tq = (_tq.join(User, User.id == WalletTransaction.user_id)
                       .where(User.support_admin_id == support_admin_id))
            rows = db.scalars(_tq).all()
            for tx in rows:
                u = db.get(User, tx.user_id)
                ws.append([tx.id, u.telegram_id if u else tx.user_id, tx.type,
                           _toman(tx.amount), _toman(tx.balance_after), tx.ref_type, tx.ref_id or "",
                           tx.note or "", _fmt_dt(tx.created_at)])
            return _finish(wb, ws, "تراکنش‌های کیف پول")

        if kind == "commissions":
            ws.append(["ردیف", "سفارش", "نوع", "دریافت‌کننده", "نرخ (%)",
                       "مبلغ (تومان)", "وضعیت", "تاریخ"])
            _cq = select(Commission).order_by(Commission.id)
            if support_admin_id is not None:
                _cq = (_cq.join(Order, Order.id == Commission.order_id)
                       .join(User, User.id == Order.user_id)
                       .where(or_(User.support_admin_id == support_admin_id,
                                  Order.support_admin_id == support_admin_id)))
            rows = db.scalars(_cq).all()
            for c in rows:
                if c.beneficiary_user_id:
                    u = db.get(User, c.beneficiary_user_id)
                    who = str(u.telegram_id) if u else str(c.beneficiary_user_id)
                elif c.beneficiary_seller_id:
                    sl = db.get(Seller, c.beneficiary_seller_id)
                    who = (sl.full_name or str(sl.telegram_id)) if sl else ""
                else:
                    who = ""
                ws.append([c.id, c.order_id, c.type, who, c.rate, _toman(c.amount),
                           c.status, _fmt_dt(c.created_at)])
            return _finish(wb, ws, "پورسانت‌ها")

        if kind == "sellers":
            ws.append(["شناسه تلگرام", "نام", "نرخ پورسانت (%)", "وضعیت",
                       "تعداد مشتری", "مجموع فروش (تومان)",
                       "موجودی پورسانت (تومان)", "تاریخ ثبت"])
            rows = db.scalars(select(Seller).order_by(Seller.id)).all()
            for s in rows:
                ws.append([s.telegram_id, s.full_name or "", s.commission_rate,
                           s.status, s.customer_count, _toman(s.total_sales),
                           _toman(s.wallet_balance), _fmt_dt(s.created_at)])
            return _finish(wb, ws, "فروشندگان")

        if kind == "usage":
            ws.append(["نام کاربری OpenVPN", "مالک (تلگرام)", "سرور", "وضعیت",
                       "تاریخ انقضا", "مصرف (بایت)", "حجم مجاز (بایت)",
                       "اتصال همزمان", "آخرین اتصال"])
            _aq = select(UserAccount).order_by(UserAccount.id)
            if support_admin_id is not None:
                _aq = (_aq.join(User, User.id == UserAccount.user_id)
                       .where(User.support_admin_id == support_admin_id))
            rows = db.scalars(_aq).all()
            for a in rows:
                u = db.get(User, a.user_id) if a.user_id else None
                s = db.get(MikroTikServer, a.server_id)
                ws.append([a.username, u.telegram_id if u else "بدون مالک",
                           s.name if s else "", a.status, _fmt_dt(a.expires_at),
                           a.volume_used_bytes, a.volume_limit_bytes,
                           a.concurrent_limit, _fmt_dt(a.last_connected_at)])
            return _finish(wb, ws, "مصرف کاربران")

    raise ValueError(f"نوع خروجی نامعتبر است: {kind}")
