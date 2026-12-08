"""Template executed on the DB host for validate/migrate jobs.

Placeholders:
  __MAPPING_JSON__  __MYSQL__  __PG__  __MODE__
"""

JOB_TEMPLATE = r'''#!/usr/bin/env python3
import json, re, uuid
from datetime import datetime, timezone, date
from decimal import Decimal
import pymysql, psycopg2
from psycopg2.extras import Json

MAPPING = json.loads("""__MAPPING_JSON__""")
MYSQL = json.loads("""__MYSQL__""")
PG = json.loads("""__PG__""")
MODE = "__MODE__"  # validate | migrate

def g(row, key):
    if key in row: return row[key]
    lower = {str(k).lower(): v for k,v in row.items()}
    return lower.get(key.lower())

def clean(v):
    if v is None: return None
    if isinstance(v, Decimal): return float(v)
    if isinstance(v, (datetime, date)):
        if getattr(v, "year", 1) == 0: return None
        return v
    s = str(v)
    if s.startswith("0000-00-00"): return None
    return v

def ensure_catalog(pcur, code, label, data_type="text"):
    pcur.execute("SELECT 1 FROM field_catalog WHERE code=%s", (code,))
    if not pcur.fetchone():
        pcur.execute(
            "INSERT INTO field_catalog(code,label,data_type,section,repeatable,required,system) VALUES (%s,%s,%s,'System',false,false,false)",
            (code, label, data_type),
        )

def ensure_field(pcur, record_type_id, catalog_code, label, data_type, ordinal):
    pcur.execute("SELECT id FROM field WHERE record_type_id=%s AND catalog_code=%s", (record_type_id, catalog_code))
    row = pcur.fetchone()
    if row: return str(row[0])
    ensure_catalog(pcur, catalog_code, label or catalog_code, data_type)
    fid = str(uuid.uuid4())
    pcur.execute(
        "INSERT INTO field(id,record_type_id,catalog_code,label,data_type,ordinal,system,value_options,default_value) VALUES (%s,%s,%s,%s,%s,%s,false,%s::jsonb,'')",
        (fid, record_type_id, catalog_code, label or catalog_code, data_type or "text", ordinal, "[]"),
    )
    return fid

def field_map(pcur, record_type_id):
    pcur.execute("SELECT id, catalog_code, data_type FROM field WHERE record_type_id=%s", (record_type_id,))
    return {r[1]: {"id": str(r[0]), "data_type": r[2]} for r in pcur.fetchall()}

def insert_value(pcur, data_record_id, field_meta, value):
    value = clean(value)
    if value is None or value == "":
        return
    vt = vn = vtm = vb = None
    dt = (field_meta.get("data_type") or "text").lower()
    if dt in ("number","numeric","integer","decimal"):
        try: vn = float(value)
        except Exception: vt = str(value)
    elif dt in ("timestamp","datetime","date"):
        if isinstance(value, datetime):
            vtm = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        elif isinstance(value, date):
            vtm = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
        else:
            vt = str(value)
    elif dt in ("boolean","bool"):
        vb = str(value).lower() in ("1","true","yes","active")
    else:
        vt = str(value)
    pcur.execute(
        "INSERT INTO data_value(id,data_record_id,field_id,ordinal,value_text,value_number,value_time,value_bool) VALUES (%s,%s,%s,0,%s,%s,%s,%s)",
        (str(uuid.uuid4()), data_record_id, field_meta["id"], vt, vn, vtm, vb),
    )

def main():
    src_table = MAPPING["source"]["table"]
    rt_code = MAPPING["destination"]["record_type"]
    opts = MAPPING.get("options") or {}
    create_fields = bool(opts.get("create_missing_fields", True))
    skip_existing = bool(opts.get("skip_if_legacy_exists", True))
    legacy_prefix = opts.get("legacy_source_prefix") or f"mysql.{src_table}"

    mconn = pymysql.connect(cursorclass=pymysql.cursors.DictCursor, charset="utf8mb4", **MYSQL)
    pconn = psycopg2.connect(**PG)
    pconn.autocommit = False
    mcur = mconn.cursor(); pcur = pconn.cursor()

    pcur.execute("SELECT id FROM record_type WHERE code=%s", (rt_code,))
    row = pcur.fetchone()
    if not row:
        raise SystemExit(json.dumps({"ok": False, "error": f"record_type not found: {rt_code}"}))
    rt_id = str(row[0])

    # ensure fields
    for i, col in enumerate(MAPPING.get("columns") or []):
        to = col["to"]
        dtype = col.get("data_type") or "text"
        if create_fields:
            ensure_field(pcur, rt_id, to, to.replace("_"," ").title(), dtype, i)
    fmap = field_map(pcur, rt_id)

    mcur.execute(f"SELECT COUNT(*) AS c FROM `{src_table}`")
    source_count = int(g(mcur.fetchone(), "c"))

    mcur.execute(f"SELECT * FROM `{src_table}`")
    rows = mcur.fetchall()

    legacy_col = None
    for col in MAPPING.get("columns") or []:
        if col.get("to") == "legacy_mysql_id":
            legacy_col = col.get("from")
            break

    existing_legacy = set()
    if skip_existing and legacy_col:
        pcur.execute(
            "SELECT attributes->>'legacy_mysql_id' FROM data_record WHERE record_type_id=%s AND attributes ? 'legacy_mysql_id'",
            (rt_id,),
        )
        existing_legacy = {r[0] for r in pcur.fetchall() if r[0]}

    would_insert = 0
    would_skip = 0
    missing_fields = []
    for col in MAPPING.get("columns") or []:
        if col["to"] not in fmap:
            missing_fields.append(col["to"])

    sample_preview = []
    for r in rows:
        legacy_id = str(clean(g(r, legacy_col))) if legacy_col else None
        if skip_existing and legacy_id and legacy_id in existing_legacy:
            would_skip += 1
            continue
        would_insert += 1
        if len(sample_preview) < 3:
            attrs = {"legacy_source": legacy_prefix, "createdAt": datetime.now(timezone.utc).isoformat()}
            if legacy_id:
                attrs["legacy_mysql_id"] = legacy_id
            for col in MAPPING.get("columns") or []:
                val = clean(g(r, col["from"]))
                store = col.get("store") or ["data_value", "attributes"]
                if "attributes" in store and val is not None:
                    key = col["to"]
                    if key == "legacy_mysql_id":
                        attrs[key] = str(val)
                    elif isinstance(val, (datetime, date)):
                        attrs[key] = val.isoformat()
                    else:
                        attrs[key] = val
            sample_preview.append(attrs)

        if MODE != "migrate":
            continue

        rid = str(uuid.uuid4())
        attrs = {
            "legacy_source": legacy_prefix,
            "createdAt": datetime.now(timezone.utc).isoformat(),
        }
        if legacy_id:
            attrs["legacy_mysql_id"] = legacy_id
        for col in MAPPING.get("columns") or []:
            val = clean(g(r, col["from"]))
            store = col.get("store") or ["data_value", "attributes"]
            if "attributes" in store and val is not None:
                key = col["to"]
                if key == "legacy_mysql_id":
                    attrs[key] = str(val)
                elif isinstance(val, (datetime, date)):
                    attrs[key] = val.isoformat()
                else:
                    attrs[key] = val
        pcur.execute(
            "INSERT INTO data_record(id,record_type_id,attributes,history,created_at,updated_at) VALUES (%s,%s,%s,%s::jsonb,now(),now())",
            (rid, rt_id, Json(attrs), "[]"),
        )
        for col in MAPPING.get("columns") or []:
            store = col.get("store") or ["data_value", "attributes"]
            if "data_value" not in store:
                continue
            meta = fmap.get(col["to"])
            if not meta:
                continue
            insert_value(pcur, rid, meta, g(r, col["from"]))
        if legacy_id:
            existing_legacy.add(legacy_id)

    if MODE == "migrate":
        pconn.commit()
    else:
        pconn.rollback()

    result = {
        "ok": True,
        "mode": MODE,
        "source_table": src_table,
        "record_type": rt_code,
        "source_count": source_count,
        "would_insert": would_insert,
        "would_skip": would_skip,
        "missing_fields_before_ensure": missing_fields,
        "sample_preview": sample_preview,
    }
    print(json.dumps(result, default=str))
    mcur.close(); pcur.close(); mconn.close(); pconn.close()

if __name__ == "__main__":
    main()
'''