"""آپدیت ربات از داخل تلگرام: git pull (fast-forward) + نصب وابستگی‌ها.

این ماژول فقط توسط مدیر اصلی صدا زده می‌شود. هیچ فرمانی با shell اجرا نمی‌شود؛
همه دستورها به‌صورت آرایه‌ای و با timeout اجرا می‌گردند تا آپدیت خراب، ربات
در حال اجرا را از کار نیندازد (در صورت خطا، ری‌استارت انجام نمی‌شود).
"""
from __future__ import annotations
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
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


# ---------------------------------------------------------------------------
# انتخاب نسخه خاص (دانلود آرشیو تگ از GitHub) — نسخه 1.3.184
# ---------------------------------------------------------------------------
GITHUB_REPO_SLUG = "khkhhasan/OPENVPN-SALE-BOT-2"
_VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_VERSION_PLAIN_RE = re.compile(r"^\d+\.\d+\.\d+$")
# پوشه‌ها/فایل‌های زمان اجرا که هنگام نصب نسخه نباید لمس شوند
_SWITCH_SKIP_TOP = {".git", ".venv", "data", "__pycache__", ".env"}


def is_valid_version(version: str) -> bool:
    return bool(_VERSION_PLAIN_RE.match(str(version or "").strip()))


def version_key(version: str) -> tuple:
    parts = []
    for p in str(version or "").split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def _github_headers() -> dict:
    headers = {"User-Agent": "vpn-bot-updater",
               "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def list_recent_versions(limit: int = 60) -> list[str]:
    """فهرست تازه‌ترین نسخه‌های منتشرشده (تگ‌های vX.Y.Z) از GitHub؛ جدیدترین اول."""
    url = f"https://api.github.com/repos/{GITHUB_REPO_SLUG}/tags?per_page=100"
    req = urllib.request.Request(url, headers=_github_headers())
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return []
    vers = []
    for item in data if isinstance(data, list) else []:
        m = _VERSION_RE.match(str((item or {}).get("name") or ""))
        if m:
            vers.append(".".join(m.groups()))
    return sorted(set(vers), key=version_key, reverse=True)[:limit]


def _download_tarball(url: str, dest: str) -> None:
    req = urllib.request.Request(url, headers=_github_headers())
    with urllib.request.urlopen(req, timeout=180) as resp, open(dest, "wb") as f:
        shutil.copyfileobj(resp, f)


def _read_version_file(root: Path) -> str:
    try:
        txt = (root / "app" / "version.py").read_text(encoding="utf-8")
        m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', txt)
        return m.group(1) if m else ""
    except Exception:  # noqa: BLE001
        return ""


def _extract_release(archive: str, staging: Path) -> None:
    """استخراج امن آرشیو ریلیز: کامپوننت اول مسیر (پوشه repo-tag) حذف و
    از traversal و فایل‌های runtime جلوگیری می‌شود."""
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            parts = [p for p in Path(member.name).parts if p not in ("", ".", "..")]
            if len(parts) < 2:
                continue
            rel = Path(*parts[1:])
            if rel.parts[0] in _SWITCH_SKIP_TOP or "__pycache__" in rel.parts:
                continue
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with open(dest, "wb") as f:
                shutil.copyfileobj(src, f)


def apply_version(version: str) -> dict:
    """دانلود و نصب نسخه مشخص (تگ vX.Y.Z) روی REPO_DIR؛ فایل‌های runtime دست‌نخورده می‌مانند."""
    version = str(version or "").strip()
    if not is_valid_version(version):
        raise ValueError(f"فرمت نسخه نامعتبر است: {version}")
    before = repo_info()
    req_path = REPO_DIR / "requirements.txt"
    req_before = req_path.read_text(encoding="utf-8", errors="ignore") if req_path.exists() else None
    tmp = Path(tempfile.mkdtemp(prefix="botver-"))
    try:
        archive = tmp / "release.tar.gz"
        _download_tarball(
            f"https://github.com/{GITHUB_REPO_SLUG}/archive/refs/tags/v{version}.tar.gz",
            str(archive))
        staging = tmp / "src"
        staging.mkdir()
        _extract_release(str(archive), staging)
        found = _read_version_file(staging)
        if not is_valid_version(found):
            raise RuntimeError("آرشیو نسخه معتبر نیست (app/version.py پیدا نشد).")
        shutil.copytree(staging, REPO_DIR, dirs_exist_ok=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    deps_summary = "وابستگی‌ها بدون تغییر ماندند."
    req_after = req_path.read_text(encoding="utf-8", errors="ignore") if req_path.exists() else None
    if req_before != req_after:
        venv_python = REPO_DIR / ".venv" / "bin" / "python"
        py = str(venv_python) if venv_python.exists() else "python3"
        r2 = _run([py, "-m", "pip", "install", "-q", "-r", str(req_path)], timeout=600)
        if r2.returncode != 0:
            tail = "\n".join(((r2.stdout or "") + (r2.stderr or "")).splitlines()[-12:])
            raise RuntimeError(f"نصب وابستگی‌ها ناموفق بود:\n{tail}")
        deps_summary = "وابستگی‌ها نصب/به‌روز شدند."
    return {"target": version, "before": before,
            "after": repo_info(), "deps": deps_summary}

# ---------------------------------------------------------------------------
# نگاشت بیلدهای بک‌پورت (نسخه 1.3.279): شماره جدید = پایه + ۹۵
# ---------------------------------------------------------------------------
BACKPORT_OFFSET = 95
BACKPORT_MIN_PATCH = 185    # اولین شماره بک‌پورت (بر اساس 1.3.90)
BACKPORT_MAX_PATCH = 278    # آخرین شماره بک‌پورت (بر اساس 1.3.183)


def display_version(tag_version: str) -> tuple[str, bool]:
    """(نمایش نسخه پایه، آیا بیلد بک‌پورتِ دارای انتخاب نسخه است)"""
    parts = str(tag_version or "").split(".")
    if len(parts) == 3 and parts[0] == "1" and parts[1] == "3":
        try:
            p = int(parts[2])
        except ValueError:
            return tag_version, False
        if BACKPORT_MIN_PATCH <= p <= BACKPORT_MAX_PATCH:
            return f"1.3.{p - BACKPORT_OFFSET}", True
    return tag_version, False


def base_version() -> str:
    """شماره نسخه پایه این بیلد (فقط در بک‌پورت‌ها در version.py ثبت شده؛ وگرنه '')."""
    try:
        txt = (REPO_DIR / "app" / "version.py").read_text(encoding="utf-8")
        m = re.search(r'BASE_VERSION\s*=\s*"([^"]+)"', txt)
        return m.group(1) if m else ""
    except Exception:  # noqa: BLE001
        return ""
