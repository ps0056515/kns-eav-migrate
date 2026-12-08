from __future__ import annotations

import json
import re
from typing import Any

from .config import Settings
from .mapping_schema import empty_mapping


SYSTEM_PROMPT = """You map MySQL ERP tables into a Postgres EAV model used by knsteamdev.

Destination model:
- record_type (code identifies the entity)
- field (catalog_code + data_type on a record_type)
- data_record (one row per entity instance; attributes JSON for denormalized keys)
- data_value (typed values linked to field_id)

Rules:
- Choose exactly one destination.record_type from the provided candidates when possible.
- Always include legacy_mysql_id from the source primary/id column when present.
- Prefer store: ["data_value","attributes"] for important display fields.
- Skip obvious audit-only noise only if user asked; otherwise map useful business columns.
- data_type hints: text, textarea, number, select, timestamp, boolean.
- Return ONLY valid JSON matching the mapping schema. No markdown.
"""


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")


def heuristic_map(
    module: str,
    source_table: str,
    source_columns: list[dict[str, Any]],
    record_types: list[dict[str, Any]],
    fields_by_rt: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Deterministic fallback mapper when no API key is set."""
    table_n = _norm(source_table)
    # score record types
    best = None
    best_score = -1
    for rt in record_types:
        code = rt.get("code") or ""
        name = rt.get("name") or ""
        score = 0
        cn = _norm(code)
        nn = _norm(name)
        if cn == table_n or nn == table_n:
            score += 100
        if cn in table_n or table_n in cn:
            score += 40
        # domain hints
        hints = {
            "employee": ["employee", "staff"],
            "designation": ["designation", "role"],
            "employment": ["employment"],
            "attendance": ["attendance", "punch", "checkin"],
            "bank": ["bank"],
            "company": ["company"],
            "vendor": ["vendor"],
            "project": ["project", "bd_"],
        }
        for needle, keys in hints.items():
            if any(k in table_n for k in keys) and needle in cn:
                score += 25
        if score > best_score:
            best_score = score
            best = rt

    rt_code = (best or {}).get("code") or table_n
    doc = empty_mapping(module, source_table, rt_code)
    existing_fields = {f.get("catalog_code") for f in fields_by_rt.get(rt_code, [])}

    pk_guess = None
    for c in source_columns:
        name = c.get("Field") or c.get("column_name") or c.get("COLUMN_NAME") or ""
        key = (c.get("Key") or c.get("COLUMN_KEY") or "").upper()
        if key == "PRI":
            pk_guess = name
            break
    if not pk_guess:
        for c in source_columns:
            name = c.get("Field") or c.get("column_name") or c.get("COLUMN_NAME") or ""
            if name.endswith("_id") or name == "id":
                pk_guess = name
                break

    columns = []
    if pk_guess:
        columns.append(
            {
                "from": pk_guess,
                "to": "legacy_mysql_id",
                "data_type": "text",
                "store": ["data_value", "attributes"],
            }
        )

    for c in source_columns:
        name = c.get("Field") or c.get("column_name") or c.get("COLUMN_NAME") or ""
        if not name or name == pk_guess:
            continue
        if name in ("added_by", "updated_by"):
            continue
        col_type = (c.get("Type") or c.get("COLUMN_TYPE") or c.get("data_type") or "text").lower()
        if "int" in col_type or "decimal" in col_type or "double" in col_type or "float" in col_type:
            dtype = "number"
        elif "datetime" in col_type or "timestamp" in col_type or col_type == "date":
            dtype = "timestamp"
        elif "enum" in col_type or "tinyint(1)" in col_type:
            dtype = "select"
        elif "text" in col_type:
            dtype = "textarea"
        else:
            dtype = "text"

        # name-ish fields get attribute promotion
        to = _norm(name)
        # common renames
        rename = {
            "employee_name": "name",
            "bank_name": "name",
            "company_name": "company",
            "designation_name": "name",
            "employment_type_name": "name",
        }
        to = rename.get(name, to)
        store = ["data_value", "attributes"] if to in existing_fields or to in ("name", "company", "status") else ["data_value"]
        if to in ("name", "company", "bank_status", "status"):
            store = ["data_value", "attributes"]
        columns.append({"from": name, "to": to, "data_type": dtype, "store": store})

    doc["columns"] = columns
    doc["meta"] = {
        "mapper": "heuristic",
        "chosen_record_type_score": best_score,
        "available_field_codes": sorted(existing_fields),
    }
    return doc


def ai_map(
    settings: Settings,
    module: str,
    source_table: str,
    source_columns: list[dict[str, Any]],
    sample_rows: list[dict[str, Any]],
    record_types: list[dict[str, Any]],
    fields_by_rt: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    if not settings.ai_enabled:
        return heuristic_map(module, source_table, source_columns, record_types, fields_by_rt)

    from openai import OpenAI

    client = OpenAI(api_key=settings.openai_api_key)
    payload = {
        "module": module,
        "source_table": source_table,
        "source_columns": source_columns,
        "sample_rows": sample_rows[:3],
        "record_type_candidates": record_types,
        "fields_by_record_type": fields_by_rt,
        "output_schema": empty_mapping(module, source_table, "<record_type_code>"),
    }
    resp = client.chat.completions.create(
        model=settings.openai_model,
        temperature=0.1,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "Create a mapping JSON for this source table.\n\n"
                + json.dumps(payload, default=str)[:120000],
            },
        ],
        response_format={"type": "json_object"},
    )
    content = resp.choices[0].message.content or "{}"
    doc = json.loads(content)
    # ensure required envelope
    if "source" not in doc:
        doc["source"] = {"table": source_table}
    if "module" not in doc:
        doc["module"] = module
    if "options" not in doc:
        doc["options"] = empty_mapping(module, source_table)["options"]
    doc.setdefault("meta", {})["mapper"] = "openai"
    doc["meta"]["model"] = settings.openai_model
    return doc