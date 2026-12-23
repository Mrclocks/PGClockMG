"""Subscription URL mapping index for pg-redirect."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import unquote, urlparse


def path_only(url: str) -> str:
    """Extract request path used for lookup (no query string)."""
    raw = (url or "").strip()
    if not raw:
        return "/"
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlparse(raw)
        path = parsed.path or "/"
    else:
        path = raw.split("?", 1)[0]
    if not path.startswith("/"):
        path = "/" + path
    # Drop trailing slash except root
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path or "/"


def build_redirect_url(new_url: str, redirect_base: str) -> str:
    """Build absolute Location target from mapping entry + redirect_base."""
    new = (new_url or "").strip()
    if not new:
        return ""
    if new.startswith("http://") or new.startswith("https://"):
        # Prefer path + live base so host changes in PasarGuard still apply.
        # Absolute URLs are treated as path carriers unless base is empty.
        if redirect_base:
            return (redirect_base.rstrip("/") + path_only(new))
        return new
    path = path_only(new)
    base = (redirect_base or "").rstrip("/")
    if not base:
        return path
    return base + path


class PathIndex(dict):
    """old path → new path, plus how the old panel asked for a certain client format.

    ``client_suffixes``: what follows the link → PasarGuard client type (``/sub/x/clash``);
    an empty type means the normal answer.
    ``query_formats``: the same for a query parameter (``/sub/x?format=clash``).
    """

    client_suffixes: dict[str, str] = {}
    query_formats: dict[str, dict[str, str]] = {}

    def find(self, path: str, query: dict[str, str] | None = None) -> str | None:
        for candidate in (path, unquote(path)):
            hit = self.get(candidate) or self.get(candidate.rstrip("/") or "/")
            if hit:
                for key, formats in self.query_formats.items():
                    client = formats.get((query or {}).get(key, ""))
                    if client:
                        return f"{hit}/{client}"
                return hit
            parent, tail = candidate.rstrip("/"), ""
            for _ in range(3):
                parent, _, last = parent.rpartition("/")
                tail = f"{last}/{tail}" if tail else last
                client = self.client_suffixes.get(tail)
                if client is not None and parent in self:
                    return f"{self[parent]}/{client}" if client else self[parent]
        return None


def load_path_index(mapping_path: str | Path, redirect_base: str = "") -> PathIndex:
    """Build path → *relative* new path index (host applied at request time).

    ``redirect_base`` is accepted for API compatibility but not baked into
    values — the server resolves the live PasarGuard base on each request.

    Each mapping entry may provide:
    - ``old_subscription_url`` (required for legacy entries)
    - ``old_paths`` (optional list — used by Hiddify migrator so every client
      suffix is indexed even when flat ``#i`` keys are absent)
    - ``typed_paths`` (optional ``{old path: client type}``)
    """
    data = json.loads(Path(mapping_path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("mapping root must be an object")

    _ = redirect_base  # fallback base lives in ServerConfig / live .env
    mappings = data.get("mappings") or {}
    if not isinstance(mappings, dict):
        raise ValueError("mappings must be an object")

    index = PathIndex()
    index.client_suffixes = dict(data.get("client_suffixes") or {})
    index.query_formats = dict(data.get("query_formats") or {})

    def _put(old_raw: str, new_path: str) -> None:
        if not old_raw or not str(old_raw).strip():
            return
        old_path = path_only(old_raw)
        if not old_path or old_path == "/" or not new_path:
            return
        index[old_path] = new_path
        if old_path != "/" and not old_path.endswith("/"):
            index[old_path + "/"] = new_path

    for _key, entry in mappings.items():
        if not isinstance(entry, dict):
            continue
        new = entry.get("new_subscription_url") or ""
        new_path = path_only(new)
        if not new_path:
            continue
        old = entry.get("old_subscription_url") or ""
        if old:
            _put(old, new_path)
        extra = entry.get("old_paths")
        if isinstance(extra, (list, tuple)):
            for item in extra:
                if item:
                    _put(str(item), new_path)
        typed = entry.get("typed_paths")
        if isinstance(typed, dict):
            for item, client in typed.items():
                _put(str(item), f"{new_path}/{client}")
    return index


def normalize_mapping_file(mapping_path: str | Path, redirect_base: str = "") -> dict:
    """Normalize paths in-place and optionally stamp redirect_base (fallback only)."""
    path = Path(mapping_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    mappings = data.get("mappings") or {}
    fixed = 0
    for _key, entry in mappings.items():
        if not isinstance(entry, dict):
            continue
        old = entry.get("old_subscription_url") or ""
        new = entry.get("new_subscription_url") or ""
        if old and str(old).strip():
            old_n = path_only(old)
            if old_n != "/" and old_n != old:
                entry["old_subscription_url"] = old_n
                fixed += 1
        if new:
            new_n = path_only(new)
            if new_n != new:
                entry["new_subscription_url"] = new_n
                fixed += 1
    if redirect_base:
        data["redirect_base"] = redirect_base.rstrip("/")
    data.setdefault("version", 1)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    data["_normalized_entries"] = fixed
    return data
