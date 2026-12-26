"""Settings PasarGuard 6 no longer reads, rewritten to what replaced them.

Up to 5.6 a host has its own noise and Xray fragment, and a Shadowsocks user its own method.
From 6 on both belong elsewhere: FinalMask on the host, one method on the inbound. The panel's
upgrade drops the old values, so they are carried over here.

Only the standard library: this file is also mounted into the panel's container.
"""

from __future__ import annotations

import base64
import binascii
import copy
import re
from collections import Counter
from typing import Any, Iterable

DEFAULT_SS_METHOD = "chacha20-ietf-poly1305"
SS_METHODS = {"aes-128-gcm", "aes-256-gcm", DEFAULT_SS_METHOD, "xchacha20-poly1305"}
_RANGE = re.compile(r"\d{1,16}(-\d{1,16})?")
_DIALING = ("turn", "udphop", "xicmp")  # these open the connection and stay last


def _range(value: Any) -> str | None:
    text = str(value if value is not None else "").strip()
    return text if _RANGE.fullmatch(text) else None


def _fragment(old: Any) -> dict | None:
    if not isinstance(old, dict):
        return None
    packets = str(old.get("packets") or "").strip()
    length = _range(old.get("length"))
    delay = _range(old.get("interval") or old.get("delay") or 0)
    # Xray refuses the whole configuration for a zero length or packet number.
    if packets != "tlshello" and not (_range(packets) and int(packets.split("-")[0])):
        return None
    if not length or not int(length.split("-")[0]) or not delay:
        return None
    settings = {"packets": packets, "length": length, "delay": delay}
    if split := _range(old.get("maxSplit") or old.get("max_split")):
        settings["maxSplit"] = split
    return {"type": "fragment", "settings": settings}


def _packet_ok(kind: str, packet: Any) -> bool:
    if not packet or not isinstance(packet, str):
        return False
    try:
        if kind == "hex":
            bytes.fromhex(packet)
        elif kind == "base64":
            base64.b64decode(packet, validate=True)
    except (ValueError, binascii.Error):
        return False
    return kind in ("str", "hex", "base64")


def _noise(old: Any) -> tuple[dict | None, bool]:
    """(FinalMask layer, whether something had to be left out)."""
    items, lost = [], False
    for one in old if isinstance(old, list) else []:
        one = one if isinstance(one, dict) else {}
        kind, packet, delay = str(one.get("type") or ""), one.get("packet"), _range(one.get("delay") or 0)
        if kind == "rand" and _range(packet) and delay:
            items.append({"rand": _range(packet), "delay": delay})
        elif delay and _packet_ok(kind, packet):
            items.append({"type": kind, "packet": packet, "delay": delay})
        else:
            lost = True
    return ({"type": "noise", "settings": {"noise": items}} if items else None), lost


def _has(layers: list, kind: str) -> bool:
    return any(isinstance(x, dict) and x.get("type") == kind for x in layers)


def final_mask(fragment: Any, noise: Any, own: Any = None, inbound: Any = None) -> tuple[dict | None, bool]:
    """FinalMask of a host with the old fragment and noise in it, and whether something was lost.

    None when there is nothing to change. A host's mask replaces the one of its inbound, so
    a host without its own starts from ``inbound`` (see ``inbound_masks``).
    """
    old_fragment = fragment.get("xray") if isinstance(fragment, dict) else None
    old_noise = noise.get("xray") if isinstance(noise, dict) else None
    tcp_layer = _fragment(old_fragment) if old_fragment else None
    udp_layer, lost = _noise(old_noise)
    lost = lost or bool(old_fragment and not tcp_layer)
    if not tcp_layer and not udp_layer:
        return None, lost
    base = own if isinstance(own, dict) and own else inbound
    mask = copy.deepcopy(base) if isinstance(base, dict) else {}
    tcp, udp = list(mask.get("tcp") or []), list(mask.get("udp") or [])
    if tcp_layer and not _has(tcp, "fragment"):
        mask["tcp"] = [*tcp, tcp_layer]
    if udp_layer and not _has(udp, "noise"):
        at = len(udp)
        while at and isinstance(udp[at - 1], dict) and udp[at - 1].get("type") in _DIALING:
            at -= 1
        mask["udp"] = [*udp[:at], udp_layer, *udp[at:]]
    return mask, lost


def _client_side(mask: dict) -> dict:
    """What clients may see of an inbound's mask, the way the panel itself hands it out."""
    out = dict(mask)
    for side in ("tcp", "udp"):
        layers = []
        for layer in mask.get(side) or []:
            if not isinstance(layer, dict) or str(layer.get("type")).strip().lower() == "filter":
                continue
            settings = layer.get("settings")
            if layer.get("type") == "xmc" and isinstance(settings, dict) and isinstance(settings.get("yggdrasil"), dict):
                login = {"api": settings["yggdrasil"].get("api")}
                layer = {**layer, "settings": {**settings, "yggdrasil": login}}
            layers.append(layer)
        out[side] = layers
        if not layers:
            del out[side]
    return out


def inbound_masks(configs: Iterable[Any]) -> dict[str, dict]:
    """Inbound tag → the client side of its FinalMask, for the inbounds that have one."""
    found = {}
    for config in configs:
        for inbound in (config or {}).get("inbounds") or []:
            stream = inbound.get("streamSettings") or {}
            mask = stream.get("finalmask") or stream.get("finalMask")
            if isinstance(mask, dict) and mask:
                found[str(inbound.get("tag"))] = _client_side(mask)
    return found


def one_method_per_inbound(
    configs: dict[int, dict], members: dict[str, set[int]], users: dict[int, tuple[str, str]],
) -> tuple[set[int], list[str]]:
    """Give every classic Shadowsocks inbound the method most of its users have.

    ``configs`` are changed in place. Returns the ids of the changed ones and the names of
    the users with another method: they cannot connect before they update their subscription.
    """
    changed: set[int] = set()
    others: dict[int, str] = {}
    for config_id, config in configs.items():
        for inbound in (config or {}).get("inbounds") or []:
            if inbound.get("protocol") != "shadowsocks":
                continue
            settings = inbound.get("settings") or {}
            now = str(settings.get("method") or "")
            if now.startswith("2022-"):
                continue
            here = [i for i in sorted(members.get(str(inbound.get("tag")), ())) if i in users]
            votes = Counter(users[i][1] for i in here if users[i][1] in SS_METHODS)
            if not votes:
                continue
            best = max(votes, key=lambda m: (votes[m], m == now, m == DEFAULT_SS_METHOD, m))
            others.update((i, users[i][0]) for i in here if users[i][1] != best)
            if best != now:
                inbound["settings"] = {**settings, "method": best}
                changed.add(config_id)
    return changed, [others[i] for i in sorted(others)]


def user_method(proxy_settings: Any) -> str:
    own = proxy_settings.get("shadowsocks") if isinstance(proxy_settings, dict) else None
    return str((own or {}).get("method") or DEFAULT_SS_METHOD)


MEMBERS_SQL = (
    "SELECT DISTINCT i.tag, ug.user_id FROM users_groups_association ug "
    "JOIN inbounds_groups_association ig ON ig.group_id = ug.groups_id "
    "JOIN inbounds i ON i.id = ig.inbound_id"
)
