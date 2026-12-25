FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# سیستم‌های مورد نیاز (برای psycopg2 و منابع)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# دایرکتوری داده‌ها (با volume پایدار شود)
RUN mkdir -p /app/data/backups

# اجرای اولیه: ساخت جداول + بوت‌استرپ ادمین + اجرای ربات
CMD ["sh", "-c", "python -m app.init_db && python -m app.main"]
