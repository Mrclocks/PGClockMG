"""What a PasarGuard server holds besides the panel: extra compose files and its own node.

Backup copies them; restore puts them back only where that cannot break a working install.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx
import yaml

from app.config import PASARGUARD_DIR
from app.services.archive_guard import safe_extract_tar_file
from app.services.env_migration import read_env_var

COMPOSE_EXTRAS = (
    "docker-compose.override.yml", "docker-compose.override.yaml", "compose.override.yml", "compose.override.yaml",
    "docker-compose.multi.yml",
)
NODES = "nodes"  # folder in the backup
_PACKED = ".node.tar"
_META = "pgclockmg-node.json"  # in the node's tar: what was left out and how to get it back
_MAX_FILE = 2 * 1024**3
_CORE = "xray-core/xray"  # where the official node script puts a core of its own
_CORE_URL = "https://github.com/XTLS/Xray-core/releases/download/v{version}/Xray-linux-{arch}.zip"
_CORE_ARCH = {"x86_64": "64", "amd64": "64", "aarch64": "arm64-v8a", "arm64": "arm64-v8a", "armv7l": "arm32-v7a"}
_CORE_MAX, _CORE_SECONDS = 200 * 1024**2, 180
_LOG_FILE = re.compile(r"\.log([.-]\d[\d-]*)?(\.(gz|xz|zst|bz2|old))?$")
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


def _core_version(binary: Path) -> str | None:
    """The release of an Xray binary ("26.12.22"); None when it does not run here."""
    try:
        run = subprocess.run([str(binary), "version"], capture_output=True, text=True, errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = re.match(r"Xray (\d+\.\d+\.\d+)\s", run.stdout)
    return found.group(1) if found and run.returncode == 0 else None


def _pack_node(tar: tarfile.TarFile, folder: Path, data: Path | None, seen: dict, skipped: list[dict]) -> None:
    """Everything the node needs, without what it can get back by itself.

    ``seen`` (sha256 -> node and path) lets a geo file that several nodes share be stored once.
    """
    def text(name: str) -> str:
        path = folder / name
        return path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""

    env = text(".env")
    core_path = read_env_var(env, "XRAY_EXECUTABLE_PATH") or ""
    assets_path = read_env_var(env, "XRAY_ASSETS_PATH") or ""
    in_compose = any("XRAY_" in text(n) for n in _COMPOSE_NAMES)
    version = _core_version(data / _CORE) if data and (data / _CORE).is_file() else None
    # Only a core that restore can download again, or switch off in .env, is left out.
    drop_core = bool(version) and not in_compose and (not core_path or core_path.endswith(f"/{_CORE}"))
    keep_core_geo = "/xray-core" in assets_path
    meta: dict[str, Any] = {}
    if drop_core and data and core_path:
        meta["xray"] = {"version": version, "data": data.name}

    def wanted(item: tarfile.TarInfo) -> tarfile.TarInfo | None:
        inside = item.name.split("/", 2)[2] if item.name.count("/") >= 2 else ""
        if inside == "generated" or (item.isfile() and _LOG_FILE.search(item.name)):
            return None
        if drop_core and inside.startswith("xray-core/") and not (keep_core_geo and inside.endswith(".dat")):
            return None
        if item.size > _MAX_FILE:
            skipped.append({"path": item.name, "reason": "larger_than_2GiB"})
            return None
        if data and item.isfile() and item.name.endswith(".dat"):
            with (data / inside).open("rb") as fh:
                digest = hashlib.sha256()
                while chunk := fh.read(1024 * 1024):
                    digest.update(chunk)
            first = seen.setdefault(digest.hexdigest(), {"node": folder.name, "path": item.name})
            if first["node"] != folder.name:
                meta.setdefault("same", {})[item.name] = first
                return None
        return item

    for name in (".env", *_COMPOSE_NAMES):
        if (folder / name).is_file():
            tar.add(folder / name, name)
    if data:
        tar.add(data, f"data/{data.name}", filter=wanted)
    if meta:
        body = json.dumps(meta).encode()
        info = tarfile.TarInfo(_META)
        info.size, info.mtime = len(body), int(time.time())
        tar.addfile(info, io.BytesIO(body))


def collect(staging: Path, log: LogFn, skipped: list[dict]) -> None:
    for name in COMPOSE_EXTRAS:
        if (PASARGUARD_DIR / name).is_file():
            shutil.copy2(PASARGUARD_DIR / name, staging / name)
            log(f"Included {name} from {PASARGUARD_DIR}")

    seen: dict[str, dict] = {}
    for folder, data in node_folders():
        (staging / NODES).mkdir(exist_ok=True)
        # One file for each node: its .env and certificates must not be taken for the panel's.
        with tarfile.open(staging / NODES / f"{folder.name}{_PACKED}", "w") as tar:
            _pack_node(tar, folder, data, seen, skipped)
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


def _fetch_core(version: str, target: Path) -> None:
    """Download an official Xray release, check it and put its binary at ``target``."""
    arch = _CORE_ARCH.get(platform.machine().lower())
    if not arch or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(f"no Xray {version} download for {platform.machine()}")
    url = _CORE_URL.format(version=version, arch=arch)
    end = time.monotonic() + _CORE_SECONDS
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as box:
        packed, binary = Path(box) / "xray.zip", Path(box) / "xray"
        with httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=True) as client:
            listed = client.get(f"{url}.dgst").raise_for_status().text
            expected = re.search(r"SHA2-256=\s*([0-9a-f]{64})", listed)
            digest, size = hashlib.sha256(), 0
            with client.stream("GET", url) as reply, packed.open("wb") as out:
                reply.raise_for_status()
                for chunk in reply.iter_bytes(1024 * 1024):
                    size += len(chunk)
                    if size > _CORE_MAX or time.monotonic() > end:
                        raise ValueError("the download is too large or too slow")
                    digest.update(chunk)
                    out.write(chunk)
        if not expected or expected.group(1) != digest.hexdigest():
            raise ValueError("the checksum of the download does not match")
        with zipfile.ZipFile(packed) as zf, zf.open("xray") as src, binary.open("wb") as out:
            shutil.copyfileobj(src, out)
        binary.chmod(0o755)
        if _core_version(binary) != version:
            raise ValueError("the downloaded core does not run on this server")
        os.replace(binary, target)


def _restore_core(node: Path, wanted: dict, data_root: Path, log: LogFn) -> bool:
    """Bring back the core left out of the backup. False: the node uses the one in its image."""
    name, version = str(wanted.get("data")), str(wanted.get("version"))
    if re.fullmatch(r"[A-Za-z0-9._-]+", name) and name.strip("."):
        target = data_root / name / _CORE
        if target.is_file():
            return True
        try:
            _fetch_core(version, target)
            log(f"Downloaded Xray {version} for the node {node.name}")
            return True
        except Exception as exc:  # whatever the reason (a proxy, too), the node has its image's core
            log(f"Xray {version} for the node {node.name} was not downloaded: {exc}")
    env = node / ".env"
    if env.is_file():
        text = env.read_text(encoding="utf-8", errors="ignore")
        # Commented the way the node script expects, so "core-update" can switch it on again.
        env.write_text(
            re.sub(r"(?m)^[ \t]*(?:export[ \t]+)?(XRAY_EXECUTABLE_PATH[ \t]*=)", r"# \1", text), encoding="utf-8",
        )
    return False


def _restore_shared(box: Path, same: dict, packed: Path, log: LogFn) -> None:
    """Files stored once, in the tar of another node of the same backup."""
    for path, first in same.items():
        target, source = box / path, packed.parent / f"{Path(first['node']).name}{_PACKED}"
        if not target.resolve().is_relative_to(box.resolve()):
            continue
        try:
            with tarfile.open(source) as tar, tar.extractfile(first["path"]) as src:  # type: ignore[union-attr]
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("wb") as out:
                    shutil.copyfileobj(src, out)
        except (OSError, KeyError, TypeError, tarfile.TarError) as exc:
            log(f"{path} was not found in the backup of the node {first['node']}: {exc}")


def _read_meta(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    same = data.get("same")
    return {
        "xray": data["xray"] if isinstance(data.get("xray"), dict) else None,
        "same": {
            path: first for path, first in (same.items() if isinstance(same, dict) else ())
            if isinstance(first, dict) and isinstance(first.get("node"), str) and isinstance(first.get("path"), str)
        },
    }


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
            meta = _read_meta(source / _META)
            files = [f for f in source.iterdir() if f.is_file() and f.name != _META]
            if target.exists():
                if any(not (target / f.name).is_file() or (target / f.name).read_bytes() != f.read_bytes() for f in files):
                    result["different"].append(name)
                continue
            _restore_shared(source, meta.get("same") or {}, packed, log)
            target.mkdir(parents=True)
            for f in files:
                shutil.copy2(f, target / f.name)
            if (target / ".env").is_file():
                (target / ".env").chmod(0o600)
            for folder in (source / "data").iterdir() if (source / "data").is_dir() else ():
                if not (data_root / folder.name).exists():
                    shutil.copytree(folder, data_root / folder.name)
        if meta.get("xray") and not _restore_core(target, meta["xray"], data_root, log):
            result.setdefault("image_core", []).append(name)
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
    if names := ", ".join(nodes.get("image_core") or []):
        _add(
            out,
            f"The Xray version of the node ({names}) could not be downloaded, so it uses the one built into its image. "
            "To choose a version, run core-update of the node.",
            f"نسخه Xray نود ({names}) دانلود نشد و نود با نسخه داخل ایمیج خودش کار می‌کند. "
            "برای انتخاب نسخه، دستور core-update نود را اجرا کنید.",
            f"Версию Xray узла ({names}) не удалось скачать, поэтому он использует встроенную в образ. "
            "Чтобы выбрать версию, выполните core-update узла.",
        )
    if names := ", ".join(nodes.get("not_started") or []):
        _add(
            out,
            f"The files of the node ({names}) were restored to /opt, but it is not running yet.",
            f"فایل‌های نود ({names}) در ‎/opt‎ برگردانده شد ولی خود نود هنوز روشن نیست.",
            f"Файлы узла ({names}) восстановлены в /opt, но узел ещё не запущен.",
        )
    return out
