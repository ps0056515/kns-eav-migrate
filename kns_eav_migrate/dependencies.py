from __future__ import annotations

import json
import re
from typing import Any

from .config import Settings, load_settings
from .db import Db
from .modules import get_module, list_modules


def _table_exists(all_tables: set[str], name: str) -> bool:
    return name in all_tables


def guess_tables_from_fk_columns(columns: list[dict[str, Any]], all_tables: list[str]) -> list[dict[str, Any]]:
    """Heuristic: company_id -> company_master/company_*; employee_id -> employee_*; etc."""
    table_set = set(all_tables)
    guesses: list[dict[str, Any]] = []
    seen = set()

    # common singular/plural/master suffixes
    def candidates_for(stem: str) -> list[str]:
        opts = [
            stem,
            f"{stem}s",
            f"{stem}_master",
            f"{stem}s_master",
            f"acc_{stem}",
            f"bd_{stem}",
            f"crm_{stem}",
            f"employee_{stem}",
        ]
        # also strip trailing 's' for plurals already
        if stem.endswith("s") and len(stem) > 3:
            opts.append(stem[:-1])
            opts.append(f"{stem[:-1]}_master")
        return opts

    for col in columns:
        name = str(col.get("Field") or col.get("column_name") or col.get("COLUMN_NAME") or "")
        if not name or name in ("id", "added_by", "updated_by"):
            continue
        if not name.endswith("_id"):
            continue
        stem = name[:-3]  # drop _id
        if stem in ("legacy_mysql",):
            continue
        for cand in candidates_for(stem):
            # fuzzy contains match among known tables
            matches = [t for t in all_tables if t == cand or t.startswith(cand + "_") or t == f"{cand}s"]
            if not matches:
                matches = [t for t in all_tables if stem in t and not t.endswith("_view")][:5]
            for t in matches:
                if t in seen:
                    continue
                seen.add(t)
                guesses.append(
                    {
                        "table": t,
                        "reason": f"column `{name}` likely references `{t}`",
                        "via_column": name,
                        "confidence": 70 if t == cand or t == f"{cand}_master" else 40,
                    }
                )
            if matches:
                break
    guesses.sort(key=lambda g: -g["confidence"])
    return guesses


def module_for_table(table: str) -> dict[str, Any] | None:
    for m in list_modules():
        if table in (m.get("source_tables") or []):
            return {"id": m["id"], "name": m["name"], "wave": m.get("wave"), "status": m.get("status")}
    return None


def analyze_dependencies(
    module_id: str,
    table: str | None = None,
    use_ai: bool = True,
) -> dict[str, Any]:
    """Return dependent modules + prerequisite tables for a module/table."""
    settings = load_settings()
    mod = get_module(module_id) or {}
    mods_by_id = {m["id"]: m for m in list_modules()}

    dep_module_ids = list(mod.get("depends_on_modules") or [])
    dep_modules = []
    for mid in dep_module_ids:
        m = mods_by_id.get(mid)
        if m:
            dep_modules.append(
                {
                    "id": mid,
                    "name": m.get("name"),
                    "wave": m.get("wave"),
                    "status": m.get("status"),
                    "reason": f"Module `{module_id}` depends on `{mid}` (migrate earlier wave / shared refs).",
                }
            )

    preferred = list(mod.get("preferred_table_order") or [])
    within_module: list[dict[str, Any]] = []
    for t in preferred:
        if table and t == table:
            break
        within_module.append(
            {
                "table": t,
                "module_id": module_id,
                "reason": "Catalog preferred order (lookups/masters before this table).",
                "confidence": 80,
            }
        )

    fk_deps: list[dict[str, Any]] = []
    ai_notes = None
    if table:
        with Db(settings) as db:
            cols = db.mysql_query(f"SHOW COLUMNS FROM `{table}`")
            # all tables for matching
            all_tables = []
            for m in list_modules():
                all_tables.extend(m.get("source_tables") or [])
            # unique preserve order
            seen = set()
            uniq = []
            for t in all_tables:
                if t not in seen:
                    seen.add(t)
                    uniq.append(t)
            fk_deps = guess_tables_from_fk_columns(cols, uniq)
            # annotate module
            for g in fk_deps:
                owner = module_for_table(g["table"])
                g["module_id"] = (owner or {}).get("id")
                g["module_name"] = (owner or {}).get("name")

        if use_ai and settings.ai_enabled:
            try:
                ai_notes = _ai_dependency_notes(settings, module_id, table, cols, dep_modules, fk_deps)
            except Exception as e:
                ai_notes = {"error": str(e)}

    # merge prerequisite tables (preferred + fk), unique
    prereq_tables: list[dict[str, Any]] = []
    seen_t = set()
    for item in within_module + fk_deps:
        t = item["table"]
        if table and t == table:
            continue
        if t in seen_t:
            continue
        seen_t.add(t)
        prereq_tables.append(item)

    return {
        "module_id": module_id,
        "table": table,
        "dependent_modules": dep_modules,
        "prerequisite_tables": prereq_tables,
        "preferred_table_order": preferred,
        "ai": ai_notes,
        "summary": _summary(module_id, table, dep_modules, prereq_tables),
    }


def _summary(module_id: str, table: str | None, dep_modules: list, prereq_tables: list) -> str:
    parts = []
    if dep_modules:
        names = ", ".join(f"{d['name']} (`{d['id']}`)" for d in dep_modules)
        parts.append(f"Migrate these modules first: {names}.")
    else:
        parts.append(f"Module `{module_id}` has no upstream module dependencies.")
    if table:
        if prereq_tables:
            tops = ", ".join(f"`{p['table']}`" for p in prereq_tables[:8])
            more = f" (+{len(prereq_tables)-8} more)" if len(prereq_tables) > 8 else ""
            parts.append(f"Before `{table}`, consider migrating: {tops}{more}.")
        else:
            parts.append(f"No strong table prerequisites detected for `{table}`.")
    return " ".join(parts)


def _ai_dependency_notes(
    settings: Settings,
    module_id: str,
    table: str,
    columns: list[dict[str, Any]],
    dep_modules: list[dict[str, Any]],
    fk_deps: list[dict[str, Any]],
) -> dict[str, Any]:
    from openai import OpenAI

    client = OpenAI(api_key=settings.openai_api_key)
    payload = {
        "module_id": module_id,
        "table": table,
        "columns": [
            {
                "name": c.get("Field") or c.get("column_name"),
                "type": c.get("Type") or c.get("COLUMN_TYPE"),
            }
            for c in columns
        ],
        "known_module_dependencies": dep_modules,
        "heuristic_table_dependencies": fk_deps[:30],
        "ask": (
            "List prerequisite modules and tables that should be migrated BEFORE this table. "
            "Return JSON: {prerequisite_modules:[{id,reason}], prerequisite_tables:[{table,reason,priority}], "
            "blocked_if_missing:[...], notes: string}. Be concise. Prefer real ERP dependency logic."
        ),
    }
    resp = client.chat.completions.create(
        model=settings.openai_model,
        temperature=0.1,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": (
                    "You are a data migration architect for a MySQL ERP → Postgres EAV migration. "
                    "Identify dependency order only. Do not invent tables that are clearly unrelated."
                ),
            },
            {"role": "user", "content": json.dumps(payload)[:100000]},
        ],
    )
    content = resp.choices[0].message.content or "{}"
    doc = json.loads(content)
    doc["mapper"] = "openai"
    doc["model"] = settings.openai_model
    return doc
