"""آپدیت ربات از داخل تلگرام: git pull (fast-forward) + نصب وابستگی‌ها.

این ماژول فقط توسط مدیر اصلی صدا زده می‌شود. هیچ فرمانی با shell اجرا نمی‌شود؛
همه دستورها به‌صورت آرایه‌ای و با timeout اجرا می‌گردند تا آپدیت خراب، ربات
در حال اجرا را از کار نیندازد (در صورت خطا، ری‌استارت انجام نمی‌شود).
"""
from __future__ import annotations
import re
import subprocess
from pathlib import Path
from typing import Optional

from app.config import BASE_DIR
from app.version import APP_VERSION

REPO_DIR = Path(BASE_DIR)


def _run(cmd: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, cwd=str(REPO_DIR), capture_output=True, text=True, timeout=timeout,
    )


def _read_version() -> str:
    try:
        txt = (REPO_DIR / "app" / "version.py").read_text(encoding="utf-8")
        m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', txt)
        return m.group(1) if m else APP_VERSION
    except Exception:  # noqa: BLE001
        return APP_VERSION


def repo_info() -> dict:
    """اطلاعات نسخه/کامیت/وضعیت فعلی ریپو (بدون اجرای شبکه)."""
    def _git(*args: str, default: str = "—") -> str:
        try:
            r = _run(["git", "-C", str(REPO_DIR), *args], timeout=15)
            out = (r.stdout or "").strip()
            return out.splitlines()[0] if out else default
        except Exception:  # noqa: BLE001
            return default

    status = _git("status", "--porcelain", default="")
    return {
        "version": _read_version(),
        "commit": _git("rev-parse", "--short", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(status),
    }


def pull_and_install_deps() -> dict:
    """دریافت آپدیت از GitHub (fast-forward) و نصب requirements در صورت تغییر کد."""
    before = repo_info()
    r = _run(["git", "-C", str(REPO_DIR), "pull", "--ff-only"], timeout=180)
    output = ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode != 0:
        tail = "\n".join(output.splitlines()[-12:])
        raise RuntimeError(f"git pull ناموفق بود:\n{tail}")
    after = repo_info()
    updated = before["commit"] != after["commit"]
    deps_summary = "بدون تغییر کد، وابستگی جدیدی نصب نشد."
    if updated:
        req = REPO_DIR / "requirements.txt"
        venv_python = REPO_DIR / ".venv" / "bin" / "python"
        py = str(venv_python) if venv_python.exists() else "python3"
        r2 = _run([py, "-m", "pip", "install", "-q", "-r", str(req)], timeout=600)
        if r2.returncode != 0:
            tail = "\n".join(((r2.stdout or "") + (r2.stderr or "")).splitlines()[-12:])
            raise RuntimeError(f"نصب وابستگی‌ها ناموفق بود:\n{tail}")
        deps_summary = "وابستگی‌ها نصب/به‌روز شدند."
    return {
        "updated": updated,
        "before": before,
        "after": after,
        "output": "\n".join(output.splitlines()[-8:]),
        "deps": deps_summary,
    }
