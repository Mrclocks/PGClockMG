"""Importers for other panels: read their database, write a PasarGuard one.

Each importer module has ``matches(source)``, ``listen(source, env)`` (where its old
subscription links were served) and ``convert(source, landing, files)``.
"""

from __future__ import annotations

from types import ModuleType

from app.services.panel_import import hiddify, marzneshin, rebecca, remnawave, sui, xui
from app.services.panel_import.source_db import SourceDb

# Order matters: the most specific schema is tried first.
IMPORTERS: dict[str, ModuleType] = {
    "remnawave": remnawave, "rebecca": rebecca, "marzneshin": marzneshin, "s-ui": sui, "3x-ui": xui,
    "hiddify": hiddify,
}


def identify(source: SourceDb, expected: str = "") -> str | None:
    """Which panel a database belongs to; the operator's choice wins when it fits."""
    if expected in IMPORTERS and IMPORTERS[expected].matches(source):
        return expected
    return next((name for name, module in IMPORTERS.items() if module.matches(source)), None)
