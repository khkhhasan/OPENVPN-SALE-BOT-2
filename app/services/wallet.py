"""حسابداری کیف پول - موجودی همیشه از مجموع تراکنش‌ها محاسبه می‌شود (Immutable Ledger)."""
from __future__ import annotations
from typing import Optional

from sqlalchemy import func, select
from app.database import SessionLocal
from app.models import WalletTransaction, User, AuditLog


def compute_balance(db, user_id: int) -> int:
    """محاسبه موجودی از روی مجموع تراکنش‌ها (منبع حقیقت)."""
    credit = db.scalar(
        select(func.coalesce(func.sum(WalletTransaction.amount), 0)).where(
            WalletTransaction.user_id == user_id,
            WalletTransaction.type.in_(["credit", "adjust"]),
        )
    )
    debit = db.scalar(
        select(func.coalesce(func.sum(WalletTransaction.amount), 0)).where(
            WalletTransaction.user_id == user_id,
            WalletTransaction.type == "debit",
        )
    )
    return int(credit) - int(debit)


def _last_balance_after(db, user_id: int) -> int:
    row = db.scalar(
        select(WalletTransaction.balance_after)
        .where(WalletTransaction.user_id == user_id)
        .order_by(WalletTransaction.id.desc())
        .limit(1)
    )
    return int(row or 0)


def credit(user_id: int, amount: int, ref_type: str, ref_id: Optional[int] = None,
           note: str = "", created_by: Optional[int] = None) -> WalletTransaction:
    """واریز به کیف پول (تأیید رسید، هدیه، بازگشت وجه)."""
    with SessionLocal() as db:
        prev = _last_balance_after(db, user_id)
        new_bal = prev + amount
        # جلوگیری از موجودی منفی در صورت تبدیل اشتباه
        if new_bal < 0:
            new_bal = 0
        tx = WalletTransaction(
            user_id=user_id, type="credit", amount=amount,
            balance_after=new_bal, ref_type=ref_type, ref_id=ref_id,
            note=note, created_by=created_by,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return tx


def debit(user_id: int, amount: int, ref_type: str, ref_id: Optional[int] = None,
          note: str = "", created_by: Optional[int] = None) -> WalletTransaction:
    """برداشت از کیف پول (پرداخت سفارش)."""
    with SessionLocal() as db:
        prev = _last_balance_after(db, user_id)
        if prev < amount:
            raise ValueError("موجودی کیف پول ناکافی است")
        new_bal = prev - amount
        tx = WalletTransaction(
            user_id=user_id, type="debit", amount=amount,
            balance_after=new_bal, ref_type=ref_type, ref_id=ref_id,
            note=note, created_by=created_by,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return tx


def adjust(user_id: int, new_balance: int, note: str, created_by: int) -> WalletTransaction:
    """اصلاح موجودی توسط ادمین - همیشه با ثبت سند و دلیل (تغییر عدد خام ممنوع)."""
    with SessionLocal() as db:
        prev = _last_balance_after(db, user_id)
        delta = new_balance - prev
        tx = WalletTransaction(
            user_id=user_id,
            type="credit" if delta >= 0 else "debit",
            amount=abs(delta),
            balance_after=new_balance,
            ref_type="adjust",
            note=f"اصلاح موجودی توسط ادمین: {note}",
            created_by=created_by,
        )
        db.add(tx)
        db.add(AuditLog(
            actor_type="admin", actor_id=created_by, action="wallet_adjust",
            entity="user", entity_id=user_id,
            detail={"from": prev, "to": new_balance, "note": note},
        ))
        db.commit()
        db.refresh(tx)
        return tx


def get_balance(user_id: int) -> int:
    with SessionLocal() as db:
        return compute_balance(db, user_id)


def list_transactions(user_id: int, limit: int = 20) -> list[dict]:
    """آخرین تراکنش‌های کیف پول (برای نمایش تاریخچه به کاربر)."""
    with SessionLocal() as db:
        rows = db.scalars(
            select(WalletTransaction)
            .where(WalletTransaction.user_id == user_id)
            .order_by(WalletTransaction.id.desc())
            .limit(limit)
        ).all()
        return [{
            "id": r.id, "type": r.type, "amount": int(r.amount),
            "balance_after": int(r.balance_after), "ref_type": r.ref_type,
            "ref_id": r.ref_id, "note": r.note or "", "created_at": r.created_at,
        } for r in rows]


def total_liability() -> int:
    """مجموع موجودی کیف پول همه کاربران (بدهی سیستم به کاربران) با یک کوئری تجمیعی."""
    with SessionLocal() as db:
        credit = db.scalar(
            select(func.coalesce(func.sum(WalletTransaction.amount), 0)).where(
                WalletTransaction.type.in_(["credit", "adjust"])
            )
        ) or 0
        debit = db.scalar(
            select(func.coalesce(func.sum(WalletTransaction.amount), 0)).where(
                WalletTransaction.type == "debit"
            )
        ) or 0
        return int(credit) - int(debit)
