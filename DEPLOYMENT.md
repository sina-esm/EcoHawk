# اجرای EcoHawk روی سرور

این راهنما برای پایلوت بات تلگرام روی سرور لینوکسی با Docker Compose است. PostgreSQL، بات و دو فرایند دریافت نرخ در شبکهٔ کانتینرها اجرا می‌شوند. فایل انتشار پورت عمومی یا سرویس HTTP برای پنل Django تعریف نمی‌کند.

## راه‌اندازی

در سرور، از پوشهٔ پروژه اجرا کنید.

```bash
umask 077
cp -n .env.production.example .env.production
```

در `.env.production` مقدارهای کلید Django، رمز PostgreSQL، کلید ارزهام و توکن بات را وارد کنید. برای تولید کلید Django یا رمز دیتابیس می‌توانید هر بار `openssl rand -hex 32` بزنید. فایل تنظیمات روی سرور و خارج از Git نگه داشته می‌شود.

```bash
docker compose --env-file .env.production -f compose.production.yaml config -q
docker compose --env-file .env.production -f compose.production.yaml up -d --build
docker compose --env-file .env.production -f compose.production.yaml ps -a
docker compose --env-file .env.production -f compose.production.yaml logs --tail=80 bot radar currencies
```

سرویس `migrate` باید با کد صفر تمام شود. سرویس‌های `bot`، `radar` و `currencies` پس از آماده‌شدن دیتابیس و موفقیت مهاجرت اجرا می‌شوند. قبل از روشن‌کردن بات سرور، نمونهٔ محلی را در صورت استفاده از همان توکن متوقف کنید.

## بررسی روی میزبان

1. در لاگ، اتصال بات به تلگرام و دست‌کم یک دریافت موفق برای هر دو بخش نرخ را بررسی کنید.
2. در چت خصوصی، `/start`، `/summary`، `/watchlist` و `/deal` را امتحان کنید. در یک گروه آزمایشی، کارت inline و ویرایش پیام سنجاق‌شده پس از نرخ تازه را بررسی کنید.
3. پیش از بازکردن دسترسی عمومی، شرایط پلن و پوشش بازنشر داده در بات و گروه‌های تلگرام را با ارزهام بررسی کنید. [مستندات ارزهام](https://arzhaam.ir/docs)
4. اگر تاریخچه یا کاربران اجرای محلی باید منتقل شوند، آن انتقال را پیش از شروع دریافت روی دیتابیس سرور روی یک نسخهٔ آزمایشی بررسی کنید. حجم PostgreSQL سرور در راه‌اندازی اول خالی است.

## بکاپ و آپدیت

پیش از تغییر نسخه، از دیتابیس سرور بکاپ بگیرید. لازم است دست‌کم یک‌بار بازیابی بکاپ در دیتابیسی جدا تست شود.

```bash
umask 077
mkdir -p backups
docker compose --env-file .env.production -f compose.production.yaml exec -T db \
  sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  > "backups/ecohawk-$(date -u +%Y%m%dT%H%M%SZ).dump"
```

برای نصب نسخهٔ تازه، ابتدا فرایندهای فعلی را متوقف کنید.

```bash
docker compose --env-file .env.production -f compose.production.yaml stop bot radar currencies
```

سپس کد نسخهٔ تازه را روی سرور قرار دهید و فرمان `up -d --build` بخش راه‌اندازی را اجرا کنید. پس از مهاجرت، دوباره وضعیت و لاگ‌ها را بررسی کنید. بکاپ و نسخهٔ قبلی کد را تا پایان تست نگه دارید.
