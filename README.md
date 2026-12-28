# 🤖 ربات فروش OpenVPN متصل به MikroTik (RouterOS 7 + User Manager)

سامانه فروش و مدیریت سرویس OpenVPN از طریق ربات تلگرام (فارسی، راست‌چین، Inline Keyboard)
که کاربران OpenVPN را روی یک یا چند MikroTik از طریق **User Manager (RADIUS)** می‌سازد،
تمدید و مدیریت می‌کند؛ با کیف پول دفترکل (Ledger)، پرداخت کارت‌به‌کارت با تأیید رسید،
پورسانت/تخفیف معرف در کیف پول با Snapshot، اکانت تست و زمان‌بند انقضا/مصرف/بکاپ/یادآوری.

> **پرداخت و کیف پول:** تخفیف معرفِ خریدار پس از خرید به کیف پول او و پاداش معرف به
> کیف پول معرف واریز می‌شود و خریدار می‌تواند در خرید بعدی (دکمه «کسر موجودی از مبلغ
> کل» در صفحه تأیید، اختیاری) موجودی کیف پولش را از مبلغ کل کم کند — باقی‌مانده با
> کارت پرداخت می‌شود و در صورت رد رسید، کسر کیف پول کامل بازگردانده می‌شود. هر مدیر
> می‌تواند از «💳 کارت پرداخت من» کارت اختصاصی خودش را ثبت کند تا کاربرانِ پشتیبانی‌شده‌اش
> به کارت او واریز کنند و رسیدشان را خودش تأیید کند؛ در غیر این صورت کارت مدیر اصلی
> نمایش داده می‌شود. روی **تمدید** هم تخفیف خریدار به کیف پول او واریز می‌شود و پاداش
> معرف تقسیم می‌گردد: در تمدید اولِ اکانت، اگر معرف غیر از مدیر میانی باشد پاداش نصف‌نصف
> بین معرف و مدیر میانی تقسیم می‌شود و در تمدیدهای بعدی کل درصد پاداش به مدیر میانی
> می‌رسد (معرف دیگر پاداشی نمی‌گیرد).

> **اصل معماری:** دیتابیس منبع حقیقت تجاری است (مالکیت، سفارش، کیف پول، انقضا) و
> MikroTik/User Manager لایه اجراست (اعمال محدودیت حجم/زمان/اتصال همزمان و قطع سشن).
> اگر اتصال به سرور قطع شود، پول کاربر یا گم نمی‌شود (سفارش لغو + بازگشت وجه) یا اکانت
> دوبار ساخته نمی‌شود (Idempotency در همه لایه‌ها).

---

## ۱) نصب و اجرا

### نصب یک‌دستوری خودکار — Ubuntu و کانتینر MikroTik (پیشنهاد اصلی)

روی **Ubuntu معمولی (VPS)** یا **Ubuntu داخل کانتینر MikroTik** با اسکریپت `install.sh` نصب می‌شود؛ اسکریپت پیشنیازها (git/python/venv/supervisor/openssh)، ساخت `.venv` و نصب وابستگی‌ها، ساخت/تکمیل `.env` با پرسیدن **فقط توکن ربات و آیدی مدیر اصلی در حین نصب** (بدون نیاز به ویرایش دستی فایل؛ سرور MikroTik و اطلاعات کارت بعداً از داخل پنل مدیریت خود ربات اضافه می‌شوند)، تولید خودکار کلید Fernet، اجرای `init_db` و ثبت اجرای دائم را خودش انجام می‌دهد تا نصاب گیر نکند. پیشنیازها در هر چهار روش نصب (کلون، دانلود مستقیم، Docker و دستی) به‌صورت خودکار و فقط در صورت نبودن نصب می‌شوند.

دو روش مستقل وجود دارد؛ فقط یکی را اجرا کنید:

#### روش ۱) نصب با Clone

مناسب وقتی می‌خواهید پوشه پروژه روی سرور باشد و بعداً با `git pull` آپدیتش کنید:

```bash
# همه‌چیز خودکار: پیشنیازها + DNS + clone (فالبک tarball) + sudo/root
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"; { command -v git >/dev/null 2>&1 && command -v curl >/dev/null 2>&1 && dpkg -s ca-certificates >/dev/null 2>&1; } || { timeout 180 $SUDO apt-get update || { echo 'Acquire::ForceIPv4 "true";' | $SUDO tee /etc/apt/apt.conf.d/99vpn-bot-force-ipv4 >/dev/null && timeout 180 $SUDO apt-get update; }; $SUDO apt-get install -y git curl ca-certificates; }
grep -q '^nameserver' /etc/resolv.conf 2>/dev/null || printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' | $SUDO tee -a /etc/resolv.conf >/dev/null
timeout 600 git clone https://github.com/khkhhasan/OPENVPN-SALE-BOT-2.git || { curl -fsSL --connect-timeout 15 --retry 3 -o /tmp/vpn-bot.tar.gz https://github.com/khkhhasan/OPENVPN-SALE-BOT-2/archive/refs/heads/main.tar.gz || curl -4 -fsSL --connect-timeout 15 --retry 3 -o /tmp/vpn-bot.tar.gz https://github.com/khkhhasan/OPENVPN-SALE-BOT-2/archive/refs/heads/main.tar.gz; mkdir -p OPENVPN-SALE-BOT-2 && tar -xzf /tmp/vpn-bot.tar.gz -C OPENVPN-SALE-BOT-2 --strip-components=1; }
cd OPENVPN-SALE-BOT-2
if [ "$(id -u)" -eq 0 ]; then ./install.sh; else sudo ./install.sh; fi
```


#### روش ۲) نصب بدون Clone (دانلود مستقیم اسکریپت)

مناسب نصب سریع بدون clone دستی؛ خود اسکریپت پروژه را در مسیر پیش‌فرض `/root/OPENVPN-SALE-BOT-2` دریافت می‌کند (با متغیر `VPN_BOT_DIR` قابل تغییر است):

```bash
# همه‌چیز خودکار: پیشنیازها + DNS + دانلود (عادی، سپس IPv4) + sudo/root
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"; { command -v git >/dev/null 2>&1 && command -v curl >/dev/null 2>&1 && dpkg -s ca-certificates >/dev/null 2>&1; } || { timeout 180 $SUDO apt-get update || { echo 'Acquire::ForceIPv4 "true";' | $SUDO tee /etc/apt/apt.conf.d/99vpn-bot-force-ipv4 >/dev/null && timeout 180 $SUDO apt-get update; }; $SUDO apt-get install -y git curl ca-certificates; }
grep -q '^nameserver' /etc/resolv.conf 2>/dev/null || printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' | $SUDO tee -a /etc/resolv.conf >/dev/null
curl -fsSL --connect-timeout 15 --retry 3 -o /tmp/install.sh https://raw.githubusercontent.com/khkhhasan/OPENVPN-SALE-BOT-2/main/install.sh || curl -4 -fsSL --connect-timeout 15 --retry 3 -o /tmp/install.sh https://raw.githubusercontent.com/khkhhasan/OPENVPN-SALE-BOT-2/main/install.sh
if [ "$(id -u)" -eq 0 ]; then bash /tmp/install.sh; else sudo bash /tmp/install.sh; fi
```


#### هر دو روش چه کار می‌کنند؟

- روی سیستمی که **systemd** دارد (VPS معمولی)، سرویس `vpn-bot` ساخته و فعال می‌شود (`systemctl status|restart vpn-bot`، لاگ با `journalctl -u vpn-bot -f`).
- روی **کانتینر MikroTik** که systemd ندارد، ربات با **supervisor** اجرا می‌شود و اسکریپت در انتها روش تنظیم Command کانتینر روی `run-bot.sh` و فعال‌کردن Start on Boot را چاپ می‌کند.
- اجرای بدون تعامل هم ممکن است: قبل از اجرا فقط `TELEGRAM_BOT_TOKEN` و `SUPER_ADMIN_IDS` را `export` کنید (مسیر نصب را هم در صورت نیاز با `VPN_BOT_DIR` عوض کنید)؛ چیز دیگری برای نصب لازم نیست و سرور/کارت از داخل پنل ربات تنظیم می‌شود.
- اجرای دوباره اسکریپت روی نصب موجود، `.env` و دیتابیس فعلی را بازنویسی نمی‌کند و برای آپدیت هم قابل استفاده است.

### روش الف) Docker Compose

همه‌چیز در **یک بلوک** و کامل خودکار است؛ فقط کپی/پیست کنید و وقتی پرسید، توکن ربات و آیدی مدیر اصلی را وارد کنید:
```bash
# همه‌چیز خودکار: پیشنیازها + DNS + Docker + clone/فالبک tarball + ساخت .env + اجرا
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"; { command -v git >/dev/null 2>&1 && command -v curl >/dev/null 2>&1 && dpkg -s ca-certificates >/dev/null 2>&1; } || { timeout 180 $SUDO apt-get update || { echo 'Acquire::ForceIPv4 "true";' | $SUDO tee /etc/apt/apt.conf.d/99vpn-bot-force-ipv4 >/dev/null && timeout 180 $SUDO apt-get update; }; $SUDO apt-get install -y git curl ca-certificates; }
grep -q '^nameserver' /etc/resolv.conf 2>/dev/null || printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' | $SUDO tee -a /etc/resolv.conf >/dev/null
command -v docker >/dev/null 2>&1 || { timeout 180 $SUDO apt-get update || { echo 'Acquire::ForceIPv4 "true";' | $SUDO tee /etc/apt/apt.conf.d/99vpn-bot-force-ipv4 >/dev/null && timeout 180 $SUDO apt-get update; }; $SUDO apt-get install -y docker.io; $SUDO systemctl enable --now docker 2>/dev/null || true; }
docker compose version >/dev/null 2>&1 || $SUDO apt-get install -y docker-compose-v2 || $SUDO apt-get install -y docker-compose
timeout 600 git clone https://github.com/khkhhasan/OPENVPN-SALE-BOT-2.git || { curl -fsSL --connect-timeout 15 --retry 3 -o /tmp/vpn-bot.tar.gz https://github.com/khkhhasan/OPENVPN-SALE-BOT-2/archive/refs/heads/main.tar.gz || curl -4 -fsSL --connect-timeout 15 --retry 3 -o /tmp/vpn-bot.tar.gz https://github.com/khkhhasan/OPENVPN-SALE-BOT-2/archive/refs/heads/main.tar.gz; mkdir -p OPENVPN-SALE-BOT-2 && tar -xzf /tmp/vpn-bot.tar.gz -C OPENVPN-SALE-BOT-2 --strip-components=1; }
cd OPENVPN-SALE-BOT-2
cat > /tmp/vpn-docker-setup.sh <<'EOF'
#!/usr/bin/env bash
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"
if [ -f .env ] && grep -qE '^TELEGRAM_BOT_TOKEN=[0-9]+:' .env && grep -qE '^SUPER_ADMIN_IDS=[0-9]' .env && grep -qE '^ENCRYPTION_KEY=.' .env; then
  echo ".env موجود است؛ همان استفاده می‌شود."
else
  TOKEN_INPUT=""
  while ! [[ "$TOKEN_INPUT" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]]; do
    [ -n "$TOKEN_INPUT" ] && echo "Invalid bot token format (should look like 123456:ABC...); please enter again:"
    read -r -p "Telegram bot token from @BotFather: " TOKEN_INPUT
  done
  ADMIN_INPUT=""
  while ! [[ "$ADMIN_INPUT" =~ ^[0-9]+(,[0-9]+)*$ ]]; do
    [ -n "$ADMIN_INPUT" ] && echo "Invalid admin ID format (numbers and commas only); please enter again:"
    read -r -p "Super admin Telegram numeric ID (comma-separated): " ADMIN_INPUT
  done
  if command -v openssl >/dev/null 2>&1; then
    ENC_KEY="$(openssl rand -base64 32 | tr '+/' '-_')"
  elif command -v python3 >/dev/null 2>&1; then
    ENC_KEY="$(python3 -c 'import os,base64;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
  else
    echo "openssl/python3 یافت نشد؛ نصب را از اول اجرا کنید."; exit 1
  fi
  cat > .env <<ENV_EOF
TELEGRAM_BOT_TOKEN=$TOKEN_INPUT
SUPER_ADMIN_IDS=$ADMIN_INPUT
ENCRYPTION_KEY=$ENC_KEY
DATABASE_URL=postgresql+psycopg2://vpnuser:strongpass@db:5432/vpn
LOG_LEVEL=INFO
ENV_EOF
  chmod 600 .env
  echo ".env ساخته شد (TELEGRAM_BOT_TOKEN / SUPER_ADMIN_IDS / ENCRYPTION_KEY)."
fi
$SUDO docker compose up -d --build
$SUDO docker compose ps
echo "ربات بالا آمد. برای دیدن لاگ: docker compose logs -f bot"
EOF
bash /tmp/vpn-docker-setup.sh
```
> بیلد ایمیج داخل `Dockerfile` هم مثل `install.sh` اول apt عادی (IPv6/دوگانه) را امتحان می‌کند و در صورت خطا با اجبار IPv4 ادامه می‌دهد؛ دریافت ایمیج‌ها (`postgres`) توسط Docker روی شبکه هاست انجام می‌شود و روی IPv4/IPv6 هر دو کار می‌کند. پیشنیازهای داخل ایمیج (git/curl/ca-certificates و بقیه) هم هنگام build خودکار با apt نصب می‌شوند.


### روش ب) .بدون Docker روی Ubuntu

همه‌چیز در **یک بلوک** و کامل خودکار است (همان `install.sh`: پیشنیازها + DNS + venv + ساخت `.env` با پرسیدن فقط توکن و آیدی مدیر + `init_db` + اجرای دائمی با systemd/supervisor)؛ فقط کپی/پیست کنید:
```bash
# همه‌چیز خودکار: پیشنیازها + DNS + دانلود install.sh (عادی، سپس IPv4) + اجرا
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"; { command -v git >/dev/null 2>&1 && command -v curl >/dev/null 2>&1 && dpkg -s ca-certificates >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1 && dpkg -s python3-venv >/dev/null 2>&1; } || { timeout 180 $SUDO apt-get update || { echo 'Acquire::ForceIPv4 "true";' | $SUDO tee /etc/apt/apt.conf.d/99vpn-bot-force-ipv4 >/dev/null && timeout 180 $SUDO apt-get update; }; $SUDO apt-get install -y git curl ca-certificates python3 python3-venv; }
grep -q '^nameserver' /etc/resolv.conf 2>/dev/null || printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' | $SUDO tee -a /etc/resolv.conf >/dev/null
curl -fsSL --connect-timeout 15 --retry 3 -o /tmp/install.sh https://raw.githubusercontent.com/khkhhasan/OPENVPN-SALE-BOT-2/main/install.sh || curl -4 -fsSL --connect-timeout 15 --retry 3 -o /tmp/install.sh https://raw.githubusercontent.com/khkhhasan/OPENVPN-SALE-BOT-2/main/install.sh
if [ "$(id -u)" -eq 0 ]; then bash /tmp/install.sh; else sudo bash /tmp/install.sh; fi
```

<div dir="rtl" align="right">

### بستر اجرا: Container میکروتیک یا VPS؟

معماری سیستم مستقل از محل اجراست؛ ربات هم با API معمولی (پورت 8728) و هم با API-SSL (پورت 8729) به MikroTik وصل می‌شود و انتخابش برای هر سرور از پنل مدیریت (سرورها ← ویرایش سرور ← «اتصال امن SSL») انجام می‌شود. اگر حالت انتخاب‌شده روی MikroTik در دسترس نباشد، ربات خودکار حالت دیگر (API در برابر API-SSL) را هم امتحان می‌کند، پس کافی است روی MikroTik دست‌کم یکی از api/api-ssl روشن باشد. در صفحه هر سرور دکمه «🔐 ساخت خودکار گواهی SSL» گواهی self-signed را روی خود MikroTik می‌سازد، به api-ssl اختصاص می‌دهد و سرویس را فعال می‌کند و دکمه «تست اتصال» هر دو پروتکل (API و API-SSL) را جدا تست کرده و نتیجه هرکدام را نشان می‌دهد. پورت api-ssl هم از تنظیمات سرور در ربات خوانده و هنگام ساخت گواهی روی MikroTik ست می‌شود. دکمه‌های «🔓 بازکردن API معمولی» و «🔓 بازکردن API-SSL» در صفحه هر سرور جدا جدا هستند و هرکدام فقط همان سرویس را روی MikroTik فعال می‌کند؛ پورت هرکدام را از تنظیمات سرور در ربات می‌خواند و ست می‌کند (برای api-ssl اول گواهی ساخته/اختصاص داده می‌شود و به api دست زده نمی‌شود). دکمه‌های «🔒 بستن API معمولی» و «🔒 بستن API-SSL» در صفحه هر سرور هرکدام فقط همان پورت را روی MikroTik می‌بندند و هرگز هر دو با هم بسته نمی‌شوند: اگر پروتکل دیگر خاموش باشد یا اتصال از طریق آن تست نشود، بستن رد می‌شود تا ارتباط ربات با MikroTik قطع نشود. در قسمت هاست سرور، آی‌پی و دامنه هر دو قبول‌اند و با دامنه (به‌جای آی‌پی) اتصال API-SSL هم کار می‌کند؛ گواهی‌های MikroTik معمولاً self-signed هستند و ربات آن‌ها را بدون بررسی hostname می‌پذیرد. API معمولی (بدون SSL) فقط روی شبکه خصوصی/VPN استفاده شود، چون روی اینترنت اطلاعات ورود به‌صورت متن ساده ردوبدل می‌شود.

- **VPS مستقل (توصیه ما):** پایدارتر، منابع و لاگ و بکاپ ساده‌تر، آپدیت بدون دست‌کاری CHR.
- **Container داخل MikroTik CHR:** ممکن است اگر معماری ایمیج با CHR شما یکی باشد (معمولاً x86_64)
  و منابع کافی داشته باشید؛ اما Container میکروتیک محدودیت حافظه/نرم‌افزاری دارد و
  خود CHR هم با بار سشن‌ها درگیر است. برای شروع امن، VPS بگیرید و فقط پورت API/API-SSL
  انتخاب‌شده روی MikroTik را با Firewall به IP ربات محدود کنید.

</div>

### ثبت سرور MikroTik در سیستم
سرور پیش‌فرض از `.env` (`MIKROTIK_DEFAULT_*`) در اولین اجرا ثبت می‌شود. برای افزودن/تغییر بعدی:
```bash
python3 - <<'PY'
from app.database import SessionLocal
from app.models import MikroTikServer
from app.security.crypto import encrypt
with SessionLocal() as db:
    db.add(MikroTikServer(name="DE-2", host="203.0.113.10", api_port=8729, use_ssl=True,
                          username="admin", password_encrypted=encrypt("THE_PASSWORD"),
                          ovpn_port=1194, ovpn_proto="tcp", location_id=1))
    db.commit()
print("OK")
PY
```

---

## ۲) متغیرهای محیطی کلیدی (`.env`)
| متغیر | توضیح |
|---|---|
| `TELEGRAM_BOT_TOKEN` | توکن @BotFather |
| `SUPER_ADMIN_IDS` | آی‌دی عددی تلگرام مدیران اصلی (کاما جدا) |
| `DATABASE_URL` | در تولید PostgreSQL؛ توسعه: SQLite |
| `ENCRYPTION_KEY` | کلید Fernet — حیاتی و بدون جایگزین |
| `MIKROTIK_DEFAULT_HOST/USER/PASS` | سرور پیش‌فرض بوت‌استرپ |
| `MIKROTIK_API_PORT` | پورت API معمولی میکروتیک (پیش‌فرض 8728) |
| `MIKROTIK_API_SSL_PORT` | پورت API-SSL میکروتیک (پیش‌فرض 8729) |
| `MIKROTIK_DEFAULT_USE_SSL` | اتصال پیش‌فرض با کدام پورت باشد (true=API-SSL) |
| `CARD_NUMBER` / `CARD_HOLDER` / `CARD_NOTE` | اطلاعات کارت‌به‌کارت |
| `WALLET_MIN_CHARGE` / `WALLET_MAX_CHARGE` | سقف شارژ کیف پول |
| `BACKUP_DIR` / `BACKUP_RETENTION` / `BACKUP_TIME` / `BACKUP_CHANNEL_ID` | بکاپ روزانه؛ ساعت و کانال مقصد از پنل مدیریت هم قابل تنظیم‌اند |

## ۳) تست
```bash
python tests/test_core.py
```
تست‌ها (۲۶۳ مورد): مقداردهی اولیه، Ledger کیف پول و تاریخچه، Idempotency سفارش،
پورسانت Snapshot و تسویه، کد تخفیف، پروویژنینگ Mock (خرید/تمدید/اضافی/انتقال/تعلیق
بدون فروش مضاعف)، Import و Claim، تنظیم اتصال همزمان مدیر، پورت‌های API/API-SSL،
سرویس مدیریت و خروجی Excel، تیکت، گزارش، آرشیو سفارش، ساخت اپ ربات و قالب `.ovpn`،
حذف سرور، تزریق اعتبار به فایل `.ovpn` آپلودی، آموزش ویدئویی، دکمه‌های ناوبری نتیجه،
Import واقعی ROS7 (فیلد `name` و جدایی خطای PPP)، اجرای واقعی فراخوانی‌های تغییردهنده UM،
شروع تازه با `/start` و تست دود هندلرهای تلگرام (SSL دکمه‌ای/حذف/آپلود فایل و ویدئو/آپدیت).

گزارش خشک کاربران فعلی میکروتیک (برای مهاجرت، بدون هیچ تغییری):
```bash
python -m scripts.list_mikrotik_users 1
```

## ۴) امنیت و بهره‌برداری
- هیچ توکن/رمزی در کد نیست؛ همه از `.env` می‌آیند و رمز میکروتیک در DB رمزنگاری شده است.
- تمام عملیات مالی و حساس در `AuditLog` و `WalletTransaction` ثبت می‌شود و حذف نمی‌گردد.
- بکاپ روزانه رمزنگاری‌شده (`.enc`) با تاریخ و ساعت ایران روی نام فایل ساخته و فقط به کانال مقصد ارسال می‌شود (اتصال کانال و ساعت روزانه به وقت ایران از پنل مدیریت ← بکاپ تنظیم می‌شود، ربات در کانال باید ادمین باشد)؛ بازیابی از همان صفحه پنل مدیریت (دکمه «بازگردانی» با بکاپ ایمنی خودکار) یا با `python -m scripts.restore_backup <file.enc>` انجام می‌شود؛
  کلید بازیابی همان `ENCRYPTION_KEY` است — آن را جدا و امن نگه دارید. پوشه `data/backups` را هم با دسترسی محدود نگه دارید.
- در فایروال میکروتیک، دسترسی API-SSL را فقط به IP سرور ربات بدهید.

## ۵) ساختار پروژه
```
app/
  config.py / database.py / init_db.py   تنظیمات، اتصال DB، بوت‌استرپ
  models.py                                اسکیمای کامل (~۳۰ جدول)
  security/crypto.py                       رمزنگاری فیلدهای حساس
  mikrotik/client.py                       اتصال API-SSL امن (librouteros)
  mikrotik/user_manager.py                 پروفایل/لیمیت UM، ساخت/تمدید/حذف کاربر، آمار، Import
  services/wallet.py                       دفترکل کیف پول
  services/orders.py                       سفارش، Idempotency، پورسانت Snapshot، شارژ
  services/provisioning.py                 فعال‌سازی Idempotent روی میکروتیک (خرید/تمدید)
  services/admin_service.py                  CRUD و گزارش‌های پنل مدیریت
  services/export.py                         خروجی Excel (.xlsx)
  bot/main.py                                روتر ربات (کاربر/مدیر/رسید)
  bot/user_handlers.py                       فلوهای کاربر (خرید، اکانت، آموزش، تیکت، Claim)
  bot/admin_handlers.py                      پنل مدیریت کامل داخل ربات
  bot/common.py                              دسترسی‌ها، تعمیرات، متن/منوی پویا، کانفیگ OVPN
  scheduler/jobs.py                        انقضا، سینک مصرف، بکاپ رمزنگاری‌شده، یادآوری، تمدید خودکار
scripts/list_mikrotik_users.py             گزارش خشک کاربران فعلی میکروتیک
scripts/restore_backup.py                  بازیابی بکاپ رمزنگاری‌شده
tests/test_core.py                         تست‌های هسته
```

## ۶) انتشار روی GitHub
این پروژه یک ریپوی Git آماده و کامیت‌شده است (فایل `.env` و داده‌ها با `.gitignore` خارج از ریپو می‌مانند).
برای انتشار روی GitHub خودتان:

```bash
# ۱) در github.com یک ریپوی خالی (بدون README) بسازید، مثلاً: vpn-telegram-bot
git remote add origin https://github.com/<username>/vpn-telegram-bot.git
git push -u origin main
```

یا بدون Git، پوشه پروژه را دانلود و در صفحه ریپو با گزینه **uploading an existing file** بارگذاری کنید.
قبل از انتشار نهایی بررسی کنید که `.env` واقعی داخل پوشه نباشد (فقط `.env.example` منتشر شود).

### نسخه‌بندی و آپدیت
- نسخه در `app/version.py` (`APP_VERSION`) تعریف می‌شود و در پنل مدیریت نمایش داده می‌شود؛ هر آپدیت قابلیت‌دار MINOR و هر فیکس کوچک PATCH بالا می‌رود.
  بعد از کامیت، تگ گیت زده و پوش می‌شود: `git tag vX.Y.Z && git push origin vX.Y.Z`
  با پوش تگ، GitHub Actions خودکار برای همان نسخه یک Release جدا می‌سازد و متن Release را از `CHANGELOG.md` می‌گیرد؛ توضیح تغییرات هر نسخه در Release خودش و `CHANGELOG.md` است، نه بالای README.
- **آپدیت از داخل تلگرام:** مدیر اصلی از پنل مدیریت ← «🔄 آپدیت ربات» ← «دریافت و نصب آپدیت»؛
  ربات خودش `git pull --ff-only` می‌زند، وابستگی‌ها را نصب می‌کند و راه‌اندازی مجدد می‌شود.
  (روی سرور، ریپو باید همان پوشه‌ای باشد که ربات از آن اجرا می‌شود و `git pull` بدون پسورد کار کند — ریپوی عمومی یا SSH key روی سرور.)
- آپدیت دستی معادل:
  ```bash
  cd /root/OPENVPN-SALE-BOT-2
  git pull --ff-only
  .venv/bin/pip install -q -r requirements.txt
  supervisorctl restart vpn-bot   # یا روش ری‌استارت محیط شما
  ```
