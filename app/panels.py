"""Panel definitions and migration capability matrix."""

from app.models import PanelInfo, PanelPrerequisites

# Official install engines (links-only guide — wizard never runs the installer)
PASARGUARD_INSTALL_DBS = ["timescaledb", "postgresql", "mysql", "mariadb", "sqlite"]

SCRIPT_URL = "https://github.com/PasarGuard/scripts/raw/main/pasarguard.sh"
DOCS_INSTALL_URL = "https://docs.pasarguard.org/en/panel/installation/"
DOCS_NODE_URL = "https://github.com/PasarGuard/node"
PANEL_GITHUB_URL = "https://github.com/PasarGuard/panel"

# Official one-liners from docs.pasarguard.org (run on the server as root)
PASARGUARD_INSTALL_COMMANDS: dict[str, dict] = {
    "timescaledb": {
        "label": {"en": "TimescaleDB (Recommended)", "fa": "TimescaleDB (پیشنهادی)", "ru": "TimescaleDB (рекомендуется)"},
        "desc": {
            "en": "Best for production — time-series optimized PostgreSQL.",
            "fa": "بهترین برای پروداکشن — PostgreSQL بهینه‌شده برای سری زمانی.",
            "ru": "Лучший для продакшена — PostgreSQL для временных рядов.",
        },
        "cmd": (
            f'curl -fsSL {SCRIPT_URL} -o /tmp/pg.sh \\\n'
            f'  && sudo bash /tmp/pg.sh install --database timescaledb'
        ),
    },
    "postgresql": {
        "label": {"en": "PostgreSQL", "fa": "PostgreSQL", "ru": "PostgreSQL"},
        "desc": {
            "en": "Standard PostgreSQL — advanced features and scalability.",
            "fa": "PostgreSQL استاندارد — امکانات پیشرفته و مقیاس‌پذیری.",
            "ru": "Обычный PostgreSQL — расширенные возможности.",
        },
        "cmd": (
            f'curl -fsSL {SCRIPT_URL} -o /tmp/pg.sh \\\n'
            f'  && sudo bash /tmp/pg.sh install --database postgresql'
        ),
    },
    "mysql": {
        "label": {"en": "MySQL", "fa": "MySQL", "ru": "MySQL"},
        "desc": {
            "en": "Classic MySQL — common for production panels.",
            "fa": "MySQL کلاسیک — رایج برای پنل‌های پروداکشن.",
            "ru": "Классический MySQL — часто для продакшена.",
        },
        "cmd": (
            f'curl -fsSL {SCRIPT_URL} -o /tmp/pg.sh \\\n'
            f'  && sudo bash /tmp/pg.sh install --database mysql'
        ),
    },
    "mariadb": {
        "label": {"en": "MariaDB", "fa": "MariaDB", "ru": "MariaDB"},
        "desc": {
            "en": "Open-source MySQL-compatible engine.",
            "fa": "موتور متن‌باز سازگار با MySQL.",
            "ru": "Совместимый с MySQL open-source движок.",
        },
        "cmd": (
            f'curl -fsSL {SCRIPT_URL} -o /tmp/pg.sh \\\n'
            f'  && sudo bash /tmp/pg.sh install --database mariadb'
        ),
    },
    "sqlite": {
        "label": {"en": "SQLite", "fa": "SQLite", "ru": "SQLite"},
        "desc": {
            "en": "Simple file DB — small deployments and testing only.",
            "fa": "دیتابیس فایل ساده — فقط تست و استقرار کوچک.",
            "ru": "Файловая БД — только тесты и малые установки.",
        },
        "cmd": (
            f'curl -fsSL {SCRIPT_URL} -o /tmp/pg.sh \\\n'
            f'  && sudo bash /tmp/pg.sh install'
        ),
    },
}

OWNER_TEMP_KEY_CMD = "pasarguard cli generate-temp-key"
SSH_TUNNEL_CMD = "ssh -L 8000:localhost:8000 user@serverip"


def can_convert_databases(source_db: str | None, target_db: str | None) -> bool:
    """Every supported engine converts to every other one."""
    if not source_db or not target_db:
        return False
    if source_db == target_db:
        return True
    soft = {source_db, target_db}
    if soft <= {"mysql", "mariadb"} or soft <= {"postgresql", "timescaledb"}:
        return True
    engines = {"sqlite", "mysql", "mariadb", "postgresql", "timescaledb"}
    if source_db not in engines or target_db not in engines:
        return False
    return True


def _import_panel(
    panel_id: str, title: str, icon: str, engines: list[str], *, file: dict[str, str],
    experimental: bool = True, admins: bool = True,
) -> PanelInfo:
    """Panels moved by ``migrators/panel_import.py``; they differ only in their files."""
    warnings = {
        "en": [
            "Install PasarGuard on this server first; its admins, nodes and settings are kept.",
            f"Upload: {file['en']} (one ZIP or separate files). If the panel runs on this server, no upload is needed.",
            "Users, limits, inbounds, hosts, groups and certificates are moved; passwords and UUIDs do not change.",
            "The old panel is switched off on this server so its ports are free; nothing of it is deleted.",
        ],
        "fa": [
            "اول PasarGuard را روی همین سرور نصب کنید؛ ادمین‌ها، نودها و تنظیمات آن حفظ می‌شود.",
            f"آپلود کنید: {file['fa']} (یک ZIP یا فایل‌های جدا). اگر پنل روی همین سرور است، آپلود لازم نیست.",
            "کاربران، محدودیت‌ها، اینباندها، هاست‌ها، گروه‌ها و سرتیفیکیت‌ها منتقل می‌شوند؛ رمزها و UUIDها عوض نمی‌شوند.",
            "پنل قبلی روی این سرور خاموش می‌شود تا پورت‌هایش آزاد شود؛ چیزی از آن حذف نمی‌شود.",
        ],
        "ru": [
            "Сначала установите PasarGuard на этот сервер; его админы, ноды и настройки сохранятся.",
            f"Загрузите: {file['ru']} (один ZIP или отдельные файлы). Если панель на этом сервере, загрузка не нужна.",
            "Переносятся пользователи, лимиты, inbound, хосты, группы и сертификаты; пароли и UUID не меняются.",
            "Старая панель на этом сервере будет остановлена, чтобы освободить порты; ничего не удаляется.",
        ],
    }
    if not admins:
        warnings["en"].append("Admins cannot be moved (their password format differs).")
        warnings["fa"].append("ادمین‌ها منتقل نمی‌شوند (قالب رمزشان فرق دارد).")
        warnings["ru"].append("Админы не переносятся (другой формат пароля).")
    return PanelInfo(
        id=panel_id, name={lang: title for lang in ("en", "fa", "ru")}, icon=icon,
        support_level="experimental" if experimental else "full", subscription_mode="redirect",
        description={
            "en": f"Everything from {title}: users, inbounds, hosts, groups and certificates. Old links keep working.",
            "fa": f"همه‌چیز از {title}: کاربر، اینباند، هاست، گروه و سرتیفیکیت. لینک‌های قدیمی کار می‌کنند.",
            "ru": f"Всё из {title}: пользователи, inbound, хосты, группы, сертификаты. Старые ссылки работают.",
        },
        warnings=warnings,
        prerequisites=PanelPrerequisites(
            pasarguard_required=True, pasarguard_required_before=True,
            source_panel_required=False, source_panel_required_before=False,
            install_notes={
                "en": f"1) Install PasarGuard. 2) Upload {file['en']}.",
                "fa": f"۱) PasarGuard را نصب کنید. ۲) {file['fa']} را آپلود کنید.",
                "ru": f"1) Установите PasarGuard. 2) Загрузите {file['ru']}.",
            },
        ),
        supported_source_dbs=engines,
    )


PANELS: dict[str, PanelInfo] = {
    "marzban": PanelInfo(
        id="marzban",
        name={"en": "Marzban", "fa": "Marzban", "ru": "Marzban"},
        icon="🛡️",
        support_level="full",
        subscription_mode="native",
        description={
            "en": "Migrate Marzban to an already-installed PasarGuard. Upload backup; source DB is auto-detected.",
            "fa": "مهاجرت Marzban به PasarGuard نصب‌شده. بکاپ آپلود کنید؛ نوع DB مبدأ خودکار تشخیص داده می‌شود.",
            "ru": "Миграция Marzban в установленный PasarGuard. Загрузите копию; БД источника определяется автоматически.",
        },
        warnings={
            "en": [
                "PasarGuard MUST be installed on this server BEFORE running this wizard.",
                "Upload Marzban backup (ZIP or separate files) — source DB is detected automatically.",
                "Select the database you chose during PasarGuard install (may differ from Marzban).",
                "Cross-DB uses two-phase engine: upgrade source to head, then copy head→head (users, hosts, inbounds, admins and settings are copied in full; very large usage history tables may be skipped to keep the upgrade fast).",
            ],
            "fa": [
                "PasarGuard باید قبل از اجرای این ویزارد روی سرور نصب شده باشد.",
                "بکاپ Marzban را آپلود کنید — نوع DB مبدأ خودکار تشخیص داده می‌شود.",
                "دیتابیسی را انتخاب کنید که هنگام نصب PasarGuard انتخاب کردید (ممکن است با Marzban فرق داشته باشد).",
                "مهاجرت بین DB با موتور دو‌فازی: ارتقا به head سپس کپی هم‌تراز — کاربران، هاست‌ها، اینباند‌ها، ادمین‌ها و تنظیمات کامل منتقل می‌شوند؛ جدول‌های بسیار بزرگ تاریخچهٔ مصرف ممکن است برای سرعت ارتقا رد شوند.",
            ],
            "ru": [
                "PasarGuard ДОЛЖЕН быть установлен ДО запуска мастера.",
                "Загрузите копию Marzban — БД источника определяется автоматически.",
                "Выберите БД, которую указали при установке PasarGuard.",
                "Смена СУБД двухфазным движком: upgrade до head, затем копирование head→head (пользователи, хосты, инбаунды, админы и настройки копируются полностью; очень большие таблицы истории трафика могут быть пропущены).",
            ],
        },
        prerequisites=PanelPrerequisites(
            pasarguard_required=True,
            pasarguard_required_before=True,
            source_panel_required=False,
            source_panel_required_before=False,
            install_notes={
                "en": "1) Install PasarGuard manually (choose database during install). 2) Upload Marzban backup in wizard.",
                "fa": "۱) PasarGuard را دستی نصب کنید (دیتابیس را در نصب انتخاب کنید). ۲) بکاپ Marzban را در ویزارد آپلود کنید.",
                "ru": "1) Установите PasarGuard вручную. 2) Загрузите копию Marzban в мастере.",
            },
        ),
        supported_source_dbs=["sqlite", "mysql", "mariadb"],
    ),

    "3x-ui": _import_panel(
        "3x-ui", "3X-UI / X-UI", "📡", ["sqlite"], experimental=False,
        file={"en": "x-ui.db", "fa": "فایل x-ui.db", "ru": "x-ui.db"},
    ),
    "marzneshin": _import_panel(
        "marzneshin", "Marzneshin", "🌿", ["sqlite", "mysql", "mariadb"],
        file={
            "en": "db.sqlite3 or the SQL dump, together with xray_config.json, .env and certs",
            "fa": "db.sqlite3 یا دامپ SQL، همراه xray_config.json و .env و پوشهٔ certs",
            "ru": "db.sqlite3 или SQL-дамп вместе с xray_config.json, .env и certs",
        },
    ),
    "rebecca": _import_panel(
        "rebecca", "Rebecca", "🌸", ["sqlite", "mysql", "mariadb"],
        file={
            "en": "db.sqlite3 or the SQL dump, together with .env and certs",
            "fa": "db.sqlite3 یا دامپ SQL، همراه .env و پوشهٔ certs",
            "ru": "db.sqlite3 или SQL-дамп вместе с .env и certs",
        },
    ),
    "remnawave": _import_panel(
        "remnawave", "Remnawave", "🌊", ["postgresql"],
        file={
            "en": "PostgreSQL dump (.sql or .sql.gz), together with .env",
            "fa": "دامپ PostgreSQL (‎.sql یا ‎.sql.gz) همراه .env",
            "ru": "Дамп PostgreSQL (.sql или .sql.gz) вместе с .env",
        },
        admins=False,
    ),
    "s-ui": _import_panel(
        "s-ui", "S-UI", "🧩", ["sqlite"],
        file={"en": "s-ui.db", "fa": "فایل s-ui.db", "ru": "s-ui.db"},
    ),

    "hiddify": PanelInfo(
        id="hiddify",
        name={"en": "Hiddify Manager", "fa": "Hiddify Manager", "ru": "Hiddify Manager"},
        icon="🔮",
        support_level="partial",
        subscription_mode="redirect",
        enabled=True,
        coming_soon=False,
        description={
            "en": "Users + subscription redirect only. JSON → group hiddify-test → same UUIDs → pg-redirect. Inbounds/proxies/admins are NOT migrated.",
            "fa": "فقط کاربران + ریدایرکت اشتراک. JSON → گروه hiddify-test → همان UUID → pg-redirect. اینباند/پروکسی/ادمین منتقل نمی‌شود.",
            "ru": "Только пользователи + redirect. JSON → группа hiddify-test → те же UUID → pg-redirect. Inbound/proxy/admins НЕ переносятся.",
        },
        warnings={
            "en": [
                "Scope is users + old-link redirect only — configure inbounds/proxies yourself in PasarGuard.",
                "Creates group hiddify-test; imports users with preserved UUID; redirects like 3x-ui.",
                "Trojan passwords come from the export when present; otherwise they are derived from UUID (clients may need update).",
                "PasarGuard MUST be installed before migration (any DB engine).",
                "Upload Hiddify JSON Export backup (or use live panel / current.json on this server).",
                "Previous user links keep working via pg-redirect on port 443 (and Hiddify tls_ports).",
                "Uses Hiddify SSL certs from /opt/hiddify-manager/ssl when present so old domains keep working.",
                "Create the PasarGuard owner account before migration (admins are not migrated).",
            ],
            "fa": [
                "محدوده فقط کاربران + ریدایرکت لینک قدیمی است — اینباند/پروکسی را خودتان در پاسارگارد بسازید.",
                "گروه hiddify-test ساخته می‌شود؛ کاربران با حفظ UUID وارد می‌شوند؛ ریدایرکت مثل 3x-ui.",
                "رمز Trojan اگر در export باشد همان استفاده می‌شود؛ وگرنه از UUID ساخته می‌شود (کلاینت ممکن است آپدیت بخواهد).",
                "PasarGuard باید قبل از مهاجرت نصب باشد (هر نوع دیتابیس).",
                "بکاپ JSON Export هیدیفای را آپلود کنید (یا پنل زنده / current.json روی همین سرور).",
                "لینک‌های قبلی کاربران با pg-redirect روی پورت 443 (و tls_ports هیدیفای) کار می‌کنند.",
                "اگر موجود باشد از سرتیفیکیت‌های /opt/hiddify-manager/ssl استفاده می‌شود تا دامنه قدیمی بماند.",
                "قبل از مهاجرت حساب Owner پاسارگارد را بسازید (ادمین‌ها منتقل نمی‌شوند).",
            ],
            "ru": [
                "Область: только пользователи + redirect старых ссылок — inbound/proxy настройте в PasarGuard.",
                "Создаётся группа hiddify-test; пользователи с UUID; redirect как 3x-ui.",
                "Пароли Trojan берутся из export при наличии; иначе из UUID (клиентам может понадобиться обновление).",
                "PasarGuard должен быть установлен заранее (любая СУБД).",
                "Загрузите JSON Export Hiddify (или live / current.json на этом сервере).",
                "Старые ссылки работают через pg-redirect на 443 (и tls_ports Hiddify).",
                "При наличии берутся сертификаты /opt/hiddify-manager/ssl для старых доменов.",
                "Создайте owner PasarGuard до миграции (админы не переносятся).",
            ],
        },
        prerequisites=PanelPrerequisites(
            pasarguard_required=True,
            pasarguard_required_before=True,
            source_panel_required=False,
            source_panel_required_before=False,
            install_notes={
                "en": "1) Install PasarGuard and create owner. 2) Upload Hiddify JSON Export. Old links redirect automatically.",
                "fa": "۱) PasarGuard را نصب و Owner بسازید. ۲) بکاپ JSON هیدیفای را آپلود کنید. لینک‌های قبلی خودکار ریدایرکت می‌شوند.",
                "ru": "1) Установите PasarGuard и создайте owner. 2) Загрузите JSON Export Hiddify. Старые ссылки редиректятся автоматически.",
            },
        ),
        supported_source_dbs=["mysql", "mariadb"],
    ),

    "pasarguard": PanelInfo(
        id="pasarguard",
        name={"en": "PasarGuard (DB only)", "fa": "PasarGuard (DB only)", "ru": "PasarGuard (DB only)"},
        icon="🔄",
        support_level="db_only",
        subscription_mode="native",
        # Cross-engine PasarGuard moves live under Restore / Change DB — not migrate-from-panel
        show_in_migrate=False,
        enabled=False,
        description={
            "en": "Migrate PasarGuard data between database engines (SQLite, MySQL, PostgreSQL, TimescaleDB).",
            "fa": "انتقال داده PasarGuard بین انواع دیتابیس.",
            "ru": "Миграция данных PasarGuard между СУБД.",
        },
        warnings={
            "en": [
                "PasarGuard MUST already be installed and running.",
                "Source and target app version should match.",
            ],
            "fa": [
                "PasarGuard باید از قبل نصب و در حال اجرا باشد.",
                "نسخه مبدأ و مقصد باید یکسان باشد.",
            ],
            "ru": [
                "PasarGuard должен быть уже установлен.",
                "Версии должны совпадать.",
            ],
        },
        prerequisites=PanelPrerequisites(
            pasarguard_required=True,
            pasarguard_required_before=True,
            source_panel_required=False,
            source_panel_required_before=False,
            install_notes={
                "en": "PasarGuard must be running. This wizard only changes the database backend.",
                "fa": "PasarGuard باید در حال اجرا باشد. فقط دیتابیس تغییر می‌کند.",
                "ru": "PasarGuard должен работать. Меняется только база данных.",
            },
        ),
        supported_source_dbs=["sqlite", "mysql", "mariadb", "postgresql", "timescaledb"],
    ),
}

DATABASE_TYPES = {
    "sqlite": {"name": {"en": "SQLite", "fa": "SQLite", "ru": "SQLite"}},
    "mysql": {"name": {"en": "MySQL", "fa": "MySQL", "ru": "MySQL"}},
    "mariadb": {"name": {"en": "MariaDB", "fa": "MariaDB", "ru": "MariaDB"}},
    "postgresql": {"name": {"en": "PostgreSQL", "fa": "PostgreSQL", "ru": "PostgreSQL"}},
    "timescaledb": {"name": {"en": "TimescaleDB (recommended)", "fa": "TimescaleDB (توصیه‌شده)", "ru": "TimescaleDB (рекомендуется)"}},
}

TARGET_DB_RECOMMENDATIONS = {
    "sqlite": ["timescaledb", "postgresql", "mysql", "mariadb", "sqlite"],
    "mysql": ["mysql", "mariadb", "timescaledb", "postgresql", "sqlite"],
    "mariadb": ["mariadb", "mysql", "timescaledb", "postgresql", "sqlite"],
    "postgresql": ["postgresql", "timescaledb", "mysql", "mariadb", "sqlite"],
    "timescaledb": ["timescaledb", "postgresql", "mysql", "mariadb", "sqlite"],
}

SUBSCRIPTION_LABELS = {
    "native": {"en": "Links preserved", "fa": "لینک‌ها حفظ می‌شوند", "ru": "Ссылки сохраняются"},
    "redirect": {"en": "Links preserved via redirect", "fa": "لینک‌ها با redirect حفظ می‌شوند", "ru": "Ссылки через redirect"},
    "changed": {"en": "Links will change", "fa": "لینک‌ها تغییر می‌کنند", "ru": "Ссылки изменятся"},
}
