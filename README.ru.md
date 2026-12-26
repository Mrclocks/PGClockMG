<p align="center">
  <img src="./preview.png" alt="PGClockMG" width="720" />
</p>

<h1 align="center">PGClockMG</h1>

<p align="center">Миграция на PasarGuard, смена базы данных, восстановление и автоматические бэкапы</p>

<p align="center">
  <a href="https://github.com/Mrclocks/PGClockMG/releases/latest"><img src="https://img.shields.io/badge/version-6.0.1-2f6bff?style=flat-square" alt="v6.0.1" /></a>
  <img src="https://img.shields.io/badge/PasarGuard-5.6%20%7C%206-22c3e6?style=flat-square" alt="PasarGuard 5.6 | 6" />
  <img src="https://img.shields.io/badge/Ubuntu%20%7C%20Debian-555?style=flat-square" alt="Ubuntu | Debian" />
</p>

<p align="center"><a href="README.md">فارسی</a> · <a href="README.en.md">English</a> · <b>Русский</b></p>

> ⚠️ Перед миграцией или восстановлением сделайте полный бэкап. Сам PasarGuard должен быть уже установлен на сервере.

## ✨ Два отдельных инструмента

| Инструмент | Назначение | Порт |
|---|---|---|
| 🧭 **PGClockMG** | Мастер миграции, восстановления и смены базы | `7000` |
| 💾 **PGClockBackup** | Панель автоматических бэкапов | `7001` |

Каждый устанавливается и удаляется отдельно и не затрагивает другой.

## 📥 Установка и обновление

```bash
sudo bash -c "$(curl -fsSL 'https://raw.githubusercontent.com/Mrclocks/PGClockMG/main/install.sh?v='$(date +%s))"
```

Выберите в меню **1** (мастер) или **2** (панель бэкапов). В конце будут показаны адрес и токен для входа. Удаление и управление редиректом находятся в том же меню.

<details>
<summary>Установка без вопросов</summary>

```bash
# Мастер
sudo PG_MIGRATOR_ACTION=install-wizard PG_MIGRATOR_PORT=7000 bash -c "$(curl -fsSL 'https://raw.githubusercontent.com/Mrclocks/PGClockMG/main/install.sh?v='$(date +%s))"

# Панель бэкапов
sudo PG_MIGRATOR_ACTION=install-backup PG_BACKUP_PORT=7001 bash -c "$(curl -fsSL 'https://raw.githubusercontent.com/Mrclocks/PGClockMG/main/install.sh?v='$(date +%s))"
```

</details>

## 🧭 Мастер

Загрузите файл бэкапа: панель, база и число пользователей определяются автоматически.

| Возможность | Поддержка |
|---|---|
| 🔄 Миграция | Marzban · 3x-ui · Hiddify |
| 🧪 Экспериментальная миграция | S-UI · Marzneshin · Rebecca · Remnawave |
| 🗄️ Восстановление и смена базы | SQLite · MySQL · MariaDB · PostgreSQL · TimescaleDB (в любом направлении) |
| 📁 Входной файл | `zip` · `tar.gz` · `sql` · `db` · `json` |

- 🔗 Старые ссылки подписки продолжают работать и проверяются после завершения
- 👥 Трафик, лимиты, срок действия и данные подключения сохраняются
- 🔐 SSL-сертификаты тоже переносятся
- ↩️ При ошибке сервер автоматически возвращается к прежнему состоянию

## 💾 Панель бэкапов

- 📦 Полный бэкап панели и базы, включая сервис редиректа старых ссылок
- ⏰ Автоматическое расписание и удаление старых бэкапов
- 📱 Отправка в Telegram с возможностью шифрования и прокси
- 🧪 Реальная проверка восстановления во временной базе
- 🌊 Прямая отправка бэкапа в мастер на другом сервере

## 🛠️ Полезные команды

```bash
cat /opt/pg-migrator/.access_token              # токен мастера
cat /opt/pg-backup/backup_panel/.setup_token    # токен первого входа в панель бэкапов
journalctl -u pg-migrator -f                    # лог мастера
journalctl -u pg-backup -f                      # лог панели бэкапов
```

Изменения каждой версии — в [Releases](https://github.com/Mrclocks/PGClockMG/releases).

---

**© 2026 Mrclocks** — Все права защищены · [`LICENSE`](LICENSE)
