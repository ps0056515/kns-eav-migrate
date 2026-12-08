from __future__ import annotations

from typing import Any, Literal

StoreTarget = Literal["data_value", "attributes"]


def empty_mapping(module: str, source_table: str, record_type: str = "") -> dict[str, Any]:
    return {
        "module": module,
        "source": {"table": source_table},
        "destination": {"record_type": record_type},
        "columns": [],
        "options": {
            "skip_views": True,
            "skip_if_legacy_exists": True,
            "create_missing_fields": True,
            "batch_size": 500,
            "legacy_source_prefix": f"mysql.{source_table}",
        },
    }


def validate_mapping_doc(doc: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not doc.get("module"):
        errors.append("module is required")
    if not doc.get("source", {}).get("table"):
        errors.append("source.table is required")
    if not doc.get("destination", {}).get("record_type"):
        errors.append("destination.record_type is required")
    cols = doc.get("columns")
    if not isinstance(cols, list) or not cols:
        errors.append("columns must be a non-empty list")
    else:
        for i, c in enumerate(cols):
            if not c.get("from"):
                errors.append(f"columns[{i}].from is required")
            if not c.get("to"):
                errors.append(f"columns[{i}].to is required")
            store = c.get("store") or ["data_value", "attributes"]
            if not isinstance(store, list):
                errors.append(f"columns[{i}].store must be a list")
    return errors