"""Define which files the wizard must collect per panel / migration context."""

from __future__ import annotations

from app.config import MARZBAN_DATA
from app.panels import PANELS
from app.services.panel_import import IMPORTERS
from app.services.panel_import.live import is_installed
from app.services.prerequisites import (
    is_hiddify_installed,
    is_marzban_installed,
)

SLOT_DEFS: dict[str, dict] = {
    "bundle_zip": {
        "accept": [".zip", ".gz", ".tgz", ".tar"],
        "label": {
            "en": "Full backup ZIP",
            "fa": "بکاپ کامل (ZIP)",
            "ru": "Полная копия (ZIP)",
        },
        "hint": {
            "en": "All files in one zip — db, .env, certs, templates, xray_config",
            "fa": "همه فایل‌ها در یک zip — دیتابیس، .env، گواهی‌ها، قالب‌ها",
            "ru": "Все файлы в одном zip",
        },
    },
    "database": {
        "accept": [".sqlite3", ".db", ".sql"],
        "label": {
            "en": "Database file",
            "fa": "فایل دیتابیس",
            "ru": "Файл базы данных",
        },
        "hint": {
            "en": "db.sqlite3 (SQLite) or .sql dump (MySQL/MariaDB)",
            "fa": "db.sqlite3 برای SQLite یا فایل .sql برای MySQL",
            "ru": "db.sqlite3 или .sql дамп",
        },
    },
    "env": {
        "accept": [".env", ".txt"],
        "label": {
            "en": "Environment file (.env)",
            "fa": "فایل .env",
            "ru": "Файл .env",
        },
        "hint": {
            "en": "The panel's .env — subscription URL, SSL, DB password",
            "fa": "‎.env پنل — لینک اشتراک، SSL، رمز DB",
            "ru": ".env панели — подписка, SSL, пароль БД",
        },
    },
    "xray_config": {
        "accept": [".json"],
        "label": {
            "en": "Xray config",
            "fa": "تنظیمات Xray",
            "ru": "Конфиг Xray",
        },
        "hint": {
            "en": "xray_config.json from the panel's data folder",
            "fa": "xray_config.json از پوشهٔ دادهٔ پنل",
            "ru": "xray_config.json из папки данных панели",
        },
    },
    "certs": {
        "accept": [".zip"],
        "label": {
            "en": "SSL certificates (zip)",
            "fa": "گواهی SSL (zip)",
            "ru": "SSL сертификаты (zip)",
        },
        "hint": {
            "en": "Zip of certs/ folder — keeps subscription links working",
            "fa": "zip پوشه certs/ — برای حفظ لینک‌ها",
            "ru": "zip папки certs/",
        },
    },
    "templates": {
        "accept": [".zip"],
        "label": {
            "en": "Subscription templates (zip)",
            "fa": "قالب اشتراک (zip)",
            "ru": "Шаблоны подписки (zip)",
        },
        "hint": {
            "en": "Zip of templates/ folder (v2ray or xray)",
            "fa": "zip پوشه templates/",
            "ru": "zip папки templates/",
        },
    },
}


def _slot(id_: str, required: bool, **extra) -> dict:
    base = {**SLOT_DEFS[id_], "id": id_, "required": required}
    base.update(extra)
    return base


def get_upload_requirements(
    panel_id: str,
    source_db: str | None = None,
    marzban_mode: str | None = None,
) -> dict:
    """Return upload policy and slot list for the wizard."""
    marzban_live = is_marzban_installed()
    hiddify_live = is_hiddify_installed()

    upload_mode = "none"
    slots: list[dict] = []
    reason = {"en": "Data found on server — upload optional", "fa": "داده روی سرور است — آپلود اختیاری", "ru": "Данные на сервере — загрузка опциональна"}

    if panel_id == "marzban":
        has_live_sqlite = marzban_live and (MARZBAN_DATA / "db.sqlite3").exists()
        if has_live_sqlite:
            upload_mode = "optional"
            reason = {
                "en": "Live Marzban SQLite found — upload backup recommended for .env/certs",
                "fa": "SQLite مرزبان روی سرور یافت شد — آپلود بکاپ برای .env و گواهی‌ها توصیه می‌شود",
                "ru": "SQLite Marzban на сервере — рекомендуется копия для .env/certs",
            }
        else:
            upload_mode = "required"
            reason = {
                "en": "Upload Marzban backup — source DB will be detected automatically",
                "fa": "بکاپ Marzban را آپلود کنید — نوع DB مبدأ خودکار تشخیص داده می‌شود",
                "ru": "Загрузите копию Marzban — БД источника определится автоматически",
            }
        slots = _marzban_slots(source_db)

    elif panel_id in IMPORTERS:
        here = is_installed(panel_id)
        upload_mode = "optional" if here else "required"
        reason = {
            "en": "This panel was found on this server — upload only to use another backup",
            "fa": "این پنل روی همین سرور پیدا شد — فقط برای بکاپ دیگر آپلود کنید",
            "ru": "Панель найдена на этом сервере — загрузка только для другой копии",
        } if here else {
            "en": "Upload the panel's database or its full backup",
            "fa": "دیتابیس پنل یا بکاپ کاملش را آپلود کنید",
            "ru": "Загрузите базу панели или её полную копию",
        }
        engines = PANELS[panel_id].supported_source_dbs
        accept = [".db", ".sqlite3"] if "sqlite" in engines else []
        accept += [".sql", ".gz", ".dump"] if engines != ["sqlite"] else []
        slots = [
            _slot("bundle_zip", False, exclusive=True),
            _slot("database", True, accept=accept, db_types=engines, hint={
                lang: f"{note}: {' / '.join(accept)}"
                for lang, note in (("en", "Database file"), ("fa", "فایل دیتابیس"), ("ru", "Файл базы"))
            }),
            _slot("env", False),
            _slot("certs", False),
        ]
        if panel_id in ("marzneshin", "rebecca"):
            slots.insert(3, _slot("xray_config", False))

    elif panel_id == "hiddify":
        hiddify_json_slot = _slot(
            "database",
            not hiddify_live,
            accept=[".json"],
            db_types=["mysql", "mariadb"],
            label={
                "en": "Hiddify JSON backup",
                "fa": "بکاپ JSON هیدیفای",
                "ru": "JSON бэкап Hiddify",
            },
            hint={
                "en": "Upload the panel JSON Export file only",
                "fa": "فقط فایل JSON Export پنل را آپلود کنید",
                "ru": "Загрузите только JSON Export панели",
            },
        )
        if hiddify_live:
            upload_mode = "optional"
            reason = {
                "en": "Live Hiddify found — JSON Export upload optional if migrating another backup",
                "fa": "هیدیفای روی سرور یافت شد — آپلود بکاپ JSON اختیاری است",
                "ru": "Hiddify на сервере найден — загрузка JSON опциональна",
            }
            slots = [hiddify_json_slot]
        else:
            upload_mode = "required"
            reason = {
                "en": "Upload Hiddify JSON Export backup",
                "fa": "بکاپ JSON Export هیدیفای را آپلود کنید",
                "ru": "Загрузите JSON Export Hiddify",
            }
            slots = [hiddify_json_slot]

    elif panel_id == "pasarguard":
        upload_mode = "optional"
        reason = {
            "en": "Uses live PasarGuard DB on server — upload only if migrating from backup",
            "fa": "از DB زنده سرور استفاده می‌شود — فقط برای بکاپ آپلود کنید",
            "ru": "Используется БД на сервере — загрузка только для копии",
        }
        slots = [
            _slot("bundle_zip", False, exclusive=True),
            _slot("database", False, accept=[".sqlite3", ".sql"], db_types=["sqlite", "mysql", "mariadb", "postgresql"]),
        ]

    allow_zip = allow_separate = panel_id != "hiddify"
    return {
        "upload_mode": upload_mode,
        "allow_zip": allow_zip,
        "allow_separate": allow_separate,
        "reason": reason,
        "slots": slots,
    }


def _marzban_slots(source_db: str | None) -> list[dict]:
    db = source_db or "sqlite"
    slots = [_slot("bundle_zip", False, exclusive=True)]
    if db == "sqlite":
        slots.append(_slot("database", True, accept=[".sqlite3", ".db"], db_types=["sqlite"]))
    else:
        slots.append(_slot("database", True, accept=[".sql"], db_types=["mysql", "mariadb"]))
    slots.extend([
        _slot("env", False),
        _slot("xray_config", False),
        _slot("certs", False),
        _slot("templates", False),
    ])
    return slots
