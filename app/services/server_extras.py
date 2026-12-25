"""What a PasarGuard server holds besides the panel: extra compose files and its own node.

Backup copies them; restore puts them back only where that cannot break a working install.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterator

import yaml

from app.config import PASARGUARD_DIR
from app.services.archive_guard import safe_extract_tar_file

COMPOSE_EXTRAS = (
    "docker-compose.override.yml", "docker-compose.override.yaml", "compose.override.yml", "compose.override.yaml",
    "docker-compose.multi.yml",
)
NODES = "nodes"  # folder in the backup
_PACKED = ".node.tar"
_MAX_FILE = 2 * 1024**3
_COMPOSE_NAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
_DATABASES = {"postgresql", "postgres", "timescaledb", "mysql", "mariadb", "pgbouncer"}
LogFn = Callable[[str], None]


def _yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def node_folders(opt: Path | None = None) -> Iterator[tuple[Path, Path | None]]:
    """(folder with the compose file, data folder) of every PasarGuard node on this server."""
    opt = opt or PASARGUARD_DIR.parent
    if not opt.is_dir():
        return
    for folder in sorted(opt.iterdir()):
        if folder == PASARGUARD_DIR or not folder.is_dir():
            continue
        compose = next((folder / n for n in _COMPOSE_NAMES if (folder / n).is_file()), None)
        services = (_yaml(compose).get("services") or {}) if compose else {}
        for service in services.values() if isinstance(services, dict) else ():
            if not isinstance(service, dict) or not re.search(r"pasarguard/node(:|$)", str(service.get("image") or "")):
                continue
            sources = [str(v).split(":")[0] for v in service.get("volumes") or [] if isinstance(v, str)]
            data = next((Path(s) for s in sources if s.startswith("/var/lib/") and Path(s).is_dir()), None)
            yield folder, data
            break


def sources() -> list[Path]:
    """Every file and folder :func:`collect` copies (for the size estimate)."""
    found = [PASARGUARD_DIR / n for n in COMPOSE_EXTRAS]
    for folder, data in node_folders():
        found += [folder / ".env", *(folder / n for n in _COMPOSE_NAMES), *([data] if data else [])]
    return found


def collect(staging: Path, log: LogFn, skipped: list[dict]) -> None:
    for name in COMPOSE_EXTRAS:
        if (PASARGUARD_DIR / name).is_file():
            shutil.copy2(PASARGUARD_DIR / name, staging / name)
            log(f"Included {name} from {PASARGUARD_DIR}")

    def small(item: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if item.size > _MAX_FILE:
            skipped.append({"path": item.name, "reason": "larger_than_2GiB"})
            return None
        return item

    for folder, data in node_folders():
        (staging / NODES).mkdir(exist_ok=True)
        # One file for each node: its .env and certificates must not be taken for the panel's.
        with tarfile.open(staging / NODES / f"{folder.name}{_PACKED}", "w") as tar:
            for name in (".env", *_COMPOSE_NAMES):
                if (folder / name).is_file():
                    tar.add(folder / name, name, filter=small)
            if data:
                tar.add(data, f"data/{data.name}", filter=small)
        log(f"Included the node in {folder}")


def _docker(args: list[str], cwd: Path, timeout: int = 60) -> tuple[bool, str]:
    try:
        run = subprocess.run(
            ["docker", "compose", *args], cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return run.returncode == 0, (run.stdout + run.stderr).strip()


def _safe_override(override: dict, current: dict) -> bool:
    """Only additions to services this server has: no database, no image, no foreign network."""
    services, here = override.get("services") or {}, current.get("services") or {}
    return bool(services) and set(override) <= {"services", "version"} and all(
        name in here and name not in _DATABASES and isinstance(body, dict)
        and not {"image", "build", "networks", "network_mode", "ports", "container_name"} & set(body)
        for name, body in services.items()
    )


def restore_compose_extras(root: Path, log: LogFn) -> list[str]:
    """Use the operator's compose additions when they fit; else keep them next to it.

    Returns the names that need a look.
    """
    kept: list[str] = []
    current = next((PASARGUARD_DIR / n for n in _COMPOSE_NAMES if (PASARGUARD_DIR / n).is_file()), None)
    for name in COMPOSE_EXTRAS:
        source, target = root / name, PASARGUARD_DIR / name
        if not source.is_file() or (target.is_file() and target.read_bytes() == source.read_bytes()):
            continue
        if ".override." in name and current and not any((PASARGUARD_DIR / n).exists() for n in COMPOSE_EXTRAS):
            if _safe_override(_yaml(source), _yaml(current)):
                shutil.copy2(source, target)
                ok, out = _docker(["config", "-q"], PASARGUARD_DIR)
                if ok:
                    log(f"Restored {name}")
                    continue
                target.unlink()
                log(f"{name} of the backup is not valid here: {out[-200:]}")
        shutil.copy2(source, PASARGUARD_DIR / f"{name}.from-backup")
        log(f"{name} of the backup was saved as {name}.from-backup (not in use)")
        kept.append(name)
    return kept


def restore_nodes(
    root: Path, log: LogFn, *, start: bool = True, opt: Path | None = None, data_root: Path = Path("/var/lib"),
) -> dict[str, list[str]]:
    """Put back nodes this server does not have. An existing one is never replaced."""
    opt = opt or PASARGUARD_DIR.parent
    result: dict[str, list[str]] = {"started": [], "not_started": [], "different": []}
    if not (root / NODES).is_dir():
        return result
    for packed in sorted((root / NODES).glob(f"*{_PACKED}")):
        name = packed.name[: -len(_PACKED)]
        target = opt / name
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name) or name.strip(".") == "":
            continue
        with tempfile.TemporaryDirectory(dir=packed.parent) as box:
            safe_extract_tar_file(packed, Path(box))
            source = Path(box)
            files = [f for f in source.iterdir() if f.is_file()]
            if target.exists():
                if any(not (target / f.name).is_file() or (target / f.name).read_bytes() != f.read_bytes() for f in files):
                    result["different"].append(name)
                continue
            target.mkdir(parents=True)
            for f in files:
                shutil.copy2(f, target / f.name)
            if (target / ".env").is_file():
                (target / ".env").chmod(0o600)
            for folder in (source / "data").iterdir() if (source / "data").is_dir() else ():
                if not (data_root / folder.name).exists():
                    shutil.copytree(folder, data_root / folder.name)
        log(f"Restored the node files to {target}")
        ok, out = _docker(["up", "-d"], target, timeout=600) if start else (False, "nodes are switched off by request")
        log(f"Node {name}: {'started' if ok else out[-300:]}")
        result["started" if ok else "not_started"].append(name)
    return result


def _add(out: dict[str, list[str]], en: str, fa: str, ru: str) -> None:
    for lang, text in (("en", en), ("fa", fa), ("ru", ru)):
        out.setdefault(lang, []).append(text)


def messages(compose: list[str], nodes: dict[str, Any]) -> dict[str, list[str]]:
    """What the operator has to look at, by language; empty when nothing."""
    out: dict[str, list[str]] = {}
    if compose:
        names = ", ".join(compose)
        _add(
            out,
            f"The backup has its own compose changes ({names}). They do not fit this server as they are and were saved "
            f"in {PASARGUARD_DIR} with the ending .from-backup.",
            f"بکاپ تنظیمات کامپوز جداگانه داشت ({names}) که همین‌طور روی این سرور قابل استفاده نیست؛ "
            f"با پسوند ‎.from-backup‎ در {PASARGUARD_DIR} ذخیره شد.",
            f"В копии есть свои изменения compose ({names}). Здесь их нельзя применить как есть; они сохранены "
            f"в {PASARGUARD_DIR} с окончанием .from-backup.",
        )
    if names := ", ".join(nodes.get("different") or []):
        _add(
            out,
            f"This server already has another node ({names}); it was not replaced. If the panel cannot connect to it, "
            "enter its API key and certificate in the node settings again.",
            f"این سرور از قبل نود دیگری دارد ({names}) که جایگزین نشد. اگر پنل به آن وصل نشد، کلید API و سرتیفیکیتش را "
            "دوباره در تنظیمات نود وارد کنید.",
            f"На сервере уже есть другой узел ({names}); он не заменён. Если панель к нему не подключается, "
            "заново введите его API-ключ и сертификат в настройках узла.",
        )
    if names := ", ".join(nodes.get("not_started") or []):
        _add(
            out,
            f"The files of the node ({names}) were restored to /opt, but it is not running yet.",
            f"فایل‌های نود ({names}) در ‎/opt‎ برگردانده شد ولی خود نود هنوز روشن نیست.",
            f"Файлы узла ({names}) восстановлены в /opt, но узел ещё не запущен.",
        )
    return out
