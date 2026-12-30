"""دستیار تغییر از راه دور داخل ربات (نسخه 1.3.149) — فقط برای صاحب ربات.

این ماژول دو قابلیت را برای آی‌دی تلگرام ثابت REMOTE_OWNER_TG_ID فراهم می‌کند:
1) اجرای دستور shell روی سرور (run_live_shell) برای کارهای فوری مثل git pull.
2) دستیار هوش مصنوعی تغییر کد: روی یک کپی موقت (shadow) از ریپو کار می‌کند،
   تست‌ها را آنجا اجرا می‌کند و diff را برمی‌گرداند؛ اعمال روی ریپوی زنده فقط
   با تأیید صریح صاحب ربات در تلگرام انجام می‌شود (apply_pending).

کلید API دستیار در تنظیمات سیستم (ai_agent_*) نگه داشته می‌شود و هیچ‌وقت در
خروجی ابزارها/لاگ‌ها چاپ نمی‌شود. کپی موقت شامل .env و data نیست.
API پیش‌فرض OpenAI-compatible است (chat/completions + tools)؛ آدرس پایه و مدل
از پنل «کنترل از راه دور» قابل تغییر است (مثلاً OpenRouter).
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from app.services import admin_service

logger = logging.getLogger(__name__)

AI_API_KEY_SETTING = "ai_agent_api_key"
AI_BASE_URL_SETTING = "ai_agent_base_url"
AI_MODEL_SETTING = "ai_agent_model"
AI_PENDING_SETTING = "ai_agent_pending"
DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
MAX_STEPS = 15
TOOL_OUTPUT_LIMIT = 8000
READ_LIMIT = 20000
AGENT_SHELL_TIMEOUT = 120
LIVE_SHELL_TIMEOUT = 60
TEST_TIMEOUT = 900

_IGNORE_NAMES = {
    ".git", ".venv", "venv", "__pycache__", "data", "uploads", "node_modules",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox",
    "build", "dist", "out", "target", ".ai_pending.json",
}
_IGNORE_SUFFIXES = (".pyc", ".pyo")

_DENY_SUBSTRINGS = (
    "sudo ", "mkfs", "dd if=", "shutdown", "reboot", "poweroff", "halt",
    ":(){", "chmod -r 777 /", ">/dev/sd", "of=/dev/sd", "iptables -f",
    "userdel", "passwd ",
)
_DENY_REGEXES = [
    re.compile(r"\b(curl|wget)\b[^|\n]*\|\s*(sh|bash)\b"),
    re.compile(r"\brm\s+-[a-z]*r[a-z]*f\s+/(\s|$)"),
    re.compile(r"\brm\s+-[a-z]*r[a-z]*f\s+~"),
]


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _ignore(_dirpath, names):
    return [n for n in names
            if n in _IGNORE_NAMES or n == ".env" or n.endswith(_IGNORE_SUFFIXES)]


def _is_ignored_rel(rel: str) -> bool:
    parts = set(Path(rel).parts)
    return bool(parts & _IGNORE_NAMES) or Path(rel).name == ".env" \
        or str(rel).endswith(_IGNORE_SUFFIXES)


# ---------------------------------------------------------------------------
# تنظیمات کلید/مدل دستیار (در دیتابیس؛ کلید هیچ‌وقت نمایش کامل داده نمی‌شود)
# ---------------------------------------------------------------------------

def ai_settings() -> dict:
    key = (admin_service.get_setting(AI_API_KEY_SETTING, "") or "").strip()
    base = (admin_service.get_setting(AI_BASE_URL_SETTING, "") or "").strip().rstrip("/")
    model = (admin_service.get_setting(AI_MODEL_SETTING, "") or "").strip()
    masked = ("••••" + key[-4:]) if len(key) > 4 else ("••••" if key else "ثبت نشده است")
    return {
        "api_key": key,
        "base_url": base or DEFAULT_BASE_URL,
        "model": model or DEFAULT_MODEL,
        "configured": bool(key),
        "key_masked": masked,
    }


def set_ai_setting(field: str, value: str) -> None:
    mapping = {
        "key": AI_API_KEY_SETTING,
        "base_url": AI_BASE_URL_SETTING,
        "model": AI_MODEL_SETTING,
    }
    if field not in mapping:
        raise ValueError("فیلد ناشناخته تنظیمات دستیار است")
    v = str(value or "").strip()
    if v == "-":
        v = ""
    admin_service.set_setting(mapping[field], v)


# ---------------------------------------------------------------------------
# فضای کاری موقت (shadow copy) و ابزارهای فایل
# ---------------------------------------------------------------------------

def prepare_workdir(src_root=None) -> Path:
    src = Path(src_root or repo_root())
    wd = Path(tempfile.mkdtemp(prefix="vpn_ai_agent_"))
    shutil.copytree(src, wd, dirs_exist_ok=True, ignore=_ignore)
    return wd


def _safe_join(workdir, rel) -> Path:
    rel_s = str(rel or "").strip()
    if not rel_s:
        raise ValueError("مسیر خالی است")
    base = Path(workdir).resolve()
    target = (base / rel_s).resolve()
    if target != base and base not in target.parents:
        raise ValueError("مسیر خارج از فضای کاری دستیار است")
    return target


def tool_list_files(workdir, rel: str = "") -> str:
    base = _safe_join(workdir, rel or ".")
    if not base.exists():
        raise ValueError("مسیر یافت نشد")
    if base.is_file():
        return base.name
    out = []
    for p in sorted(base.rglob("*")):
        r = p.relative_to(Path(workdir).resolve())
        if _is_ignored_rel(str(r)):
            continue
        out.append(str(r) + ("/" if p.is_dir() else ""))
        if len(out) >= 300:
            out.append("… (ادامه دارد)")
            break
    return "\n".join(out) or "(خالی)"


def tool_read_file(workdir, rel: str) -> str:
    p = _safe_join(workdir, rel)
    if not p.is_file():
        raise ValueError("فایل یافت نشد")
    txt = p.read_text(encoding="utf-8", errors="replace")
    if len(txt) > READ_LIMIT:
        return txt[:READ_LIMIT] + "\n… (ادامه فایل بریده شد)"
    return txt


def tool_write_file(workdir, rel: str, content: str) -> str:
    p = _safe_join(workdir, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(content or ""), encoding="utf-8")
    return f"نوشته شد: {rel}"


def tool_edit_file(workdir, rel: str, old_text: str, new_text: str) -> str:
    p = _safe_join(workdir, rel)
    if not p.is_file():
        raise ValueError("فایل یافت نشد")
    txt = p.read_text(encoding="utf-8")
    old = str(old_text or "")
    cnt = txt.count(old)
    if cnt != 1:
        raise ValueError(f"متن قدیمی دقیقاً یک بار باید در فایل باشد (تعداد یافت‌شده: {cnt})")
    p.write_text(txt.replace(old, str(new_text or "")), encoding="utf-8")
    return f"ویرایش شد: {rel}"


# ---------------------------------------------------------------------------
# اجرای shell (دستیار: در کپی موقت با env پاک؛ دستی: روی سرور زنده)
# ---------------------------------------------------------------------------

def _denied(command: str) -> bool:
    c = str(command or "")
    low = c.lower()
    if any(d in low for d in _DENY_SUBSTRINGS):
        return True
    return any(rx.search(c) for rx in _DENY_REGEXES)


def _agent_env() -> dict:
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ")
           if k in os.environ}
    env.setdefault("PATH", os.defpath)
    return env


def _clean_env() -> dict:
    env = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(s in ku for s in ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY", "APIKEY")):
            continue
        env[k] = v
    return env


def _run_shell(cwd, command: str, timeout: int, env: dict):
    try:
        pr = subprocess.run(str(command), shell=True, cwd=str(cwd),
                            capture_output=True, text=True,
                            timeout=int(timeout or 60), env=env)
        out = ((pr.stdout or "") + (pr.stderr or "")).strip()
        return pr.returncode, out
    except subprocess.TimeoutExpired:
        return -1, "⏰ مهلت اجرای دستور تمام شد."
    except FileNotFoundError as e:
        return -1, f"خطا: {e}"


def _trunc(out: str) -> str:
    if len(out) > TOOL_OUTPUT_LIMIT:
        return out[:TOOL_OUTPUT_LIMIT] + "\n… (خروجی بریده شد)"
    return out


def tool_run_shell(workdir, command: str, timeout=AGENT_SHELL_TIMEOUT) -> str:
    if _denied(command):
        raise ValueError("این دستور برای دستیار مجاز نیست (دستور سیستمی/خطرناک).")
    rc, out = _run_shell(workdir, command, timeout, _agent_env())
    out = _trunc(out)
    return f"[خروج {rc}]\n{out}" if out else f"[خروج {rc}] (بدون خروجی)"


def run_live_shell(command: str, timeout=LIVE_SHELL_TIMEOUT) -> str:
    """اجرای دستور روی سرور زنده (فقط صاحب ربات از پنل صدا می‌زند)."""
    cmd = str(command or "").strip()
    if not cmd:
        return "⚠️ دستور خالی بود."
    logger.info("REMOTE SHELL (owner): %s", cmd[:200])
    rc, out = _run_shell(repo_root(), cmd, timeout, _clean_env())
    out = _trunc(out)
    return f"[خروج {rc}]\n{out}" if out else f"[خروج {rc}] (بدون خروجی)"


# ---------------------------------------------------------------------------
# کلاینت هوش مصنوعی (OpenAI-compatible) و حلقه ابزارها
# ---------------------------------------------------------------------------

TOOLS = [
    {"type": "function", "function": {
        "name": "list_files",
        "description": "List files in the workspace (relative paths).",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string", "default": ""}},
                       "required": []}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a text file in the workspace.",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Create or overwrite a text file in the workspace.",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string"},
                                      "content": {"type": "string"}},
                       "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "edit_file",
        "description": "Replace one exact unique text block in a file.",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string"},
                                      "old_text": {"type": "string"},
                                      "new_text": {"type": "string"}},
                       "required": ["path", "old_text", "new_text"]}}},
    {"type": "function", "function": {
        "name": "run_shell",
        "description": ("Run a shell command inside the workspace copy "
                        "(no sudo, no secrets in env). Use for py_compile and tests."),
        "parameters": {"type": "object",
                       "properties": {"command": {"type": "string"},
                                      "timeout": {"type": "integer", "default": 120}},
                       "required": ["command"]}}},
]

SYSTEM_PROMPT = (
    "You are a careful software engineer modifying a copy of the 'vpn-bot' Telegram bot "
    "repository (Python, SQLAlchemy, python-telegram-bot) in the current workspace. "
    "Use the tools to explore first (list_files/read_file), then make minimal edits with "
    "edit_file/write_file. After editing, run shell checks: compile changed Python files "
    "(python3 -m py_compile <files>) and try running the test suite "
    "(python3 tests/test_core.py) if dependencies are available; report honestly whether "
    "tests passed. If you make a releasable change, bump the patch version in "
    "app/version.py and update the version-string assertions in tests/test_core.py to the "
    "same new version. This codebase uses Persian UI strings/comments; keep new "
    "user-facing text in Persian and match the existing style. Never try to read .env or "
    "secrets (not present here), never use sudo or network pipes; stay inside the "
    "workspace. Do NOT commit or push — the owner reviews your diff and approves "
    "separately. When finished, reply with a short Persian summary: what changed, which "
    "files, and the test result."
)


class OpenAICompatibleClient:
    def __init__(self, api_key: str, base_url: str, model: str):
        self.api_key = api_key
        self.base_url = str(base_url or DEFAULT_BASE_URL).rstrip("/")
        self.model = model

    def complete(self, messages):
        import requests  # lazy: استارت ربات سبک بماند

        resp = requests.post(
            f"{self.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"},
            json={"model": self.model, "messages": messages,
                  "tools": TOOLS, "tool_choice": "auto"},
            timeout=180)
        if resp.status_code >= 400:
            raise RuntimeError(
                f"خطای سرویس هوش مصنوعی (HTTP {resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("پاسخ خالی از سرویس هوش مصنوعی دریافت شد")
        return choices[0].get("message") or {}


def _execute_tool(workdir, name: str, args_raw) -> str:
    try:
        args = json.loads(args_raw or "{}")
    except Exception:  # noqa: BLE001
        return "ERROR: آرگومان ابزار JSON معتبر نیست"
    if not isinstance(args, dict):
        args = {}
    try:
        if name == "list_files":
            return tool_list_files(workdir, args.get("path", ""))
        if name == "read_file":
            return tool_read_file(workdir, args.get("path", ""))
        if name == "write_file":
            return tool_write_file(workdir, args.get("path", ""), args.get("content", ""))
        if name == "edit_file":
            return tool_edit_file(workdir, args.get("path", ""),
                                  args.get("old_text", ""), args.get("new_text", ""))
        if name == "run_shell":
            return tool_run_shell(workdir, args.get("command", ""),
                                  int(args.get("timeout") or AGENT_SHELL_TIMEOUT))
        return f"ERROR: ابزار ناشناخته {name}"
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


def run_agent_task(task_text: str, client, workdir, max_steps=MAX_STEPS) -> dict:
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": str(task_text or "").strip()}]
    summary = ""
    steps = 0
    for _ in range(int(max_steps or MAX_STEPS)):
        steps += 1
        msg = client.complete(messages) or {}
        messages.append(msg)
        calls = msg.get("tool_calls") or []
        if not calls:
            summary = str(msg.get("content") or "").strip()
            break
        for call in calls:
            fn = call.get("function") or {}
            result = _execute_tool(workdir, fn.get("name", ""), fn.get("arguments", ""))
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                             "content": result[:TOOL_OUTPUT_LIMIT]})
    if not summary:
        summary = "دستیار به سقف مراحل رسید؛ تغییرات ممکن است ناقص باشد و نیاز به بررسی دارد."
    return {"summary": summary, "steps": steps}


# ---------------------------------------------------------------------------
# diff، اعمال روی ریپوی زنده، و حافظه «تغییر آماده»
# ---------------------------------------------------------------------------

def _collect_files(root):
    out = {}
    root = Path(root)
    if not root.exists():
        return out
    for p in root.rglob("*"):
        if p.is_dir() or p.is_symlink():
            continue
        try:
            rel = p.relative_to(root).as_posix()
        except ValueError:
            continue
        if _is_ignored_rel(rel):
            continue
        out[rel] = p
    return out


def build_changed_files(src_root, workdir) -> list:
    src = _collect_files(src_root)
    wd = _collect_files(workdir)
    changed = []
    for rel in sorted(set(src) | set(wd)):
        if rel in src and rel in wd:
            try:
                if src[rel].read_bytes() == wd[rel].read_bytes():
                    continue
            except OSError:
                continue
            changed.append({"path": rel, "kind": "modified"})
        elif rel in wd:
            changed.append({"path": rel, "kind": "added"})
        else:
            changed.append({"path": rel, "kind": "deleted"})
    return changed


def make_diff(src_root, workdir, changed, max_chars: int = 12000) -> str:
    parts = []
    for ch in changed or []:
        rel = ch["path"]
        a = Path(src_root) / rel
        b = Path(workdir) / rel
        try:
            at = a.read_text(encoding="utf-8") if a.exists() else ""
            bt = b.read_text(encoding="utf-8") if b.exists() else ""
        except (UnicodeDecodeError, OSError):
            parts.append(f"--- {rel} (باینری/قابل نمایش نیست)")
            continue
        d = list(difflib.unified_diff(at.splitlines(), bt.splitlines(),
                                      fromfile=f"a/{rel}", tofile=f"b/{rel}",
                                      lineterm=""))
        if d:
            parts.extend(d)
    txt = "\n".join(parts)
    if len(txt) > max_chars:
        txt = txt[:max_chars] + "\n… (ادامه diff بریده شد)"
    return txt


def apply_changes(src_root, workdir, changed) -> None:
    src = Path(src_root)
    wd = Path(workdir)
    for ch in changed or []:
        rel = ch["path"]
        dst = src / rel
        if ch["kind"] == "deleted":
            try:
                dst.unlink()
            except FileNotFoundError:
                pass
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(wd / rel, dst)


def _discard_workdir(workdir) -> None:
    try:
        p = Path(workdir).resolve()
        tmp = Path(tempfile.gettempdir()).resolve()
        if p.parent == tmp and p.name.startswith("vpn_ai_agent_"):
            shutil.rmtree(p, ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass


def save_pending(workdir, summary, changed) -> dict:
    manifest = {"workdir": str(workdir), "summary": str(summary or ""),
                "changed": list(changed or []), "created": time.time()}
    admin_service.set_setting(AI_PENDING_SETTING,
                              json.dumps(manifest, ensure_ascii=False))
    return manifest


def load_pending():
    raw = admin_service.get_setting(AI_PENDING_SETTING, "") or ""
    if not raw.strip():
        return None
    try:
        m = json.loads(raw)
    except Exception:  # noqa: BLE001
        admin_service.set_setting(AI_PENDING_SETTING, "")
        return None
    if not isinstance(m, dict) or not m.get("workdir") \
            or not Path(str(m["workdir"])).exists():
        admin_service.set_setting(AI_PENDING_SETTING, "")
        return None
    return m


def clear_pending() -> None:
    m = load_pending()
    if m:
        _discard_workdir(m.get("workdir", ""))
    admin_service.set_setting(AI_PENDING_SETTING, "")


def choose_python(src_root):
    src = Path(src_root)
    for cand in (src / ".venv" / "bin" / "python", src / "venv" / "bin" / "python"):
        if cand.exists():
            return str(cand)
    return sys.executable


def run_tests_in(workdir, python_exe=None, timeout=TEST_TIMEOUT):
    exe = python_exe or choose_python(repo_root())
    rc, out = _run_shell(Path(workdir),
                         f"{shlex.quote(str(exe))} tests/test_core.py",
                         timeout, _agent_env())
    return (rc == 0), (out[-4000:] if out else "")


def prepare_task(task_text: str, src_root=None, client=None) -> dict:
    """اجرای وظیفه روی کپی موقت و ذخیره تغییر آماده برای تأیید صاحب ربات."""
    src = Path(src_root or repo_root())
    sett = ai_settings()
    if client is None:
        if not sett["configured"]:
            raise ValueError(
                "کلید API هوش مصنوعی تنظیم نشده است؛ از بخش «تنظیمات کلید AI» "
                "در همین پنل آن را وارد کنید.")
        client = OpenAICompatibleClient(sett["api_key"], sett["base_url"], sett["model"])
    clear_pending()
    wd = prepare_workdir(src)
    try:
        logger.info("AI AGENT task started: %s", str(task_text or "")[:200])
        res = run_agent_task(task_text, client, wd)
        changed = build_changed_files(src, wd)
        summary = res.get("summary", "")
        if not changed:
            _discard_workdir(wd)
            return {"status": "nochange", "summary": summary,
                    "steps": res.get("steps", 0), "changed": [], "diff": ""}
        save_pending(wd, summary, changed)
        logger.info("AI AGENT task done: %d changed files", len(changed))
        return {"status": "pending", "summary": summary,
                "steps": res.get("steps", 0), "changed": changed,
                "diff": make_diff(src, wd, changed)}
    except Exception:
        _discard_workdir(wd)
        raise


def _git(src, args, timeout: int = 120):
    try:
        pr = subprocess.run(["git", *args], cwd=str(src), capture_output=True,
                            text=True, timeout=int(timeout or 60))
        return pr.returncode, ((pr.stdout or "") + (pr.stderr or "")).strip()
    except Exception as e:  # noqa: BLE001
        return -1, str(e)


def apply_pending(src_root=None) -> dict:
    """تست در کپی موقت ← کپی روی ریپوی زنده ← کامیت/پوش/ری‌استارت (بهترین تلاش)."""
    src = Path(src_root or repo_root())
    m = load_pending()
    if not m:
        raise ValueError("تغییر آماده‌ای برای اعمال وجود ندارد.")
    wd = Path(m["workdir"])
    changed = m.get("changed") or []
    steps = []
    ok, tail = run_tests_in(wd, choose_python(src))
    steps.append("🧪 تست‌ها در کپی آزمایشی: "
                 + ("✅ قبول" if ok else "❌ رد — اعمال انجام نشد؛ تغییر آماده می‌ماند تا رد/دوباره تلاش شود"))
    if not ok:
        return {"ok": False, "stage": "tests", "steps": steps, "tail": tail,
                "changed": changed, "summary": m.get("summary", "")}
    apply_changes(src, wd, changed)
    steps.append("📁 فایل‌ها روی ریپوی زنده کپی شدند.")
    pys = [c["path"] for c in changed
           if c["path"].endswith(".py") and c["kind"] != "deleted"]
    if pys:
        cmd = " ".join([shlex.quote(choose_python(src)), "-m", "py_compile"]
                       + [shlex.quote(p) for p in pys])
        rc, out = _run_shell(src, cmd, 120, _clean_env())
        steps.append("🔍 کامپایل پایتون فایل‌های تغییرکرده: "
                     + ("✅" if rc == 0 else f"❌ {out[:400]}"))
    rc1, out1 = _git(src, ["add", "-A"], 60)
    steps.append("➕ git add: " + ("✅" if rc1 == 0 else f"❌ {out1[:200]}"))
    msg = "AI remote change: " + str(m.get("summary", "") or "remote change") \
        .replace("\n", " ")[:140]
    rc2, out2 = _git(src, ["-c", "user.name=ai-agent",
                           "-c", "user.email=ai-agent@vpn-bot.local",
                           "commit", "-m", msg], 120)
    nothing = "nothing to commit" in out2
    committed = rc2 == 0
    steps.append("💾 کامیت: " + ("✅" if committed else
                                  ("(چیزی برای کامیت نبود)" if nothing
                                   else f"❌ {out2[:200]}")))
    rc3, out3 = _git(src, ["push", "origin", "HEAD"], 180)
    pushed = rc3 == 0
    steps.append("🚀 پوش به گیت‌هاب: " + ("✅" if pushed else f"❌ {out3[:250]}"))
    clear_pending()
    steps.append("🧹 فضای کاری موقت پاک شد.")
    logger.info("AI AGENT applied: %s", steps)
    rc4, out4 = _run_shell(src, "supervisorctl restart vpn-bot", 60, _clean_env())
    steps.append("🔄 ری‌استارت سرویس vpn-bot: " + ("✅" if rc4 == 0 else
                 f"⚠️ انجام نشد ({(out4 or '')[:200]}); دستی ری‌استارت کنید."))
    return {"ok": bool(committed or nothing), "stage": "done", "steps": steps,
            "tail": tail, "changed": changed, "summary": m.get("summary", ""),
            "pushed": pushed, "restarted": rc4 == 0}
