<p align="center">
  <img src="./preview.png" alt="PGClockMG" width="720" />
</p>

<h1 align="center">PGClockMG</h1>

<p align="center">Migrate to PasarGuard, change its database, restore, and back up automatically</p>

<p align="center">
  <a href="https://github.com/Mrclocks/PGClockMG/releases/latest"><img src="https://img.shields.io/badge/version-6.0.1-2f6bff?style=flat-square" alt="v6.0.1" /></a>
  <img src="https://img.shields.io/badge/PasarGuard-5.6%20%7C%206-22c3e6?style=flat-square" alt="PasarGuard 5.6 | 6" />
  <img src="https://img.shields.io/badge/Ubuntu%20%7C%20Debian-555?style=flat-square" alt="Ubuntu | Debian" />
</p>

<p align="center"><a href="README.md">فارسی</a> · <b>English</b> · <a href="README.ru.md">Русский</a></p>

> ⚠️ Take a full backup before a migration or restore. PasarGuard itself must already be installed on the server.

## ✨ Two separate tools

| Tool | What it does | Port |
|---|---|---|
| 🧭 **PGClockMG** | Wizard for migration, restore and database change | `7000` |
| 💾 **PGClockBackup** | Automatic backup panel | `7001` |

Each is installed and removed on its own, without touching the other.

## 📥 Install and update

```bash
sudo bash -c "$(curl -fsSL 'https://raw.githubusercontent.com/Mrclocks/PGClockMG/main/install.sh?v='$(date +%s))"
```

Choose **1** (wizard) or **2** (backup panel) in the menu. The address and login token are shown at the end. Uninstall and redirect management are in the same menu.

<details>
<summary>Install without questions</summary>

```bash
# Wizard
sudo PG_MIGRATOR_ACTION=install-wizard PG_MIGRATOR_PORT=7000 bash -c "$(curl -fsSL 'https://raw.githubusercontent.com/Mrclocks/PGClockMG/main/install.sh?v='$(date +%s))"

# Backup panel
sudo PG_MIGRATOR_ACTION=install-backup PG_BACKUP_PORT=7001 bash -c "$(curl -fsSL 'https://raw.githubusercontent.com/Mrclocks/PGClockMG/main/install.sh?v='$(date +%s))"
```

</details>

## 🧭 Wizard

Upload the backup file; the panel, database and number of users are detected automatically.

| Feature | Supported |
|---|---|
| 🔄 Migration | Marzban · 3x-ui · Hiddify |
| 🧪 Experimental migration | S-UI · Marzneshin · Rebecca · Remnawave |
| 🗄️ Restore and database change | SQLite · MySQL · MariaDB · PostgreSQL · TimescaleDB (any to any) |
| 📁 Input file | `zip` · `tar.gz` · `sql` · `db` · `json` |

- 🔗 Old subscription links keep working and are tested after the job
- 👥 Users keep their usage, limits, expiry and credentials
- 🔐 SSL certificates are moved too
- ↩️ If a job fails, the server returns to its previous state automatically

## 💾 Backup panel

- 📦 Full backup of panel and database, including the redirect service for old links
- ⏰ Automatic schedule and clean-up of old backups
- 📱 Delivery to Telegram, with optional encryption and proxy
- 🧪 Real restore test in a temporary database
- 🌊 Sends a backup straight to the wizard on another server

## 🛠️ Useful commands

```bash
cat /opt/pg-migrator/.access_token              # wizard token
cat /opt/pg-backup/backup_panel/.setup_token    # first login token of the backup panel
journalctl -u pg-migrator -f                    # wizard log
journalctl -u pg-backup -f                      # backup panel log
```

Changes of each version are in [Releases](https://github.com/Mrclocks/PGClockMG/releases).

---

**© 2026 Mrclocks** — All rights reserved · [`LICENSE`](LICENSE)
