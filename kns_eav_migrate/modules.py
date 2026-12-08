from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

from .config import ROOT

CATALOG_PATH = ROOT / "modules" / "catalog.json"


@lru_cache(maxsize=1)
def load_catalog() -> dict[str, Any]:
    if not CATALOG_PATH.exists():
        return {"version": 0, "approach": {"steps": []}, "modules": []}
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def list_modules() -> list[dict[str, Any]]:
    cat = load_catalog()
    mods = list(cat.get("modules") or [])
    return sorted(mods, key=lambda m: (m.get("wave", 99), m.get("id", "")))


def get_module(module_id: str) -> dict[str, Any] | None:
    for m in list_modules():
        if m.get("id") == module_id:
            return m
    return None


def approach() -> dict[str, Any]:
    return load_catalog().get("approach") or {}


def reload_catalog() -> dict[str, Any]:
    load_catalog.cache_clear()
    return load_catalog()


def catalog_meta() -> dict[str, Any]:
    return load_catalog().get("meta") or {}


def module_dependencies(module_id: str) -> list[dict[str, Any]]:
    mod = get_module(module_id) or {}
    by_id = {m["id"]: m for m in list_modules()}
    out = []
    for mid in mod.get("depends_on_modules") or []:
        m = by_id.get(mid)
        if m:
            out.append(
                {
                    "id": mid,
                    "name": m.get("name"),
                    "wave": m.get("wave"),
                    "status": m.get("status"),
                }
            )
    return out
