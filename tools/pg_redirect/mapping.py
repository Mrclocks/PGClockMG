"""Subscription URL mapping index for pg-redirect."""

from __future__ import annotations

import base64
import hashlib
import hmac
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


class SignedIds:
    """Links whose token is ``v4,<old user id>,<issued>,<revision>`` with an HMAC (Rebecca).

    PasarGuard does not know that form and its user ids are others, so the token is
    checked here with the old panel's key.
    """

    def __init__(self, data: dict):
        self.prefix = "/" + str(data.get("prefix") or "").strip("/")
        self.secret = str(data.get("secret") or "").encode()
        self.users: dict[str, list] = dict(data.get("users") or {})

    def user_path(self, token: str) -> str | None:
        body, dot, signature = token.partition(".")
        if not dot or not self.secret:
            return None
        good = hmac.new(self.secret, body.encode(), hashlib.sha256).digest()
        good_text = base64.urlsafe_b64encode(good).decode().rstrip("=")
        if not hmac.compare_digest(good_text.encode(), signature.encode()):
            return None
        try:
            parts = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode().split(",")
        except ValueError:
            return None
        if len(parts) != 4 or parts[0] != "v4":
            return None
        revision, path = self.users.get(parts[1]) or (None, None)
        return path if path and str(revision) == parts[3] else None


class PathIndex(dict):
    """old path → new path, plus how the old panel asked for a certain client format.

    ``client_suffixes``: what follows the link → PasarGuard client type (``/sub/x/clash``);
    an empty type means the normal answer.
    ``query_formats``: the same for a query parameter (``/sub/x?format=clash``).
    ``panels``: both of them for links of further panels; ``owner`` says whose a link is.
    ``bundles``: new path → every new path the old link stood for (a shared 3x-ui subId).
    ``passthrough``: ``(old prefix, new prefix, panel)`` of links PasarGuard itself understands.
    """

    def __init__(self) -> None:
        super().__init__()
        self.client_suffixes: dict[str, str] = {}
        self.query_formats: dict[str, dict[str, str]] = {}
        self.panels: dict[str, dict] = {}
        self.owner: dict[str, str] = {}
        self.bundles: dict[str, list[str]] = {}
        self.passthrough: list[tuple[str, str, str]] = []
        self.signed: list[SignedIds] = []

    def _suffixes(self, panel: str) -> dict[str, str]:
        return (self.panels.get(panel) or {}).get("client_suffixes") or {} if panel else self.client_suffixes

    def _formats(self, panel: str) -> dict[str, dict[str, str]]:
        return (self.panels.get(panel) or {}).get("query_formats") or {} if panel else self.query_formats

    def find(self, path: str, query: dict[str, str] | None = None) -> str | None:
        for candidate in (path, unquote(path)):
            known = next((p for p in (candidate, candidate.rstrip("/") or "/") if self.get(p)), None)
            if known:
                hit = self[known]
                for key, formats in self._formats(self.owner.get(known, "")).items():
                    client = formats.get((query or {}).get(key, ""))
                    if client:
                        return f"{hit}/{client}"
                return hit
            parent, tail = candidate.rstrip("/"), ""
            for _ in range(3):
                parent, _, last = parent.rpartition("/")
                tail = f"{last}/{tail}" if tail else last
                if parent in self:
                    client = self._suffixes(self.owner.get(parent, "")).get(tail)
                    if client is not None:
                        return f"{self[parent]}/{client}" if client else self[parent]
        return self._by_token(path)

    def _by_token(self, path: str) -> str | None:
        """Links that carry a signed token instead of standing in the mapping."""
        for signed in self.signed:
            token, tail = _below(path, signed.prefix)
            new = signed.user_path(token) if token else None
            if new:
                return self._with_client(new, tail, "")
        for old, new, panel in self.passthrough:
            token, tail = _below(path, old)
            if token:
                return self._with_client(f"{new}/{token}", tail, panel)
        return None

    def _with_client(self, new: str, tail: str, panel: str) -> str:
        client = self._suffixes(panel).get(tail, tail) if tail else ""
        return f"{new}/{client}" if client else new

    def members(self, new: str) -> tuple[list[str], str]:
        """(new paths, client type) when an old link stood for several users."""
        if new in self.bundles:
            return self.bundles[new], ""
        base, _, client = new.rpartition("/")
        return (self.bundles[base], client) if base in self.bundles else ([], "")


def _below(path: str, prefix: str) -> tuple[str, str]:
    """``/sub/TOKEN/clash`` below ``/sub`` → ``("TOKEN", "clash")``."""
    if not path.startswith(prefix.rstrip("/") + "/"):
        return "", ""
    token, _, tail = path[len(prefix.rstrip("/")) + 1:].strip("/").partition("/")
    return token, tail


def load_path_index(mapping_path: str | Path, redirect_base: str = "") -> PathIndex:
    """Build path → *relative* new path index (host applied at request time).

    ``redirect_base`` is accepted for API compatibility but not baked into
    values — the server resolves the live PasarGuard base on each request.

    Each mapping entry may provide:
    - ``old_subscription_url`` (required for legacy entries)
    - ``old_paths`` (optional list — used by Hiddify migrator so every client
      suffix is indexed even when flat ``#i`` keys are absent)
    - ``typed_paths`` (optional ``{old path: client type}``)
    - ``new_subscription_urls`` (optional list — every user behind a shared old link)
    - ``panel`` (optional — whose suffix rules apply, a key of the top-level ``panels``)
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
    index.panels = {str(k): v for k, v in (data.get("panels") or {}).items() if isinstance(v, dict)}
    index.signed = [SignedIds(s) for s in data.get("signed_ids") or [] if isinstance(s, dict)]
    index.passthrough = [
        ("/" + str(p["from"]).strip("/"), "/" + str(p["to"]).strip("/"), str(p.get("panel") or ""))
        for p in data.get("passthrough") or [] if isinstance(p, dict) and p.get("from") and p.get("to")
    ]

    def _put(old_raw: str, new_path: str, panel: str) -> None:
        if not old_raw or not str(old_raw).strip():
            return
        old_path = path_only(old_raw)
        if not old_path or old_path == "/" or not new_path:
            return
        for known in (old_path, old_path + "/"):
            index[known] = new_path
            if panel:
                index.owner[known] = panel
            else:
                index.owner.pop(known, None)

    for _key, entry in mappings.items():
        if not isinstance(entry, dict):
            continue
        new_path = path_only(entry.get("new_subscription_url") or "")
        if not new_path:
            continue
        panel = str(entry.get("panel") or "")
        several = [path_only(u) for u in entry.get("new_subscription_urls") or []]
        if len(several) > 1:
            index.bundles[new_path] = several
        extra = entry.get("old_paths")
        for old in (entry.get("old_subscription_url"), *(extra if isinstance(extra, (list, tuple)) else ())):
            _put(str(old or ""), new_path, panel)
        typed = entry.get("typed_paths")
        if isinstance(typed, dict):
            for item, client in typed.items():
                _put(str(item), f"{new_path}/{client}", panel)
    return index


# What belongs to the links of one panel.
_RULES = ("client_suffixes", "query_formats")


def merge_mappings(old: dict, new: dict) -> dict:
    """Links of an earlier import next to those of a new one; the new one wins a conflict."""
    old, new = json.loads(json.dumps(old)), json.loads(json.dumps(new))
    panels: dict[str, dict] = dict(old.get("panels") or {})
    name, n = "earlier", 1
    while name in panels:
        n += 1
        name = f"earlier{n}"
    panels[name] = {k: old.get(k) or {} for k in _RULES}
    taken = {
        path_only(p)
        for e in (new.get("mappings") or {}).values() if isinstance(e, dict)
        for p in (e.get("old_subscription_url"), *(e.get("old_paths") or []), *(e.get("typed_paths") or {})) if p
    }
    mappings: dict[str, dict] = {}
    for key, entry in (old.get("mappings") or {}).items():
        if not isinstance(entry, dict):
            continue
        paths = [p for p in (entry.get("old_subscription_url"), *(entry.get("old_paths") or [])) if p]
        paths = [p for p in paths if path_only(p) not in taken]
        typed = {p: c for p, c in (entry.get("typed_paths") or {}).items() if path_only(p) not in taken}
        if not paths and not typed:
            continue
        mappings[key if entry.get("panel") else f"{name}:{key}"] = {
            **entry, "old_subscription_url": paths[0] if paths else "", "old_paths": paths[1:], "typed_paths": typed,
            "panel": entry.get("panel") or name,
        }
    mappings.update(new.get("mappings") or {})
    earlier = [{**p, "panel": p.get("panel") or name} for p in old.get("passthrough") or []]
    both = [*(new.get("passthrough") or []), *earlier]
    seen: set[tuple] = set()
    passthrough = [p for p in both if not ((k := (p.get("from"), p.get("to"))) in seen or seen.add(k))]
    used = {e.get("panel") for e in mappings.values()} | {p.get("panel") for p in passthrough}
    panels = {k: v for k, v in {**panels, **(new.get("panels") or {})}.items() if k in used}
    return {
        **old, **new, "panels": panels, "mappings": mappings,
        "passthrough": passthrough,
        "signed_ids": [*(new.get("signed_ids") or []), *(old.get("signed_ids") or [])],
    }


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
