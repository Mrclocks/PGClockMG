"""The address other machines reach this server at.

Cloud servers often sit behind NAT: the network card has a private address and the public
one is only visible from outside. Such an address in a link or a host works for nobody.
"""

from __future__ import annotations

import ipaddress
import socket
import time
import urllib.request

_SERVICES = ("https://api.ipify.org", "https://ipv4.icanhazip.com", "https://ifconfig.io/ip")
_RETRY_AFTER = 300.0
_found: dict[str, tuple[float, str]] = {}


def local_ip() -> str:
    """Address of the network card that leads to the internet. Sends nothing."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0] or "127.0.0.1"
    except OSError:
        return "127.0.0.1"


def is_public(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def _ask_outside() -> str:
    for url in _SERVICES:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
            with urllib.request.urlopen(request, timeout=3) as reply:
                ip = reply.read(64).decode("ascii", "ignore").strip()
        except (OSError, ValueError):
            continue
        if is_public(ip):
            return ip
    return ""


def public_ip() -> str:
    """The public IPv4 address; the local one when the public one cannot be found out."""
    local = local_ip()
    if is_public(local):
        return local
    seen, answer = _found.get(local, (0.0, ""))
    if not answer and (not seen or time.monotonic() - seen > _RETRY_AFTER):
        answer = _ask_outside()
        _found[local] = (time.monotonic(), answer)
    return answer or local
