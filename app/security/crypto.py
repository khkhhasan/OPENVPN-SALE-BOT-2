"""رمزنگاری فیلدهای حساس (رمز عبور میکروتیک، رمز کانفیگ و غیره)."""
from __future__ import annotations
from cryptography.fernet import Fernet, InvalidToken
from app.config import settings


def _key() -> bytes:
    k = settings.encryption_key.strip().encode()
    if not k:
        # در حالت توسعه بدون کلید، خطای صریح بده (نباید ساکت ادامه دهد)
        raise RuntimeError(
            "ENCRYPTION_KEY تنظیم نشده است. یک کلید Fernet تولید و در .env قرار دهید."
        )
    return k


def encrypt(plaintext: str) -> str:
    if not plaintext:
        return ""
    return Fernet(_key()).encrypt(plaintext.encode()).decode()


def decrypt(token: str) -> str:
    if not token:
        return ""
    try:
        return Fernet(_key()).decrypt(token.encode()).decode()
    except InvalidToken:
        # احتمالاً رشته به‌صورت plaintext ذخیره شده (مهاجرت از نسخه قدیمی)
        return token

def encrypt_bytes(data: bytes) -> bytes:
    """رمزنگاری باینری (برای فایل بکاپ) با همان کلید Fernet."""
    return Fernet(_key()).encrypt(data)


def decrypt_bytes(token: bytes) -> bytes:
    """رمزگشایی باینری (برای بازیابی بکاپ)."""
    return Fernet(_key()).decrypt(token)
