"""One old link that stood for several users (3x-ui clients sharing a subId).

PasarGuard has one subscription for each user, so their answers are fetched from the panel
on this machine and joined into one of the same format.
"""

from __future__ import annotations

import base64
import http.client
import json
import re
import ssl
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlsplit

TIMEOUT = 10.0
_MAX_BODY = 8 * 1024 * 1024
_NOT_FORWARDED = {
    "host", "connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "content-length",
    "content-type", "accept-encoding", "expect", "forwarded",
}
_NOT_RETURNED = {
    "connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding", "date", "server", "etag",
    "subscription-userinfo",
}
_GROUPS = {"selector", "urltest"}


@dataclass
class Answer:
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


def fetch(base: str, path: str, headers: dict[str, str], *, host: str = "", verify: bool = True) -> Answer:
    """GET without following redirects; an empty answer when the panel cannot be reached."""
    parts = urlsplit(base)
    try:
        if parts.scheme == "https":
            context = ssl.create_default_context()
            if not verify:
                context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                parts.hostname or "", parts.port or 443, timeout=TIMEOUT, context=context)
        else:
            conn = http.client.HTTPConnection(parts.hostname or "", parts.port or 80, timeout=TIMEOUT)
        try:
            sent = {k: v for k, v in headers.items() if k.lower() not in _NOT_FORWARDED and not k.lower().startswith("x-forwarded")}
            conn.request("GET", path, headers={**sent, "Host": host or parts.netloc, "Connection": "close"})
            reply = conn.getresponse()
            body = reply.read(_MAX_BODY + 1)
            if len(body) > _MAX_BODY:
                return Answer()
            return Answer(reply.status, {k.lower(): v for k, v in reply.getheaders()}, body)
        finally:
            conn.close()
    except (OSError, http.client.HTTPException, ValueError):
        return Answer()


def fetch_all(bases: list[tuple[str, str, bool]], paths: list[str], headers: dict[str, str]) -> list[Answer]:
    """The good answers, in order. ``bases``: (address, Host header, verify the certificate)."""
    def one(path: str) -> Answer:
        for base, host, verify in bases:
            answer = fetch(base, path, headers, host=host, verify=verify)
            if answer.status:
                return answer
        return Answer()

    with ThreadPoolExecutor(max_workers=min(8, len(paths))) as pool:
        return [a for a in pool.map(one, paths) if a.status == 200]


def join(answers: list[Answer]) -> Answer | None:
    """One subscription from several of the same format; None when that is not possible."""
    if not answers:
        return None
    first = answers[0]
    headers = {k: v for k, v in first.headers.items() if k not in _NOT_RETURNED and v.isascii()}
    usage = join_usage([a.headers.get("subscription-userinfo", "") for a in answers])
    if usage:
        headers["subscription-userinfo"] = usage
    if len(answers) == 1:
        return Answer(200, headers, first.body)
    kind = first.headers.get("content-type", "").lower()
    texts = [a.body.decode("utf-8", errors="replace") for a in answers]
    if "html" in kind:
        return None
    body = _join_json(texts) if texts[0].lstrip()[:1] in ("{", "[") else _join_links(texts) or _join_yaml(texts)
    return Answer(200, headers, body.encode()) if body else None


def join_usage(values: list[str]) -> str:
    """Sum of the traffic and quotas; a user without a quota makes the total unlimited (0)."""
    rows = [
        {k.strip().lower(): int(float(v)) for k, v in re.findall(r"([\w-]+)\s*=\s*([\d.]+)", value)}
        for value in values if value
    ]
    if not rows:
        return ""
    totals = [r.get("total", 0) for r in rows]
    ends = [r["expire"] for r in rows if r.get("expire")]
    out = {
        "upload": sum(r.get("upload", 0) for r in rows), "download": sum(r.get("download", 0) for r in rows),
        "total": sum(totals) if all(totals) else 0, "expire": min(ends) if ends else 0,
    }
    return "; ".join(f"{k}={v}" for k, v in out.items())


def _join_links(texts: list[str]) -> str:
    """Share links, as they are or in base64."""
    plain, encoded = [], False
    for n, text in enumerate(texts):
        if "://" not in text:
            try:
                raw = "".join(text.split())
                text = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True).decode()
            except ValueError:
                return ""
            encoded = encoded or n == 0
        elif re.search(r"(?m)^\s*(proxies|proxy-groups)\s*:", text):
            return ""
        plain += [line for line in text.splitlines() if line.strip()]
    text = "\n".join(dict.fromkeys(plain))
    return base64.b64encode(text.encode()).decode() if encoded else text


def _join_json(texts: list[str]) -> str:
    try:
        docs = [json.loads(t) for t in texts]
    except ValueError:
        return ""
    if all(isinstance(d, list) for d in docs):  # Xray: one complete config for each server
        return json.dumps([x for d in docs for x in d], ensure_ascii=False)
    if not all(isinstance(d, dict) for d in docs):
        return ""
    if all(any("protocol" in o for o in d.get("outbounds") or []) for d in docs):
        return json.dumps(docs, ensure_ascii=False)
    for other in docs[1:]:  # sing-box
        _merge_named(docs[0], other, ("outbounds", "endpoints"), "outbounds", "tag", "outbounds")
    return json.dumps(docs[0], ensure_ascii=False)


def _join_yaml(texts: list[str]) -> str:
    try:
        import yaml
    except ImportError:  # not part of Python; the caller falls back to the first user
        return ""
    try:
        docs = [yaml.safe_load(t) for t in texts]
    except yaml.YAMLError:
        return ""
    if not all(isinstance(d, dict) and isinstance(d.get("proxies"), list) for d in docs):
        return ""
    for other in docs[1:]:
        _merge_named(docs[0], other, ("proxies",), "proxy-groups", "name", "proxies")
    return yaml.safe_dump(docs[0], allow_unicode=True, sort_keys=False)


def _merge_named(base: dict, other: dict, servers: tuple[str, ...], groups: str, name: str, members: str) -> None:
    """Add the servers of ``other`` to ``base`` and to the groups that list them there."""
    used = {str(x.get(name)) for key in {*servers, groups} for x in base.get(key) or [] if isinstance(x, dict)}
    renamed: dict[str, str] = {}
    for key in servers:
        for item in other.get(key) or []:
            if not isinstance(item, dict) or item in (base.get(key) or []):
                continue
            if key == groups and (item.get("type") in _GROUPS or not (item.get("server") or item.get("peers"))):
                continue  # groups are extended below; "direct" and the like exist already
            old = str(item.get(name))
            new, n = old, 1
            while new in used:
                n += 1
                new = f"{old} ({n})"
            used.add(new)
            renamed[old] = new
            base.setdefault(key, []).append({**item, name: new})
    theirs = {str(g.get(name)): g.get(members) or [] for g in other.get(groups) or [] if isinstance(g, dict)}
    for group in base.get(groups) or []:
        if isinstance(group, dict) and isinstance(group.get(members), list):
            group[members] += [renamed[m] for m in theirs.get(str(group.get(name)), []) if m in renamed]
