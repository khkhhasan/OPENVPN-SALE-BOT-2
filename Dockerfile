FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# سیستم‌های مورد نیاز (برای psycopg2 و منابع)
# اول apt عادی (IPv6/دوگانه) با تایم‌اوت؛ اگر روی IPv6ِ بدون روت گیر کرد، اجبار IPv4 و تلاش دوباره
RUN (timeout 180 apt-get update || (echo 'Acquire::ForceIPv4 "true";' > /etc/apt/apt.conf.d/99vpn-bot-force-ipv4 && timeout 180 apt-get update)) \
    && apt-get install -y --no-install-recommends \
    gcc libpq-dev git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# دایرکتوری داده‌ها (با volume پایدار شود)
RUN mkdir -p /app/data/backups

# اجرای اولیه: ساخت جداول + بوت‌استرپ ادمین + اجرای ربات
CMD ["sh", "-c", "python -m app.init_db && python -m app.main"]
