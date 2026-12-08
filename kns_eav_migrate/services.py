from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .ai_mapper import ai_map
from .config import MAPPINGS_DIR, load_settings
from .db import Db
from .eav_migrate_job import JOB_TEMPLATE
from .mapping_schema import validate_mapping_doc


def mapping_path(module: str, table: str) -> Path:
    return MAPPINGS_DIR / module / f"{table}.json"


def list_mapping_files(module: str) -> list[dict[str, Any]]:
    d = MAPPINGS_DIR / module
    if not d.exists():
        return []
    out = []
    for p in sorted(d.glob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        out.append(
            {
                "file": p.name,
                "table": doc.get("source", {}).get("table"),
                "record_type": doc.get("destination", {}).get("record_type"),
                "path": str(p),
            }
        )
    return out


def load_mapping(module: str, table: str) -> dict[str, Any]:
    path = mapping_path(module, table)
    if not path.exists():
        raise FileNotFoundError(f"Missing mapping: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_mapping(module: str, table: str, doc: dict[str, Any]) -> Path:
    path = mapping_path(module, table)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


def build_job(settings, mapping: dict, mode: str) -> str:
    mysql = {
        "host": settings.mysql_host,
        "port": settings.mysql_port,
        "user": settings.mysql_user,
        "password": settings.mysql_password,
        "database": settings.mysql_database,
    }
    pg = {
        "host": settings.pg_host,
        "port": settings.pg_port,
        "user": settings.pg_user,
        "password": settings.pg_password,
        "dbname": settings.pg_database,
    }
    script = JOB_TEMPLATE
    script = script.replace('json.loads("""__MAPPING_JSON__""")', f"json.loads({json.dumps(mapping)!r})")
    script = script.replace('json.loads("""__MYSQL__""")', f"json.loads({json.dumps(mysql)!r})")
    script = script.replace('json.loads("""__PG__""")', f"json.loads({json.dumps(pg)!r})")
    script = script.replace("__MODE__", mode)
    return script


def inspect_table(table: str, record_type: str | None = None) -> dict[str, Any]:
    settings = load_settings(override=True)
    with Db(settings) as db:
        cols = db.mysql_query(f"SHOW COLUMNS FROM `{table}`")
        count = db.mysql_query(f"SELECT COUNT(*) AS c FROM `{table}`")
        sample = db.mysql_query(f"SELECT * FROM `{table}` LIMIT 5")
        result: dict[str, Any] = {
            "database": settings.mysql_database,
            "table": table,
            "row_count": count[0]["c"],
            "columns": cols,
            "sample": sample,
            "ai_enabled": settings.ai_enabled,
        }
        if record_type:
            fields = db.pg_query(
                f"""
                SELECT f.catalog_code, f.label, f.data_type, f.ordinal
                FROM field f
                JOIN record_type rt ON rt.id = f.record_type_id
                WHERE rt.code = '{record_type}'
                ORDER BY f.ordinal, f.catalog_code
                """
            )
            result["record_type"] = record_type
            result["fields"] = fields
        else:
            rts = db.pg_query("SELECT code, name, seed_group FROM record_type ORDER BY code")
            stem = table.lower().split("_")[0]
            likely = [
                r
                for r in rts
                if stem in (r.get("code") or "").lower() or stem in (r.get("name") or "").lower()
            ][:30]
            result["likely_record_types"] = likely
            result["record_type_count"] = len(rts)
        return result


def list_record_types(query: str = "") -> list[dict[str, Any]]:
    settings = load_settings(override=True)
    with Db(settings) as db:
        rts = db.pg_query("SELECT code, name, seed_group FROM record_type ORDER BY code")
    q = (query or "").strip().lower()
    if not q:
        return rts
    return [
        r
        for r in rts
        if q in (r.get("code") or "").lower() or q in (r.get("name") or "").lower()
    ]


def _score_table_to_record_type(table: str, rt: dict[str, Any]) -> float:
    import re
    from difflib import SequenceMatcher

    def norm(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")

    tn = norm(table)
    cn = norm(rt.get("code") or "")
    nn = norm(rt.get("name") or "")
    if not tn or not cn:
        return 0.0
    score = 0.0
    if tn == cn or tn == nn:
        score = 1.0
    else:
        score = max(
            SequenceMatcher(None, tn, cn).ratio(),
            SequenceMatcher(None, tn, nn).ratio() if nn else 0.0,
        )
        if cn in tn or tn in cn:
            score = max(score, 0.72)
        if nn and (nn in tn or tn in nn):
            score = max(score, 0.68)
        t_toks = set(tn.split("_")) - {"id", "master", "detail", "info"}
        c_toks = set(cn.split("_")) - {"id", "master", "detail", "info"}
        if t_toks and c_toks:
            overlap = len(t_toks & c_toks) / len(t_toks | c_toks)
            score = max(score, overlap)
    return round(min(score, 1.0), 3)


def suggest_destinations_for_table(
    table: str,
    *,
    limit: int = 25,
    use_ai: bool = False,
    module_hint: str = "",
) -> dict[str, Any]:
    """Rank Postgres record types for a MySQL table (heuristic + optional AI)."""
    settings = load_settings(override=True)
    rts = list_record_types()
    ranked = []
    for rt in rts:
        sc = _score_table_to_record_type(table, rt)
        if sc <= 0.15:
            continue
        ranked.append(
            {
                "code": rt.get("code"),
                "name": rt.get("name"),
                "seed_group": rt.get("seed_group"),
                "score": sc,
                "source": "heuristic",
            }
        )
    ranked.sort(key=lambda r: (-r["score"], r.get("code") or ""))
    ranked = ranked[: max(limit, 40)]

    ai_picks: list[dict[str, Any]] = []
    if use_ai and settings.ai_enabled and ranked:
        try:
            from openai import OpenAI

            client = OpenAI(api_key=settings.openai_api_key)
            candidates = [
                {"code": r["code"], "name": r["name"], "score": r["score"]}
                for r in ranked[:40]
            ]
            prompt = {
                "task": "Pick the best Postgres EAV record_type codes for this MySQL table.",
                "module": module_hint,
                "mysql_table": table,
                "candidates": candidates,
                "return": {
                    "suggestions": [
                        {"code": "record_type_code", "reason": "short reason", "confidence": 0.0}
                    ]
                },
            }
            resp = client.chat.completions.create(
                model=settings.openai_model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You map MySQL ERP tables to Postgres EAV record_type codes. "
                            "Return ONLY JSON with key suggestions (max 8). "
                            "Prefer candidates list; only invent a code if none fit."
                        ),
                    },
                    {"role": "user", "content": json.dumps(prompt)},
                ],
                response_format={"type": "json_object"},
                temperature=0.1,
            )
            raw = json.loads(resp.choices[0].message.content or "{}")
            by_code = {r["code"]: r for r in ranked}
            for item in raw.get("suggestions") or []:
                code = (item.get("code") or "").strip()
                if not code:
                    continue
                base = by_code.get(code) or next((r for r in rts if r.get("code") == code), None)
                if not base:
                    continue
                ai_picks.append(
                    {
                        "code": code,
                        "name": base.get("name"),
                        "seed_group": base.get("seed_group"),
                        "score": float(item.get("confidence") or by_code.get(code, {}).get("score") or 0.5),
                        "reason": item.get("reason") or "",
                        "source": "ai",
                    }
                )
        except Exception as e:
            return {
                "table": table,
                "suggestions": ranked[:limit],
                "ai_enabled": True,
                "ai_error": str(e),
                "mapper": "heuristic",
            }

    # AI picks first, then fill with heuristic
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in ai_picks + ranked:
        code = item.get("code")
        if not code or code in seen:
            continue
        seen.add(code)
        out.append(item)
        if len(out) >= limit:
            break

    return {
        "table": table,
        "suggestions": out,
        "ai_enabled": bool(settings.ai_enabled and use_ai),
        "mapper": "ai+heuristic" if ai_picks else "heuristic",
        "candidate_count": len(rts),
    }


def suggest_destinations_for_module(
    module_id: str,
    source_tables: list[str],
    *,
    limit_per_table: int = 3,
    use_ai: bool = False,
) -> dict[str, Any]:
    """Build module-level destination suggestions from each source table."""
    by_table: dict[str, list[dict[str, Any]]] = {}
    union: dict[str, dict[str, Any]] = {}
    for table in source_tables[:40]:
        result = suggest_destinations_for_table(
            table, limit=limit_per_table, use_ai=use_ai, module_hint=module_id
        )
        sug = result.get("suggestions") or []
        by_table[table] = sug
        for s in sug:
            code = s.get("code")
            if not code:
                continue
            prev = union.get(code)
            if not prev or float(s.get("score") or 0) > float(prev.get("score") or 0):
                union[code] = dict(s)
                union[code]["matched_tables"] = sorted(
                    set((prev or {}).get("matched_tables", []) + [table])
                )
            else:
                prev.setdefault("matched_tables", [])
                if table not in prev["matched_tables"]:
                    prev["matched_tables"].append(table)

    module_suggestions = sorted(
        union.values(), key=lambda r: (-float(r.get("score") or 0), r.get("code") or "")
    )
    return {
        "module": module_id,
        "by_table": by_table,
        "module_suggestions": module_suggestions[:40],
        "ai_enabled": use_ai,
    }


def list_source_tables(prefix: str = "") -> list[str]:
    settings = load_settings(override=True)
    with Db(settings) as db:
        rows = db.mysql_query(
            """
            SELECT table_name AS table_name
            FROM information_schema.tables
            WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        )
    names = []
    for r in rows:
        name = r.get("table_name") or r.get("TABLE_NAME") or next(iter(r.values()))
        names.append(str(name))
    p = (prefix or "").strip().lower()
    if p:
        names = [n for n in names if p in n.lower()]
    return names


def propose_mapping(module: str, table: str, record_type: str | None = None) -> dict[str, Any]:
    settings = load_settings(override=True)
    with Db(settings) as db:
        cols = db.mysql_query(f"SHOW COLUMNS FROM `{table}`")
        sample = db.mysql_query(f"SELECT * FROM `{table}` LIMIT 3")
        rts = db.pg_query("SELECT code, name, seed_group FROM record_type ORDER BY code")
        fields_by_rt: dict[str, list] = {}
        if record_type:
            candidate_codes = [record_type]
        else:
            stem = table.lower().split("_")[0]
            candidate_codes = [
                r["code"]
                for r in rts
                if stem in (r.get("code") or "").lower() or stem in (r.get("name") or "").lower()
            ][:12]
            if not candidate_codes:
                candidate_codes = [
                    r["code"]
                    for r in rts
                    if any(k in (r.get("code") or "") for k in ("employee", "hr_", "designation", "employment", "attendance"))
                ][:20]
        for code in candidate_codes:
            fields_by_rt[code] = db.pg_query(
                f"""
                SELECT f.catalog_code, f.label, f.data_type, f.ordinal
                FROM field f JOIN record_type rt ON rt.id=f.record_type_id
                WHERE rt.code = '{code}'
                ORDER BY f.ordinal
                """
            )
        doc = ai_map(
            settings,
            module=module,
            source_table=table,
            source_columns=cols,
            sample_rows=sample,
            record_types=[r for r in rts if r.get("code") in candidate_codes] or rts[:40],
            fields_by_rt=fields_by_rt,
        )
        if record_type:
            doc.setdefault("destination", {})["record_type"] = record_type
    return doc


def run_job(module: str, table: str, mode: str) -> dict[str, Any]:
    settings = load_settings(override=True)
    if settings.db_mode != "ssh":
        raise RuntimeError("UI currently supports DB_MODE=ssh")
    mapping = load_mapping(module, table)
    errors = validate_mapping_doc(mapping)
    if errors:
        raise ValueError("Invalid mapping:\n- " + "\n- ".join(errors))
    script = build_job(settings, mapping, mode)
    with Db(settings) as db:
        out = db.upload_and_run(script)
    line = [ln for ln in out.strip().splitlines() if ln.startswith("{")][-1]
    return json.loads(line)


def rebuild_module_catalog() -> dict[str, Any]:
    """Rebuild modules/catalog.json from the configured source + destination DBs."""
    from .catalog_builder import rebuild_catalog_from_databases

    return rebuild_catalog_from_databases()


def test_connections() -> dict[str, Any]:
    """Quick connectivity checks for configured source/destination."""
    settings = load_settings(override=True)
    result: dict[str, Any] = {
        "db_mode": settings.db_mode,
        "project_name": settings.project_name,
        "ssh": {"ok": False},
        "mysql": {"ok": False},
        "postgres": {"ok": False},
        "openai": {"ok": False, "enabled": settings.ai_enabled},
    }
    try:
        with Db(settings) as db:
            result["ssh"] = {"ok": True, "host": settings.ssh_host if settings.db_mode == "ssh" else "n/a"}
            mysql_rows = db.mysql_query("SELECT DATABASE() AS db, COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = DATABASE() AND table_type='BASE TABLE'")
            result["mysql"] = {
                "ok": True,
                "database": mysql_rows[0].get("db") if mysql_rows else settings.mysql_database,
                "table_count": mysql_rows[0].get("table_count") if mysql_rows else None,
                "host": settings.mysql_host,
            }
            pg_rows = db.pg_query("SELECT current_database() AS db, current_user AS user")
            rt_rows = db.pg_query("SELECT count(*) AS record_types FROM record_type")
            result["postgres"] = {
                "ok": True,
                "database": pg_rows[0].get("db") if pg_rows else settings.pg_database,
                "user": pg_rows[0].get("user") if pg_rows else settings.pg_user,
                "record_types": rt_rows[0].get("record_types") if rt_rows else None,
                "host": settings.pg_host,
            }
    except Exception as e:
        result["error"] = str(e)
        if not result["ssh"]["ok"] and settings.db_mode == "ssh":
            result["ssh"] = {"ok": False, "error": str(e)}
        elif result["ssh"].get("ok") and not result["mysql"]["ok"]:
            result["mysql"] = {"ok": False, "error": str(e)}
        elif not result["postgres"]["ok"]:
            result["postgres"] = {"ok": False, "error": str(e)}

    if settings.ai_enabled:
        try:
            from openai import OpenAI

            client = OpenAI(api_key=settings.openai_api_key)
            r = client.chat.completions.create(
                model=settings.openai_model,
                messages=[{"role": "user", "content": "Reply with OK"}],
                max_tokens=5,
            )
            result["openai"] = {
                "ok": True,
                "enabled": True,
                "model": settings.openai_model,
                "reply": (r.choices[0].message.content or "").strip(),
            }
        except Exception as e:
            result["openai"] = {"ok": False, "enabled": True, "error": str(e)}
    return result