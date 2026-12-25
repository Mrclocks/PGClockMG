"""Async HTTP(S) redirect server — stdlib only."""

from __future__ import annotations

import asyncio
import logging
import signal
import ssl
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import bundle
from .base_url import local_base, resolve_live_base
from .config import ServerConfig, SslConfig, load_config
from .mapping import PathIndex, build_redirect_url, load_path_index, path_only

log = logging.getLogger("pg_redirect")

READ_TIMEOUT = 10.0


def _http_response(status: int, reason: str, headers: dict[str, str], body: bytes = b"") -> bytes:
    lines = [f"HTTP/1.1 {status} {reason}"]
    hdrs = {k.title(): v for k, v in headers.items()}
    hdrs.setdefault("Content-Length", str(len(body)))
    hdrs.setdefault("Connection", "close")
    hdrs.setdefault("Server", "pg-redirect")
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    lines.append("")
    lines.append("")
    return ("\r\n".join(lines)).encode("utf-8") + body


async def _read_request(
    reader: asyncio.StreamReader,
    limit: int = 65536,
    timeout: float = READ_TIMEOUT,
    headers: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return (method, target) from the first request line; target keeps its query.

    The request headers are added to ``headers`` when given.
    """
    try:
        line = await asyncio.wait_for(reader.readline(), timeout)
    except (asyncio.TimeoutError, ValueError, OSError):
        return "", ""
    if not line or len(line) > limit:
        return "", ""
    text = line.decode("iso-8859-1", errors="replace")
    first = text.split("\r\n", 1)[0].split("\n", 1)[0]
    parts = first.split()
    if len(parts) < 2:
        return "", ""
    method, target = parts[0], parts[1]
    # Also accept absolute-form targets (http://host/path)
    path = target or "/"
    if path.startswith("http://") or path.startswith("https://"):
        # authority + path — keep only the path portion
        rest = path.split("://", 1)[1]
        slash = rest.find("/")
        path = rest[slash:] if slash >= 0 else "/"
    if not path.startswith("/"):
        path = "/" + path
    # Drain remaining request headers so closing the socket sends FIN instead of TCP RST.
    import time
    deadline = time.monotonic() + timeout
    total_bytes = len(line)
    for _ in range(100):
        rem = deadline - time.monotonic()
        if rem <= 0 or total_bytes >= limit:
            break
        try:
            hdr = await asyncio.wait_for(reader.readline(), rem)
        except (asyncio.TimeoutError, ValueError, OSError):
            break
        if not hdr or hdr in (b"\r\n", b"\n"):
            break
        total_bytes += len(hdr)
        if headers is not None:
            name, colon, value = hdr.decode("iso-8859-1").partition(":")
            if colon and name.strip():
                headers[name.strip()] = value.strip()
    return method.upper(), path


class RedirectApp:
    def __init__(self, config: ServerConfig, path_index: dict[str, str]):
        self.config = config
        self.path_index = path_index

    def lookup(self, path: str, query: str = "") -> str | None:
        if isinstance(self.path_index, PathIndex):
            return self.path_index.find(path, dict(parse_qsl(query)))
        if path in self.path_index:
            return self.path_index[path]
        if path != "/" and path.endswith("/"):
            return self.path_index.get(path.rstrip("/"))
        return self.path_index.get(path + "/")

    def live_redirect_base(self) -> str:
        """Current PasarGuard public base (domain if set, else IP); tracks .env changes."""
        return resolve_live_base(
            env_path=getattr(self.config, "pasarguard_env", None) or "/opt/pasarguard/.env",
            fallback=self.config.redirect_base or "",
            cache_key=f"{getattr(self.config, 'pasarguard_env', '')}|{self.config.redirect_base}",
        )

    def _joined(self, mapped: str, headers: dict[str, str]) -> bundle.Answer | None:
        """The answer for an old link that several users shared; None: redirect as usual."""
        if not isinstance(self.path_index, PathIndex):
            return None
        paths, client = self.path_index.members(mapped)
        accept = next((v for k, v in headers.items() if k.lower() == "accept"), "")
        if not paths or "text/html" in accept:
            return None
        public = self.live_redirect_base()
        local = local_base(self.config.pasarguard_env)
        bases = [(local, urlsplit(public).netloc, False)] if local else []
        answers = bundle.fetch_all(
            [*bases, (public, "", True)], [f"{p}/{client}" if client else p for p in paths], headers,
        )
        return bundle.join(answers)

    def resolve_location(self, mapped: str) -> str:
        """Map relative (or legacy absolute) target → absolute Location with live base."""
        rel = path_only(mapped) if mapped else ""
        if not rel:
            return ""
        return build_redirect_url(rel, self.live_redirect_base())

    async def handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        try:
            headers: dict[str, str] = {}
            method, target_path = await _read_request(reader, headers=headers)
            path, _, query = target_path.partition("?")
            if not method:
                writer.close()
                await writer.wait_closed()
                return

            if path in ("/healthz", "/health", "/ping"):
                body = b"ok\n"
                resp = _http_response(
                    200, "OK",
                    {"Content-Type": "text/plain; charset=utf-8"},
                    body,
                )
                writer.write(resp)
                await writer.drain()
                return

            if method not in ("GET", "HEAD", "OPTIONS"):
                resp = _http_response(
                    405, "Method Not Allowed",
                    {"Content-Type": "text/plain; charset=utf-8", "Allow": "GET, HEAD"},
                    b"method not allowed\n",
                )
                writer.write(resp)
                await writer.drain()
                return

            mapped = self.lookup(path, query)
            if not mapped:
                log.info("404 %s %s peer=%s", method, path, peer)
                resp = _http_response(
                    404, "Not Found",
                    {"Content-Type": "text/plain; charset=utf-8"},
                    b"not found\n",
                )
                writer.write(resp)
                await writer.drain()
                return

            joined = await asyncio.to_thread(self._joined, mapped, headers)
            if joined:
                log.info("200 %s %s (shared link) peer=%s", method, path, peer)
                writer.write(_http_response(
                    200, "OK", {**joined.headers, "content-length": str(len(joined.body))},
                    b"" if method == "HEAD" else joined.body,
                ))
                await writer.drain()
                return

            target = self.resolve_location(mapped)
            log.info("301 %s %s -> %s peer=%s", method, path, target, peer)
            resp = _http_response(
                301, "Moved Permanently",
                {
                    "Location": target,
                    "Content-Type": "text/plain; charset=utf-8",
                },
                b"",
            )
            writer.write(resp)
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        except Exception:
            log.exception("handler error peer=%s", peer)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


def _ssl_context(cert: SslConfig) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    # cert/key are PEM text embedded in the config
    with tempfile.TemporaryDirectory() as folder:
        files = Path(folder, "cert.pem"), Path(folder, "key.pem")
        for file, text in zip(files, (cert.cert, cert.key)):
            file.touch(mode=0o600)
            file.write_text(text)
        ctx.load_cert_chain(*files)
    return ctx


def _make_ssl_context(certs: list[SslConfig]) -> ssl.SSLContext | None:
    """The first certificate is the default; others answer for their own host names."""
    if not certs:
        return None
    contexts = [(_ssl_context(c), c.names) for c in certs]
    default = contexts[0][0]

    def choose(sock: ssl.SSLObject, name: str | None, _ctx: ssl.SSLContext) -> None:
        host = (name or "").lower()
        for wanted in (host, "*." + host.partition(".")[2]):
            for ctx, names in contexts:
                if host and wanted in names:
                    sock.context = ctx
                    return

    if len(contexts) > 1:
        default.sni_callback = choose
    return default


async def serve(config: ServerConfig, path_index: dict[str, str]) -> None:
    app = RedirectApp(config, path_index)
    servers = []
    labels: list[str] = []
    for listener in config.all_listeners():
        context = _make_ssl_context(listener.certs)
        servers.append(await asyncio.start_server(app.handle, host=config.host, port=listener.port, ssl=context))
        labels.append(f"{'https' if context else 'http'}:{listener.port}")
    log.info(
        "pg-redirect listening on %s (%d mappings, base=%s)",
        ", ".join(labels), len(path_index), config.redirect_base or "(none)",
    )

    stop = asyncio.Event()

    def _stop(*_args):
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:
            # Windows
            signal.signal(sig, lambda *_: _stop())

    try:
        await stop.wait()
        log.info("pg-redirect shutting down")
    finally:
        for server in servers:
            server.close()
        for server in servers:
            await server.wait_closed()


def run_from_files(config_path: str | Path, map_path: str | Path) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config(config_path)
    index = load_path_index(map_path, redirect_base=config.redirect_base)
    if not index:
        log.warning("mapping index is empty — all subscription paths will 404")
    asyncio.run(serve(config, index))
