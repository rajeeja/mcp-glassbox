"""Pluggable extractor registry.

Glassbox always runs its generic MCP core (status, isError, text/JSON/image
content, titles, retries). Extractors layer server-specific knowledge on top.

Register your own in any of three ways:

* Python: ``mcp_glassbox.extractors.register(MyExtractor())``
* Env var: ``MCP_GLASSBOX_EXTRACTORS="my_pkg.glassbox:MyExtractor,other:make"``
* Packaging entry point in group ``mcp_glassbox.extractors``

Set ``MCP_GLASSBOX_EXTRACTORS_DISABLE="scientific"`` to switch built-ins off.
"""

from __future__ import annotations

import importlib
import os
import sys
from importlib.metadata import entry_points
from typing import Any

from mcp_glassbox.extractors.base import Extractor, ToolCallContext, upsert_preflight
from mcp_glassbox.extractors.scientific import ScientificEnvelopeExtractor

__all__ = [
    "Extractor",
    "ToolCallContext",
    "active_extractors",
    "register",
    "reset",
    "upsert_preflight",
]

_REGISTRY: list[Extractor] = []
_LOADED = False


def register(extractor: Extractor) -> Extractor:
    """Add an extractor (later registrations run after earlier ones)."""
    if not any(e.name == extractor.name for e in _REGISTRY):
        _REGISTRY.append(extractor)
    return extractor


def reset() -> None:
    """Clear the registry (mainly for tests)."""
    global _LOADED
    _REGISTRY.clear()
    _LOADED = False


def _instantiate(obj: Any) -> Extractor | None:
    inst = (
        obj()
        if isinstance(obj, type) or (callable(obj) and not isinstance(obj, Extractor))
        else obj
    )
    return inst if isinstance(inst, Extractor) else None


def _load_spec(spec: str) -> None:
    mod_name, _, attr = spec.strip().partition(":")
    try:
        obj: Any = importlib.import_module(mod_name)
        for part in filter(None, attr.split(".")):
            obj = getattr(obj, part)
        inst = _instantiate(obj)
        if inst is not None:
            register(inst)
    except Exception as exc:  # never break the proxied server over a bad plugin
        print(f"[mcp-glassbox] could not load extractor {spec!r}: {exc}", file=sys.stderr)


def _ensure_loaded() -> None:
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    disabled = {
        s.strip() for s in os.environ.get("MCP_GLASSBOX_EXTRACTORS_DISABLE", "").split(",") if s
    }
    if "scientific" not in disabled:
        register(ScientificEnvelopeExtractor())
    try:
        for ep in entry_points(group="mcp_glassbox.extractors"):
            if ep.name not in disabled:
                _load_spec(ep.value)
    except Exception:
        pass
    for spec in os.environ.get("MCP_GLASSBOX_EXTRACTORS", "").split(","):
        if spec.strip():
            _load_spec(spec)


def active_extractors() -> list[Extractor]:
    _ensure_loaded()
    return list(_REGISTRY)
