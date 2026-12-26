<p align="center">
  <img src="./preview.png" alt="PGClockMG" width="720" />
</p>

<h1 align="center">PGClockMG</h1>

<p align="center" dir="rtl">مهاجرت به پاسارگارد، تغییر دیتابیس، ریستور و بکاپ خودکار</p>

<p align="center">
  <a href="https://github.com/Mrclocks/PGClockMG/releases/latest"><img src="https://img.shields.io/badge/version-6.0.1-2f6bff?style=flat-square" alt="v6.0.1" /></a>
  <img src="https://img.shields.io/badge/PasarGuard-5.6%20%7C%206-22c3e6?style=flat-square" alt="PasarGuard 5.6 | 6" />
  <img src="https://img.shields.io/badge/Ubuntu%20%7C%20Debian-555?style=flat-square" alt="Ubuntu | Debian" />
</p>

<p align="center"><b>فارسی</b> · <a href="README.en.md">English</a> · <a href="README.ru.md">Русский</a></p>

<div dir="rtl" align="right">

> ⚠️ قبل از مهاجرت یا ریستور یک بکاپ کامل بگیرید. خود پاسارگارد باید از قبل روی سرور نصب باشد.

## ✨ دو ابزار جدا

| ابزار | کار | پورت |
|---|---|---|
| 🧭 **PGClockMG** | ویزارد مهاجرت، ریستور و تغییر دیتابیس | `7000` |
| 💾 **PGClockBackup** | پنل بکاپ خودکار | `7001` |

هرکدام جدا نصب و حذف می‌شود و به دیگری کاری ندارد.

## 📥 نصب و به‌روزرسانی

<div dir="ltr" align="left">

```bash
sudo bash -c "$(curl -fsSL 'https://raw.githubusercontent.com/Mrclocks/PGClockMG/main/install.sh?v='$(date +%s))"
```

</div>

از منو گزینهٔ **۱** (ویزارد) یا **۲** (پنل بکاپ) را بزنید. در پایان، آدرس و توکن ورود نمایش داده می‌شود. حذف و مدیریت ریدایرکت هم در همین منو است.

<details>
<summary>نصب بدون سؤال</summary>

<div dir="ltr" align="left">

```bash
# ویزارد
sudo PG_MIGRATOR_ACTION=install-wizard PG_MIGRATOR_PORT=7000 bash -c "$(curl -fsSL 'https://raw.githubusercontent.com/Mrclocks/PGClockMG/main/install.sh?v='$(date +%s))"

# پنل بکاپ
sudo PG_MIGRATOR_ACTION=install-backup PG_BACKUP_PORT=7001 bash -c "$(curl -fsSL 'https://raw.githubusercontent.com/Mrclocks/PGClockMG/main/install.sh?v='$(date +%s))"
```

</div>

</details>

## 🧭 ویزارد

فایل بکاپ را آپلود کنید؛ پنل، دیتابیس و تعداد کاربران خودکار تشخیص داده می‌شود.

| امکان | پشتیبانی |
|---|---|
| 🔄 مهاجرت | Marzban · 3x-ui · Hiddify |
| 🧪 مهاجرت آزمایشی | S-UI · Marzneshin · Rebecca · Remnawave |
| 🗄️ ریستور و تغییر دیتابیس | SQLite · MySQL · MariaDB · PostgreSQL · TimescaleDB (از هرکدام به هرکدام) |
| 📁 فایل ورودی | `zip` · `tar.gz` · `sql` · `db` · `json` |

- 🔗 لینک‌های اشتراک قدیمی فعال می‌مانند و بعد از کار تست می‌شوند
- 👥 مصرف، حجم، انقضا و مشخصات اتصال کاربران حفظ می‌شود
- 🔐 گواهی‌های SSL هم منتقل می‌شوند
- ↩️ اگر کار خطا بدهد، سرور خودکار به حالت قبل برمی‌گردد

## 💾 پنل بکاپ

- 📦 بکاپ کامل پنل و دیتابیس، همراه سرویس ریدایرکت لینک‌های قدیمی
- ⏰ زمان‌بندی خودکار و حذف بکاپ‌های قدیمی
- 📱 ارسال به تلگرام، با امکان رمزگذاری و پروکسی
- 🧪 تست واقعی ریستور در یک دیتابیس موقت
- 🌊 ارسال مستقیم بکاپ به ویزارد سرور مقصد

## 🛠️ دستورات کاربردی

<div dir="ltr" align="left">

```bash
cat /opt/pg-migrator/.access_token              # توکن ویزارد
cat /opt/pg-backup/backup_panel/.setup_token    # توکن اولین ورود پنل بکاپ
journalctl -u pg-migrator -f                    # لاگ ویزارد
journalctl -u pg-backup -f                      # لاگ پنل بکاپ
```

</div>

تغییرات هر نسخه در [Releases](https://github.com/Mrclocks/PGClockMG/releases) است.

---

**© 2026 Mrclocks** — همه حقوق محفوظ است · [`LICENSE`](LICENSE)

</div>
