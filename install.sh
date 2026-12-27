#!/usr/bin/env bash
# =====================================================================
#  نصب یک‌دستوری ربات فروش OpenVPN (تلگرام + MikroTik User Manager)
#
#  روش اجرا:
#    1) روی Ubuntu (VPS یا کانتینر MikroTik):
#         git clone https://github.com/khkhhasan/OPENVPN-SALE-BOT-2.git
#         cd OPENVPN-SALE-BOT-2 && sudo ./install.sh
#    2) بدون clone (دانلود فایل و اجرای آن؛ اول مسیر عادی/IPv6 و اگر نشد IPv4؛ روی کانتینر MikroTik که root هستید sudo لازم نیست):
#         curl -fsSL --connect-timeout 15 --retry 3 -o /tmp/install.sh https://raw.githubusercontent.com/khkhhasan/OPENVPN-SALE-BOT-2/main/install.sh || curl -4 -fsSL --connect-timeout 15 --retry 3 -o /tmp/install.sh https://raw.githubusercontent.com/khkhhasan/OPENVPN-SALE-BOT-2/main/install.sh && bash /tmp/install.sh
#
#  اسکریپت به‌صورت خودکار: پیشنیازهای apt (git/python/venv/supervisor) را نصب،
#  .env را می‌سازد/تکمیل می‌کند (در حین نصب فقط توکن ربات و آیدی مدیر اصلی را
#  می‌پرسد؛ نیازی به ویرایش دستی .env نیست)، کلید Fernet را تولید می‌کند،
#  venv و وابستگی‌ها را نصب، init_db را اجرا و سرویس را راه می‌اندازد؛ روی
#  سیستمی که systemd دارد با systemd وگرنه با supervisor (مناسب کانتینر
#  MikroTik که systemd ندارد). سرور MikroTik و اطلاعات کارت بعداً از داخل
#  پنل مدیریت خود ربات اضافه/تنظیم می‌شوند.
#
#  اجرای بدون تعامل (خودکار): فقط این دو متغیر را قبل از اجرا export کنید:
#    export TELEGRAM_BOT_TOKEN=... SUPER_ADMIN_IDS=123456
# =====================================================================
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
export PYTHONUNBUFFERED=1

REPO_URL="${VPN_BOT_REPO:-https://github.com/khkhhasan/OPENVPN-SALE-BOT-2.git}"
log()  { printf '\n==> %s\n' "$*"; }
warn() { printf '\n[!] %s\n' "$*" >&2; }
die()  { printf '\n[X] خطا: %s\n' "$*" >&2; exit 1; }

if [ "${1:-}" = "--help" ]; then
  [ -f "${BASH_SOURCE[0]:-}" ] && grep '^#' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' || true
  exit 0
fi

# ---------- دسترسی روت (با sudo خودکار اگر لازم باشد) ----------
if [ "$(id -u)" -ne 0 ]; then
  SRC_FILE="${BASH_SOURCE[0]:-}"
  if command -v sudo >/dev/null 2>&1 && [ -n "$SRC_FILE" ] && [ -f "$SRC_FILE" ]; then
    exec sudo bash "$SRC_FILE" "$@"
  fi
  die "این اسکریپت باید با root اجرا شود؛ مثال: sudo ./install.sh  یا  curl ... | sudo bash"
fi

# ---------- ورودی تعاملی از ترمینال (حتی وقتی اسکریپت با pipe اجرا می‌شود) ----------
HAVE_TTY=0
if [ -t 0 ]; then HAVE_TTY=1; fi
if [ "$HAVE_TTY" -eq 0 ] && [ -r /dev/tty ]; then
  if { exec </dev/tty; } 2>/dev/null; then HAVE_TTY=1; fi
fi
# بازگشت اکو ترمینال موقع خروج (حتی اگر وسط واردکردن توکن Ctrl+C شود)
trap 'stty echo 2>/dev/null || true' EXIT

ask_value() { # $1=label $2=current $3=secret(0/1) -> VALUE (اگر مقدار دارد نمی‌پرسد)
  local label="$1" current="${2:-}" secret="${3:-0}"
  VALUE="$current"
  [ -n "$current" ] && return 0
  [ "$HAVE_TTY" -eq 1 ] || return 0
  # اکو ترمینال را روشن کن تا کاربر حروف تایپ‌شده را ببیند (در بعضی ترمینال‌های
  # کانتینر MikroTik اکو خاموش است و ورودی کاملاً نامرئی می‌شود)
  stty echo 2>/dev/null || true
  printf '%s' "$label"
  if [ "$secret" = "1" ]; then
    # ورودی مخفی با نمایش یک نقطه به‌ازای هر حرف؛ کاربر می‌بیند تایپ می‌شود ولی توکن لو نمی‌رود
    local _ch=""
    VALUE=""
    while true; do
      IFS= read -r -n1 -s _ch || break
      case "$_ch" in
        $'\n'|$'\r'|'') break ;;
        $'\177'|$'\b')
          if [ -n "$VALUE" ]; then VALUE="${VALUE%?}"; printf '\b \b'; fi
          ;;
        *)
          VALUE="$VALUE$_ch"; printf '•'
          ;;
      esac
    done
    printf '\n'
    stty echo 2>/dev/null || true
  else
    read -r VALUE || VALUE=""
  fi
}

# ---------- پیشنیازهای سیستمی (Ubuntu/Debian) ----------
command -v apt-get >/dev/null 2>&1 || die "apt-get یافت نشد؛ این نصب‌کننده برای Ubuntu/Debian است. روی Alpine از Docker image پروژه (Dockerfile) استفاده کنید."
# نصب باید روی IPv4، IPv6 و حالت دوگانه کار کند: اول apt عادی (بدون اجبار پروتکل) با
# تایم‌اوت امتحان می‌شود؛ اگر روی IPv6ِ بدون روت گیر کرد یا خطا داد، apt روی IPv4
# اجبار و دوباره تلاش می‌شود. کانفیگ اجبار IPv4 نصب‌های قبلی هم اول پاک می‌شود تا
# روی سیستم IPv6-only مانع وصل‌شدن apt نشود.
rm -f /etc/apt/apt.conf.d/99vpn-bot-force-ipv4 2>/dev/null || true
# اگر resolv.conf هیچ nameserver نداشت (کانتینر MikroTik)، DNS عمومی خودکار اضافه می‌شود تا apt/clone/download گیر نکند
if ! grep -q '^nameserver' /etc/resolv.conf 2>/dev/null; then
  log "nameserver در /etc/resolv.conf یافت نشد؛ افزودن خودکار 8.8.8.8 و 1.1.1.1 ..."
  printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' >>/etc/resolv.conf 2>/dev/null || warn "افزودن خودکار nameserver ناموفق بود؛ شبکه/DNS را بررسی کنید."
fi
# پیشنیازها فقط اگر نصب نباشند خودکار با apt نصب می‌شوند (در همه مسیرهای نصب، قبل از clone/pull و venv)؛
# اگر همه از قبل حاضر باشند apt اصلاً اجرا نمی‌شود تا روی شبکه خراب بی‌جهت گیر نکند.
MISSING_PKGS=""
command -v git >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS git"
command -v curl >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS curl"
command -v tar >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS tar"
dpkg -s ca-certificates >/dev/null 2>&1 && [ -f /etc/ssl/certs/ca-certificates.crt ] || MISSING_PKGS="$MISSING_PKGS ca-certificates"
command -v python3 >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS python3"
dpkg -s python3-venv >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS python3-venv"
dpkg -s python3-pip >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS python3-pip"
if [ -n "$MISSING_PKGS" ]; then
  log "نصب خودکار پیشنیازهای نصب‌نبوده ($MISSING_PKGS) ..."
  APT_TIMEOUT=""
  command -v timeout >/dev/null 2>&1 && APT_TIMEOUT="timeout 180"
  if ! $APT_TIMEOUT apt-get update -qq >>/tmp/vpn-bot-apt.log 2>&1; then
    warn "apt update در حالت عادی ناموفق بود یا طول کشید؛ تلاش دوباره با اجبار IPv4 ..."
    printf 'Acquire::ForceIPv4 "true";\n' >/etc/apt/apt.conf.d/99vpn-bot-force-ipv4 2>/dev/null || true
    $APT_TIMEOUT apt-get update -qq >>/tmp/vpn-bot-apt.log 2>&1 || { cat /tmp/vpn-bot-apt.log >&2; die "apt-get update ناموفق بود؛ اتصال اینترنت و منابع apt را بررسی کنید (لاگ: /tmp/vpn-bot-apt.log)."; }
  fi
  # shellcheck disable=SC2086 -- $MISSING_PKGS عمداً چند کلمه‌ای است
  apt-get install -y -qq --no-install-recommends $MISSING_PKGS >>/tmp/vpn-bot-apt.log 2>&1 \
    || { cat /tmp/vpn-bot-apt.log >&2; die "نصب پیشنیازهای apt ناموفق بود؛ لاگ: /tmp/vpn-bot-apt.log"; }
else
  log "همه پیشنیازهای سیستمی (git, curl, tar, ca-certificates, python3, python3-venv, python3-pip) از قبل نصب‌اند؛ apt اجرا نمی‌شود."
fi
# supervisor و openssh-server اختیاری‌اند: نبودشان نصب را متوقف نمی‌کند
if ! command -v supervisord >/dev/null 2>&1; then
  apt-get install -y -qq supervisor >>/tmp/vpn-bot-apt.log 2>&1 || {
    apt-get install -y -qq software-properties-common >>/tmp/vpn-bot-apt.log 2>&1 || true
    add-apt-repository -y universe >>/tmp/vpn-bot-apt.log 2>&1 || true
    apt-get update -qq >>/tmp/vpn-bot-apt.log 2>&1 || true
    apt-get install -y -qq supervisor >>/tmp/vpn-bot-apt.log 2>&1 || warn "supervisor نصب نشد؛ روی این سیستم باید systemd موجود باشد."
  }
fi
dpkg -s openssh-server >/dev/null 2>&1 || apt-get install -y -qq openssh-server >>/tmp/vpn-bot-apt.log 2>&1 || warn "openssh-server نصب نشد (اختیاری؛ برای SSH جداگانه نصب کنید)."

# ---------- انتخاب پایتون (>=3.11 ترجیح، >=3.10 با هشدار) ----------
py_minor() { "$1" -c 'import sys; print(sys.version_info.minor)' 2>/dev/null || echo 99; }
pick_python() {
  local v
  if command -v python3 >/dev/null 2>&1 && [ "$(py_minor python3)" -ge 11 ]; then
    echo python3; return 0
  fi
  for v in 3.14 3.13 3.12 3.11; do
    command -v "python$v" >/dev/null 2>&1 && { echo "python$v"; return 0; }
  done
  command -v python3.10 >/dev/null 2>&1 && { echo python3.10; return 0; }
  return 1
}
PYTHON_BIN="$(pick_python || true)"
if [ -z "$PYTHON_BIN" ]; then
  for v in 3.11 3.12 3.13; do
    apt-get install -y -qq "python$v" "python$v-venv" >>/tmp/vpn-bot-apt.log 2>&1 || true
    PYTHON_BIN="$(pick_python || true)"
    [ -n "$PYTHON_BIN" ] && break
  done
fi
if [ -z "$PYTHON_BIN" ] && command -v python3 >/dev/null 2>&1 && [ "$(py_minor python3)" -ge 10 ]; then
  warn "پایتون 3.11+ یافت نشد؛ با python3 نسخه $(python3 --version) ادامه می‌دهم (توصیه: ایمیج Ubuntu 24.04 با Python 3.12)."
  PYTHON_BIN="python3"
fi
[ -n "$PYTHON_BIN" ] || die "پایتون 3.10+ یافت نشد؛ ابتدا آن را نصب کنید (مثلاً apt install python3 python3-venv) و دوباره اجرا کنید."
log "پایتون انتخاب‌شده: $($PYTHON_BIN --version)"

# ---------- پوشه پروژه: همین فولدر یا clone/update خودکار ----------
is_repo_dir() { [ -f "$1/app/main.py" ] && [ -f "$1/requirements.txt" ]; }
SCRIPT_DIR=""
SRC_FILE="${BASH_SOURCE[0]:-}"
if [ -n "$SRC_FILE" ] && [ -f "$SRC_FILE" ]; then
  SCRIPT_DIR="$(cd "$(dirname -- "$SRC_FILE")" && pwd)"
fi
if [ -n "$SCRIPT_DIR" ] && is_repo_dir "$SCRIPT_DIR"; then
  REPO_DIR="$SCRIPT_DIR"
else
  REPO_DIR="${VPN_BOT_DIR:-/root/OPENVPN-SALE-BOT-2}"
  GIT_TIMEOUT=""
  command -v timeout >/dev/null 2>&1 && GIT_TIMEOUT="timeout 600"
  if is_repo_dir "$REPO_DIR"; then
    log "به‌روزرسانی پروژه موجود در $REPO_DIR ..."
    $GIT_TIMEOUT git -C "$REPO_DIR" pull --ff-only || warn "git pull ناموفق بود؛ با کد موجود ادامه می‌دهم."
  elif [ -e "$REPO_DIR" ] && [ -n "$(ls -A "$REPO_DIR" 2>/dev/null || true)" ]; then
    die "پوشه $REPO_DIR وجود دارد ولی پروژه نیست؛ مسیر دیگری با VPN_BOT_DIR بدهید."
  else
    log "دریافت پروژه از گیت‌هاب در $REPO_DIR ..."
    mkdir -p "$(dirname "$REPO_DIR")"
    if ! $GIT_TIMEOUT git clone "$REPO_URL" "$REPO_DIR"; then
      warn "git clone ناموفق بود یا طول کشید؛ دریافت خودکار tarball از GitHub (اول عادی، سپس IPv4) ..."
      REPO_TARBALL_URL="${REPO_URL%.git}/archive/refs/heads/main.tar.gz"
      _TGZ="$(mktemp)"
      if curl -fsSL --connect-timeout 15 --retry 3 -o "$_TGZ" "$REPO_TARBALL_URL" || curl -4 -fsSL --connect-timeout 15 --retry 3 -o "$_TGZ" "$REPO_TARBALL_URL"; then
        mkdir -p "$REPO_DIR"
        tar -xzf "$_TGZ" -C "$REPO_DIR" --strip-components=1 || { rm -f "$_TGZ"; die "بازکردن tarball دانلودشده ناموفق بود."; }
      else
        rm -f "$_TGZ"
        die "دریافت پروژه از GitHub ناموفق بود؛ اتصال اینترنت و DNS را بررسی کنید و دوباره اجرا کنید."
      fi
      rm -f "$_TGZ"
    fi
  fi
fi
case "$REPO_DIR" in /*) ;; *) REPO_DIR="$PWD/$REPO_DIR";; esac
cd "$REPO_DIR"
log "پوشه پروژه: $REPO_DIR"

# ---------- ساخت/تکمیل .env (عدم بازنویسی اسرار موجود) ----------
ENV_FILE="$REPO_DIR/.env"
[ -f "$ENV_FILE" ] || cp "$REPO_DIR/.env.example" "$ENV_FILE"
get_env_value() { awk -F= -v k="$1" '$1==k{print substr($0,length(k)+2)}' "$ENV_FILE" | tail -n 1; }
set_env_value() {
  local key="$1" val="$2" tmp
  tmp="$(mktemp)"
  grep -v "^${key}=" "$ENV_FILE" >"$tmp" || true
  printf '%s=%s\n' "$key" "$val" >>"$tmp"
  mv "$tmp" "$ENV_FILE"
}
TOKEN_CUR="${TELEGRAM_BOT_TOKEN:-$(get_env_value TELEGRAM_BOT_TOKEN)}"
case "$TOKEN_CUR" in *yourtokenhere*|"123456:ABC"*) TOKEN_CUR="";; esac
SUPER_CUR="${SUPER_ADMIN_IDS:-$(get_env_value SUPER_ADMIN_IDS)}"
[ "$SUPER_CUR" = "123456789,987654321" ] && SUPER_CUR=""
CARD_NO_CUR="${CARD_NUMBER:-$(get_env_value CARD_NUMBER)}"
case "$CARD_NO_CUR" in *XXXX*) CARD_NO_CUR="";; esac
CARD_HOLDER_CUR="${CARD_HOLDER:-$(get_env_value CARD_HOLDER)}"
[ "$CARD_HOLDER_CUR" = "نام صاحب حساب" ] && CARD_HOLDER_CUR=""
CARD_NOTE_CUR="${CARD_NOTE:-$(get_env_value CARD_NOTE)}"
MT_HOST_CUR="${MIKROTIK_DEFAULT_HOST:-$(get_env_value MIKROTIK_DEFAULT_HOST)}"
MT_USER_CUR="${MIKROTIK_DEFAULT_USER:-$(get_env_value MIKROTIK_DEFAULT_USER)}"
MT_PASS_CUR="${MIKROTIK_DEFAULT_PASS:-$(get_env_value MIKROTIK_DEFAULT_PASS)}"
DB_CUR="${DATABASE_URL:-$(get_env_value DATABASE_URL)}"
KEY_CUR="${ENCRYPTION_KEY:-$(get_env_value ENCRYPTION_KEY)}"
case "$KEY_CUR" in change_me*|"") KEY_CUR="";; esac

log "Enter only the bot token and the super-admin Telegram ID below. The MikroTik server and card details are configured later inside the bot admin panel; no manual .env editing is needed."
while ! [[ "$TOKEN_CUR" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]]; do
  [ "$HAVE_TTY" -eq 1 ] || break
  [ -z "$TOKEN_CUR" ] || warn "Invalid bot token format (should look like 123456:ABC...); please enter again:"
  TOKEN_CUR=""
  ask_value "Telegram bot token from @BotFather: " "$TOKEN_CUR" 1; TOKEN_CUR="$VALUE"
done
log "✅ Bot token received."
while ! [[ "$SUPER_CUR" =~ ^[0-9]+(,[0-9]+)*$ ]]; do
  [ "$HAVE_TTY" -eq 1 ] || break
  [ -z "$SUPER_CUR" ] || warn "Invalid admin ID format (numbers and commas only); please enter again:"
  SUPER_CUR=""
  ask_value "Super admin Telegram numeric ID (comma-separated): " "$SUPER_CUR" 0; SUPER_CUR="$VALUE"
done
log "✅ Super admin ID: $SUPER_CUR"

[ -n "$TOKEN_CUR" ] || die "TELEGRAM_BOT_TOKEN خالی است؛ export TELEGRAM_BOT_TOKEN=... بگذارید یا ترمینال تعاملی اجرا کنید."
[[ "$TOKEN_CUR" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || die "فرمت توکن تلگرام درست نیست (باید مثل 123456:ABC... باشد)."
[ -n "$SUPER_CUR" ] || die "SUPER_ADMIN_IDS خالی است؛ export SUPER_ADMIN_IDS=123456 بگذارید یا ترمینال تعاملی اجرا کنید."
[[ "$SUPER_CUR" =~ ^[0-9]+(,[0-9]+)*$ ]] || die "فرمت SUPER_ADMIN_IDS درست نیست (فقط عدد و کاما)."

if [ -z "$KEY_CUR" ]; then
  KEY_CUR="$($PYTHON_BIN -c 'import os,base64;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
  log "کلید Fernet جدید ساخته و داخل .env ذخیره شد؛ حتماً از .env بکاپ بگیرید (گم‌شدن آن = از دست رفتن رمزهای ذخیره‌شده)."
fi
set_env_value TELEGRAM_BOT_TOKEN "$TOKEN_CUR"
set_env_value SUPER_ADMIN_IDS "$SUPER_CUR"
set_env_value DATABASE_URL "${DB_CUR:-sqlite:///./data/app.db}"
set_env_value ENCRYPTION_KEY "$KEY_CUR"
set_env_value CARD_NUMBER "$CARD_NO_CUR"
set_env_value CARD_HOLDER "$CARD_HOLDER_CUR"
set_env_value CARD_NOTE "$CARD_NOTE_CUR"
set_env_value MIKROTIK_DEFAULT_HOST "$MT_HOST_CUR"
set_env_value MIKROTIK_DEFAULT_USER "${MT_USER_CUR:-admin}"
set_env_value MIKROTIK_DEFAULT_PASS "$MT_PASS_CUR"
chmod 600 "$ENV_FILE" || true
mkdir -p "$REPO_DIR/data/backups"

# ---------- venv و وابستگی‌ها ----------
if ! "$REPO_DIR/.venv/bin/python" -c 'import sys' >/dev/null 2>&1; then
  rm -rf "$REPO_DIR/.venv"
  log "ساخت محیط مجازی Python ..."
  "$PYTHON_BIN" -m venv "$REPO_DIR/.venv"
fi
log "نصب وابستگی‌های پایتون (requirements.txt) ..."
"$REPO_DIR/.venv/bin/python" -m pip install -q --upgrade pip
"$REPO_DIR/.venv/bin/python" -m pip install -r "$REPO_DIR/requirements.txt" \
  || die "نصب وابستگی‌ها ناموفق بود؛ اتصال اینترنت و فضای دیسک را چک کنید و دوباره اجرا کنید."

# ---------- اسکریپت اجرای ربات (init_db هر استارت + اجرای ربات) ----------
cat >"$REPO_DIR/run-bot.sh" <<'EOS'
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p data/backups
.venv/bin/python -m app.init_db
exec .venv/bin/python -m app.main
EOS
chmod +x "$REPO_DIR/run-bot.sh"

log "ساخت/به‌روزرسانی دیتابیس (init_db) ..."
(cd "$REPO_DIR" && .venv/bin/python -m app.init_db)

# ---------- اجرا: systemd اگر هست، وگرنه supervisor ----------
is_systemd() { [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1 && systemctl --version >/dev/null 2>&1; }
SERVICE_MODE=""
if is_systemd; then
  SERVICE_MODE="systemd"
  log "ثبت سرویس systemd (vpn-bot) ..."
  cat >"/etc/systemd/system/vpn-bot.service" <<EOF
[Unit]
Description=OpenVPN Sale Bot (Telegram + MikroTik User Manager)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$REPO_DIR
ExecStart=/bin/bash $REPO_DIR/run-bot.sh
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable vpn-bot >/dev/null 2>&1 || true
  systemctl enable --now ssh >/dev/null 2>&1 || systemctl enable --now sshd >/dev/null 2>&1 || true
  systemctl restart vpn-bot
  sleep 2
  if systemctl is-active --quiet vpn-bot; then
    log "سرویس vpn-bot فعال است."
  else
    warn "سرویس فعال نشده؛ آخرین لاگ:"
    journalctl -u vpn-bot -n 100 --no-pager >&2 || true
    die "اجرای اولیه ناموفق بود؛ لاگ بالا را بررسی کنید."
  fi
else
  SERVICE_MODE="supervisor"
  command -v supervisord >/dev/null 2>&1 || die "نه systemd هست نه supervisor نصب شد؛ روی ایمیج Ubuntu جدیدتر (با systemd) یا supervisor نصب‌شده اجرا کنید."
  log "ثبت اجرای supervisor (مناسب کانتینر MikroTik بدون systemd) ..."
  SUP_CONF="$REPO_DIR/supervisord.conf"
  cat >"$SUP_CONF" <<EOF
[supervisord]
nodaemon=false
logfile=$REPO_DIR/supervisord.log
pidfile=$REPO_DIR/supervisord.pid

[program:vpn-bot]
command=/bin/bash $REPO_DIR/run-bot.sh
directory=$REPO_DIR
autostart=true
autorestart=true
startsecs=3
stdout_logfile=$REPO_DIR/bot.log
stderr_logfile=$REPO_DIR/bot.log
EOF
  if [ -f "$REPO_DIR/supervisord.pid" ] && kill -0 "$(cat "$REPO_DIR/supervisord.pid" 2>/dev/null)" 2>/dev/null; then
    supervisorctl -c "$SUP_CONF" restart vpn-bot || supervisorctl -c "$SUP_CONF" update
  else
    supervisord -c "$SUP_CONF"
  fi
  sleep 3
  if supervisorctl -c "$SUP_CONF" status vpn-bot >/dev/null 2>&1; then
    log "ربات با supervisor اجرا شد."
  else
    warn "وضعیت supervisor مشخص نیست؛ آخرین لاگ bot.log:"
    tail -n 100 "$REPO_DIR/bot.log" >&2 || true
    die "اجرای اولیه ناموفق بود؛ لاگ بالا را بررسی کنید."
  fi
fi

# ---------- خلاصه نهایی ----------
VERSION="$(grep -E '^APP_VERSION' "$REPO_DIR/app/version.py" | cut -d'"' -f2 || echo '?')"
printf '\n==================================================\n'
printf 'نصب کامل شد ✅\n'
printf 'نسخه ربات: %s\nپوشه پروژه: %s\nحالت اجرا: %s\n' "$VERSION" "$REPO_DIR" "$SERVICE_MODE"
printf 'در تلگرام ربات را /start کنید (مدیر مستقیم وارد پنل مدیریت می‌شود).\n'
if [ "$SERVICE_MODE" = "systemd" ]; then
  printf 'مدیریت: systemctl status|restart vpn-bot | journalctl -u vpn-bot -f\n'
else
  printf 'مدیریت: supervisorctl -c %s/supervisord.conf status|restart vpn-bot\n' "$REPO_DIR"
  printf 'لاگ: tail -f %s/bot.log\n' "$REPO_DIR"
  printf '\nاگر داخل کانتینر MikroTik هستید: در تنظیمات کانتینر، Command را روی:\n  /bin/bash %s/run-bot.sh\nبگذارید و Start on Boot را فعال کنید.\n' "$REPO_DIR"
fi
printf 'آپدیت بعدی: git pull --ff-only و سپس ری‌استارت سرویس (یا دکمه «آپدیت ربات» در پنل مدیریت).\n'
printf '==================================================\n'
