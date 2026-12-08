"""EAV Migrate UI — simple MySQL → Postgres EAV helper."""

from __future__ import annotations

import json

import streamlit as st

from kns_eav_migrate.catalog_builder import catalog_matches_settings
from kns_eav_migrate.config import MAPPINGS_DIR, Settings, load_settings, save_settings
from kns_eav_migrate.dependencies import analyze_dependencies
from kns_eav_migrate.mapping_schema import validate_mapping_doc
from kns_eav_migrate import modules as modcat
from kns_eav_migrate import services

modcat.reload_catalog()

st.set_page_config(page_title="EAV Migrate", page_icon="🧩", layout="wide")

settings = load_settings(override=True)


def _mapping_exists(module_id: str, table: str) -> bool:
    return (MAPPINGS_DIR / module_id / f"{table}.json").exists()


def _status_label(status: str) -> str:
    return {
        "done": "Done",
        "partial": "Partly done",
        "in_progress": "In progress",
        "pending": "Not started",
    }.get(status or "", status or "Not started")


def _pair_key(module_id: str, table: str, record_type: str) -> str:
    return f"{module_id}::{table}::{record_type}"


def _clear_validate_gate() -> None:
    st.session_state.pop("validate_ok_pair", None)
    st.session_state.pop("last_validate", None)
    st.session_state["migrate_confirm"] = False


def _validate_gate_ok(module_id: str, table: str, record_type: str) -> bool:
    return st.session_state.get("validate_ok_pair") == _pair_key(module_id, table, record_type)


def _ensure_defaults(modules: list[dict]) -> None:
    ids = [m["id"] for m in modules]
    if "module_id" not in st.session_state or st.session_state.module_id not in ids:
        st.session_state.module_id = ids[0] if ids else ""
    mod = modcat.get_module(st.session_state.module_id) or {}
    srcs = mod.get("source_tables") or []
    if "table" not in st.session_state or (srcs and st.session_state.table not in srcs):
        st.session_state.table = srcs[0] if srcs else ""
    if "record_type" not in st.session_state:
        dests = mod.get("destination_record_types") or []
        st.session_state.record_type = dests[0]["code"] if dests else ""


st.title(settings.project_name or "EAV Migrate")
st.caption("Move data from MySQL into Postgres EAV — one table at a time.")

_conn_problems = settings.connection_problems()
if _conn_problems:
    st.error(
        "**Connection settings are incomplete for this environment.**\n\n"
        + "\n".join(f"- {p}" for p in _conn_problems)
        + "\n\nOn Streamlit Cloud: open the app menu (⋮) → **Settings** → **Secrets**, "
        "paste the TOML below, **Save**, then reboot the app.\n\n"
        "Important: `SSH_HOST` must be your **server IP** (e.g. `92.204.168.59`). "
        "`MYSQL_HOST` / `PG_HOST` stay `127.0.0.1` when using SSH mode."
    )

tab_setup, tab_migrate = st.tabs(["1. Setup", "2. Migrate"])

# ---------------------------------------------------------------------------
# SETUP
# ---------------------------------------------------------------------------
with tab_setup:
    st.subheader("Databases")
    st.write(
        "On **Streamlit Cloud**, prefer **App Secrets** (⋮ → Settings → Secrets). "
        "The form below is mainly for local use."
    )
    with st.expander("Streamlit Cloud secrets template", expanded=bool(_conn_problems)):
        st.code(
            '''PROJECT_NAME = "EAV Migrate"
DB_MODE = "ssh"

SSH_HOST = "92.204.168.59"
SSH_USER = "root"
SSH_PASSWORD = "your-ssh-password"

MYSQL_HOST = "127.0.0.1"
MYSQL_PORT = "3306"
MYSQL_USER = "kns_mysql_stg"
MYSQL_PASSWORD = "your-mysql-password"
MYSQL_DATABASE = "kns_erp_mysql_staging"

PG_HOST = "127.0.0.1"
PG_PORT = "5432"
PG_USER = "kns_pg_stg"
PG_PASSWORD = "your-pg-password"
PG_DATABASE = "kns_erp_pg_staging"

OPENAI_API_KEY = ""
OPENAI_MODEL = "gpt-4o-mini"''',
            language="toml",
        )

    with st.form("config_form"):
        project_name = st.text_input("Project name", value=settings.project_name)
        db_mode = st.selectbox(
            "Connection mode",
            options=["ssh", "local"],
            index=0 if settings.db_mode != "local" else 1,
            help="ssh = databases on a remote server. local = reachable from this PC.",
        )

        with st.expander("SSH (only if mode = ssh)", expanded=(settings.db_mode == "ssh")):
            c1, c2, c3 = st.columns(3)
            ssh_host = c1.text_input("Host", value=settings.ssh_host)
            ssh_user = c2.text_input("User", value=settings.ssh_user)
            ssh_password = c3.text_input("Password", value=settings.ssh_password, type="password")

        st.markdown("**Source — MySQL**")
        c1, c2, c3 = st.columns(3)
        mysql_host = c1.text_input("MySQL host", value=settings.mysql_host)
        mysql_port = c2.number_input("Port", min_value=1, max_value=65535, value=int(settings.mysql_port), key="mysql_port")
        mysql_database = c3.text_input("Database name", value=settings.mysql_database, key="mysql_db")
        c1, c2 = st.columns(2)
        mysql_user = c1.text_input("MySQL user", value=settings.mysql_user)
        mysql_password = c2.text_input("MySQL password", value=settings.mysql_password, type="password")

        st.markdown("**Destination — Postgres**")
        c1, c2, c3 = st.columns(3)
        pg_host = c1.text_input("Postgres host", value=settings.pg_host)
        pg_port = c2.number_input("Port", min_value=1, max_value=65535, value=int(settings.pg_port), key="pg_port")
        pg_database = c3.text_input("Database name", value=settings.pg_database, key="pg_db")
        c1, c2 = st.columns(2)
        pg_user = c1.text_input("Postgres user", value=settings.pg_user)
        pg_password = c2.text_input("Postgres password", value=settings.pg_password, type="password")

        with st.expander("AI (optional — better destination suggestions)", expanded=False):
            c1, c2 = st.columns(2)
            openai_api_key = c1.text_input("OpenAI API key", value=settings.openai_api_key, type="password")
            openai_model = c2.text_input("Model", value=settings.openai_model)

        saved = st.form_submit_button("Save setup", type="primary")

    if saved:
        new_settings = Settings(
            project_name=project_name.strip() or "EAV Migrate",
            db_mode=db_mode,
            ssh_host=ssh_host.strip(),
            ssh_user=ssh_user.strip(),
            ssh_password=ssh_password,
            mysql_host=mysql_host.strip(),
            mysql_port=int(mysql_port),
            mysql_user=mysql_user.strip(),
            mysql_password=mysql_password,
            mysql_database=mysql_database.strip(),
            pg_host=pg_host.strip(),
            pg_port=int(pg_port),
            pg_user=pg_user.strip(),
            pg_password=pg_password,
            pg_database=pg_database.strip(),
            openai_api_key=openai_api_key.strip(),
            openai_model=(openai_model.strip() or "gpt-4o-mini"),
        )
        save_settings(new_settings)
        st.session_state.pop("conn_test", None)
        st.success("Setup saved.")
        st.rerun()

    c1, c2 = st.columns(2)
    with c1:
        if st.button("Test connections", key="btn_test_conn"):
            with st.spinner("Testing…"):
                try:
                    st.session_state["conn_test"] = services.test_connections()
                except Exception as e:
                    st.error(str(e))
        conn = st.session_state.get("conn_test")
        if conn:
            bits = []
            bits.append("SSH OK" if conn.get("ssh", {}).get("ok") else "SSH fail")
            bits.append("MySQL OK" if conn.get("mysql", {}).get("ok") else "MySQL fail")
            bits.append("Postgres OK" if conn.get("postgres", {}).get("ok") else "Postgres fail")
            oi = conn.get("openai", {})
            if oi.get("enabled"):
                bits.append("AI OK" if oi.get("ok") else "AI fail")
            st.write(" · ".join(bits))

    with c2:
        st.write("After saving, refresh the module list from these databases.")
        if st.button("Refresh modules from databases", type="primary", key="btn_rebuild_catalog"):
            with st.spinner("Reading tables and building module list…"):
                try:
                    cat = services.rebuild_module_catalog()
                    meta = cat.get("meta") or {}
                    st.success(
                        f"Ready — {meta.get('module_count', 0)} modules "
                        f"({meta.get('mysql_table_count', 0)} MySQL tables, "
                        f"{meta.get('postgres_record_type_count', 0)} Postgres types)."
                    )
                    st.rerun()
                except Exception as e:
                    st.error(str(e))

    meta = modcat.catalog_meta()
    if meta:
        st.caption(
            f"Modules last refreshed for `{meta.get('mysql_database')}` → "
            f"`{meta.get('pg_database')}`"
        )
    elif not catalog_matches_settings(settings):
        st.info("Click **Refresh modules from databases** before migrating.")

# ---------------------------------------------------------------------------
# MIGRATE
# ---------------------------------------------------------------------------
with tab_migrate:
    settings = load_settings(override=True)
    problems = settings.connection_problems()
    if problems:
        st.error(
            "Fix connection settings in **1. Setup** / Streamlit **Secrets** before migrating.\n\n"
            + "\n".join(f"- {p}" for p in problems)
        )
        st.stop()

    modules = modcat.list_modules()
    _ensure_defaults(modules)

    if not modules:
        st.warning("No modules yet. Go to **1. Setup** and click **Refresh modules from databases**.")
        st.stop()

    if not catalog_matches_settings(settings):
        st.warning("Module list doesn’t match the databases in Setup. Refresh modules there first.")
        if st.button("Refresh modules now", key="btn_rebuild_migrate"):
            with st.spinner("Refreshing…"):
                try:
                    services.rebuild_module_catalog()
                    st.rerun()
                except Exception as e:
                    st.error(str(e))

    st.markdown(
        f"Working on **`{settings.mysql_database}`** → **`{settings.pg_database}`**"
        + (f" via SSH `{settings.ssh_host}`" if settings.db_mode == "ssh" else "")
    )

    step_pick, step_map, step_run = st.tabs(
        ["A. Choose what to migrate", "B. Create mapping", "C. Validate & migrate"]
    )

    # -------- A. Choose --------
    with step_pick:
        st.markdown("### 1. Choose a module")
        st.caption("Start with lower wave numbers first.")

        with st.expander("See all modules", expanded=False):
            st.dataframe(
                [
                    {
                        "Order": m.get("wave"),
                        "Name": m.get("name"),
                        "Status": _status_label(m.get("status")),
                        "MySQL tables": m.get("source_table_count", 0),
                        "Postgres types": len(m.get("destination_record_types") or []),
                        "Do first": ", ".join(m.get("depends_on_module_names") or []) or "—",
                    }
                    for m in modules
                ],
                width="stretch",
                hide_index=True,
                height=280,
            )

        ids = [m["id"] for m in modules]
        labels = {
            m["id"]: (
                f"{m.get('name')}  ·  id `{m['id']}`  ·  "
                f"{m.get('source_table_count', 0)} tables"
            )
            for m in modules
        }
        idx = ids.index(st.session_state.module_id) if st.session_state.module_id in ids else 0
        module_id = st.selectbox(
            "Module",
            options=ids,
            index=idx,
            format_func=lambda i: labels.get(i, i),
            key="module_select",
        )

        if module_id != st.session_state.module_id:
            old = st.session_state.module_id
            st.session_state.module_id = module_id
            mod_tmp = modcat.get_module(module_id) or {}
            srcs = list(mod_tmp.get("source_tables") or [])
            dests = list(mod_tmp.get("destination_record_types") or [])
            st.session_state.table = srcs[0] if srcs else ""
            st.session_state.record_type = dests[0]["code"] if dests else ""
            # Drop widget state so the next module does not reuse the previous table list
            for k in list(st.session_state.keys()):
                if k.startswith("table_select_") or k.startswith("table_filter_") or k.startswith("dest_select_"):
                    del st.session_state[k]
            st.session_state.pop("dest_suggestions", None)
            st.session_state.pop("inspect", None)
            st.session_state.pop("deps", None)
            st.session_state.pop("table_select", None)
            st.session_state.pop("table_filter", None)
            st.session_state.pop("dest_select", None)
            _clear_validate_gate()
            st.rerun()

        mod = modcat.get_module(module_id) or {}
        src_tables = list(mod.get("source_tables") or [])
        dest_rts = list(mod.get("destination_record_types") or [])

        st.caption(
            f"Active module: **{mod.get('name')}** (`{module_id}`) — "
            f"**{len(src_tables)}** MySQL tables, "
            f"**{len(dest_rts)}** linked Postgres types"
        )

        if mod.get("depends_on_module_names"):
            st.info(
                "Migrate these modules first: "
                + ", ".join(mod["depends_on_module_names"])
            )

        st.markdown("### 2. Choose a MySQL table")
        st.caption("This list is only tables belonging to the module above — it changes when you change the module.")
        if not src_tables:
            st.warning("This module has no MySQL tables. Pick another module, or refresh modules in Setup.")
            table = ""
            st.session_state.table = ""
        else:
            # key includes module_id so Streamlit cannot keep another module's selection
            filter_key = f"table_filter_{module_id}"
            select_key = f"table_select_{module_id}"
            q = st.text_input("Filter tables", placeholder="Optional search…", key=filter_key)
            options = [t for t in src_tables if not q or q.lower() in t.lower()]
            if not options:
                st.warning("No tables match that filter. Clear the search.")
                table = ""
            else:
                current = st.session_state.get("table")
                if current not in options:
                    current = options[0]
                    st.session_state.table = current
                if select_key not in st.session_state or st.session_state.get(select_key) not in options:
                    st.session_state[select_key] = current
                table = st.selectbox(
                    f"MySQL tables in `{module_id}` ({len(src_tables)} total)",
                    options=options,
                    key=select_key,
                )
                if table != st.session_state.table:
                    st.session_state.table = table
                    st.session_state.pop("dest_suggestions", None)
                    st.session_state.pop("inspect", None)
                    _clear_validate_gate()
                mapped = "yes" if _mapping_exists(module_id, table) else "not yet"
                st.caption(f"Selected `{table}` · mapping saved: **{mapped}**")
                with st.expander(f"All {len(src_tables)} tables in this module", expanded=False):
                    st.write(", ".join(f"`{t}`" for t in src_tables))

        st.markdown("### 3. Choose where it goes in Postgres")
        st.caption("Pick the EAV record type that should receive this table’s rows.")

        # Build destination choices: module list + suggestions for selected table
        dest_map: dict[str, dict] = {}
        for d in dest_rts:
            code = d.get("code")
            if code:
                dest_map[code] = {
                    "code": code,
                    "name": d.get("name") or code,
                    "score": 1.0,
                    "via": "module",
                }

        table = st.session_state.get("table") or ""
        if table:
            cached = st.session_state.get("dest_suggestions")
            if not cached or cached.get("table") != table:
                try:
                    st.session_state["dest_suggestions"] = services.suggest_destinations_for_table(
                        table, limit=20, use_ai=False, module_hint=module_id
                    )
                except Exception as e:
                    st.session_state["dest_suggestions"] = {"table": table, "suggestions": [], "error": str(e)}

            for s in (st.session_state.get("dest_suggestions") or {}).get("suggestions") or []:
                code = s.get("code")
                if not code:
                    continue
                prev = dest_map.get(code)
                if not prev or float(s.get("score") or 0) > float(prev.get("score") or 0):
                    dest_map[code] = {
                        "code": code,
                        "name": s.get("name") or code,
                        "score": float(s.get("score") or 0),
                        "via": s.get("source") or "match",
                        "reason": s.get("reason") or "",
                    }

        c1, c2 = st.columns([1, 1])
        with c1:
            find_ai = st.button(
                "Find best match with AI",
                type="primary",
                disabled=not table or not settings.ai_enabled,
                key="btn_ai_dest",
                help="Needs an OpenAI key in Setup",
            )
        with c2:
            if not settings.ai_enabled:
                st.caption("Add an OpenAI key in Setup to enable AI matching.")
            else:
                st.caption("AI re-ranks destinations for the selected MySQL table.")

        if find_ai and table:
            with st.spinner("Asking AI for the best Postgres record type…"):
                try:
                    st.session_state["dest_suggestions"] = services.suggest_destinations_for_table(
                        table, limit=20, use_ai=True, module_hint=module_id
                    )
                    # refresh dest_map from new suggestions
                    for s in (st.session_state.get("dest_suggestions") or {}).get("suggestions") or []:
                        code = s.get("code")
                        if not code:
                            continue
                        dest_map[code] = {
                            "code": code,
                            "name": s.get("name") or code,
                            "score": float(s.get("score") or 0),
                            "via": s.get("source") or "ai",
                            "reason": s.get("reason") or "",
                        }
                    top = (st.session_state.get("dest_suggestions") or {}).get("suggestions") or []
                    if top:
                        st.session_state.record_type = top[0]["code"]
                        st.success(f"Best match: **{top[0]['code']}** — {top[0].get('name')}")
                except Exception as e:
                    st.error(str(e))

        ranked = sorted(dest_map.values(), key=lambda d: (-float(d.get("score") or 0), d.get("code") or ""))
        if not ranked:
            st.warning("No destinations found. Try AI match, or refresh modules in Setup.")
            record_type = ""
        else:
            codes = [d["code"] for d in ranked]
            label_fn = {
                d["code"]: f"{d['name']}  ({d['code']})"
                + (f"  · score {d['score']:.2f}" if d.get("via") != "module" else "")
                for d in ranked
            }
            dest_key = f"dest_select_{module_id}"
            if st.session_state.record_type not in codes:
                st.session_state.record_type = codes[0]
            if dest_key not in st.session_state or st.session_state.get(dest_key) not in codes:
                st.session_state[dest_key] = st.session_state.record_type
            record_type = st.selectbox(
                "Postgres record type",
                options=codes,
                format_func=lambda c: label_fn.get(c, c),
                key=dest_key,
            )
            if record_type != st.session_state.get("record_type"):
                _clear_validate_gate()
            st.session_state.record_type = record_type

            # Show top 5 simply
            st.markdown("**Suggested matches**")
            st.dataframe(
                [
                    {"Record type": d["code"], "Name": d["name"], "Score": d.get("score"), "How": d.get("via")}
                    for d in ranked[:5]
                ],
                width="stretch",
                hide_index=True,
            )

        table = st.session_state.get("table") or ""
        record_type = st.session_state.get("record_type") or ""

        st.success(
            f"**Selected:** `{table or '—'}`  →  `{record_type or '—'}`"
            if table
            else "Select a MySQL table above."
        )

        with st.expander("Check dependencies (optional)", expanded=False):
            if st.button("Analyze what must be migrated first", key="btn_deps", disabled=not table):
                with st.spinner("Checking…"):
                    try:
                        st.session_state["deps"] = analyze_dependencies(
                            module_id, table=table, use_ai=settings.ai_enabled
                        )
                    except Exception as e:
                        st.error(str(e))
            deps = st.session_state.get("deps")
            if deps and deps.get("table") == table:
                st.write(deps.get("summary") or "")
                prereq = deps.get("prerequisite_tables") or []
                if prereq:
                    st.dataframe(
                        [
                            {
                                "Table": p.get("table"),
                                "Why": p.get("reason"),
                            }
                            for p in prereq
                        ],
                        width="stretch",
                        hide_index=True,
                    )
                else:
                    st.write("No strong table prerequisites found.")

    # Shared selection for later tabs
    module_id = st.session_state.module_id
    table = st.session_state.get("table") or ""
    record_type = st.session_state.get("record_type") or ""
    mod = modcat.get_module(module_id) or {}

    # -------- B. Mapping --------
    with step_map:
        st.markdown(f"### Mapping for `{table or '—'}` → `{record_type or '—'}`")
        if not table:
            st.info("Go to **A. Choose what to migrate** and pick a table first.")
        else:
            st.write(
                "This mapping says which MySQL columns become which Postgres EAV fields. "
                "Generate it, glance at it, then save."
            )
            c1, c2, c3 = st.columns(3)
            with c1:
                gen = st.button("1. Auto-generate", type="primary", key="btn_map")
            with c2:
                load = st.button("Load saved", key="btn_load_map")
            with c3:
                save = st.button("2. Save mapping", key="btn_save_map")

            if gen:
                with st.spinner("Building mapping…"):
                    try:
                        doc = services.propose_mapping(module_id, table, record_type or None)
                        st.session_state["mapping_text"] = json.dumps(doc, indent=2)
                        if doc.get("destination", {}).get("record_type"):
                            st.session_state.record_type = doc["destination"]["record_type"]
                        st.success("Mapping generated. Review below, then save.")
                    except Exception as e:
                        st.error(str(e))

            if load:
                try:
                    doc = services.load_mapping(module_id, table)
                    st.session_state["mapping_text"] = json.dumps(doc, indent=2)
                    st.success("Loaded saved mapping.")
                except Exception as e:
                    st.error(str(e))

            if st.button("Preview source columns", key="btn_inspect", disabled=not table):
                with st.spinner("Reading table…"):
                    try:
                        st.session_state["inspect"] = services.inspect_table(table, record_type or None)
                    except Exception as e:
                        st.error(str(e))

            data = st.session_state.get("inspect")
            if data and data.get("table") == table:
                c1, c2 = st.columns(2)
                with c1:
                    st.markdown(f"**MySQL** `{table}` — {data.get('row_count')} rows")
                    st.dataframe(data.get("columns") or [], width="stretch", height=220)
                with c2:
                    if data.get("fields") is not None:
                        st.markdown(f"**Postgres** `{data.get('record_type')}` fields")
                        st.dataframe(data.get("fields") or [], width="stretch", height=220)

            mapping_text = st.text_area(
                "Mapping (advanced — edit only if needed)",
                value=st.session_state.get("mapping_text", ""),
                height=320,
                key="mapping_editor",
            )
            st.session_state["mapping_text"] = mapping_text

            if save:
                try:
                    if not mapping_text.strip():
                        raise ValueError("Generate or load a mapping first.")
                    doc = json.loads(mapping_text)
                    errs = validate_mapping_doc(doc)
                    path = services.save_mapping(
                        module_id, doc.get("source", {}).get("table") or table, doc
                    )
                    _clear_validate_gate()
                    if errs:
                        st.warning("Saved with warnings: " + "; ".join(errs))
                    else:
                        st.success("Saved. Next: open **C. Validate & migrate** and run Validate.")
                        st.caption(str(path))
                except Exception as e:
                    st.error(str(e))

    # -------- C. Run --------
    with step_run:
        st.markdown(f"### Run migration for `{table or '—'}` → `{record_type or '—'}`")
        if not table or not record_type:
            st.info("Finish **A** (choose table + destination) and **B** (save mapping) first.")
        elif not _mapping_exists(module_id, table):
            st.warning("No saved mapping for this table yet. Go to **B. Create mapping** and save one.")
        else:
            validated = _validate_gate_ok(module_id, table, record_type)
            last = st.session_state.get("last_validate") or {}

            st.write("**Step 1 — Validate** (required before migrate)")
            st.caption("Dry run only. Migrate stays locked until Validate succeeds for this exact pair.")
            if st.button("Validate", type="primary", key="btn_validate"):
                with st.spinner("Validating…"):
                    try:
                        if st.session_state.get("mapping_text"):
                            try:
                                doc = json.loads(st.session_state["mapping_text"])
                                services.save_mapping(
                                    module_id,
                                    doc.get("source", {}).get("table") or table,
                                    doc,
                                )
                            except Exception:
                                pass
                        result = services.run_job(module_id, table, "validate")
                        st.session_state["last_validate"] = result
                        if result.get("ok"):
                            st.session_state["validate_ok_pair"] = _pair_key(
                                module_id, table, record_type
                            )
                            st.session_state["migrate_confirm"] = False
                            st.success(
                                f"Validate passed — would insert **{result.get('would_insert')}**, "
                                f"skip **{result.get('would_skip')}** "
                                f"(source has {result.get('source_count')} rows). "
                                "Migrate is now unlocked."
                            )
                        else:
                            _clear_validate_gate()
                            st.error(result.get("error") or "Validate failed — migrate stays locked.")
                        with st.expander("Details"):
                            st.json(result)
                        st.rerun()
                    except Exception as e:
                        _clear_validate_gate()
                        st.error(str(e))

            if validated:
                st.success(
                    f"Validate OK for this pair"
                    + (
                        f" (insert {last.get('would_insert')}, skip {last.get('would_skip')})"
                        if last.get("ok")
                        else ""
                    )
                )
            else:
                st.warning("Migrate is locked. Click **Validate** first (and it must succeed).")

            st.write("**Step 2 — Migrate** (writes into Postgres)")
            confirm = st.checkbox(
                f"I understand this will write `{table}` into `{record_type}`",
                key="migrate_confirm",
                disabled=not validated,
            )
            migrate_enabled = bool(validated and confirm)
            if st.button(
                "Migrate now",
                type="primary",
                disabled=not migrate_enabled,
                key="btn_migrate",
            ):
                # Hard gate — never migrate without a fresh successful validate for this pair
                if not _validate_gate_ok(module_id, table, record_type):
                    st.error("Migrate blocked: run Validate successfully for this pair first.")
                else:
                    with st.spinner("Migrating…"):
                        try:
                            if st.session_state.get("mapping_text"):
                                try:
                                    doc = json.loads(st.session_state["mapping_text"])
                                    services.save_mapping(
                                        module_id,
                                        doc.get("source", {}).get("table") or table,
                                        doc,
                                    )
                                except Exception:
                                    pass
                            result = services.run_job(module_id, table, "migrate")
                            if result.get("ok"):
                                _clear_validate_gate()
                                st.success(
                                    f"Done — inserted {result.get('would_insert')}, "
                                    f"skipped {result.get('would_skip')}."
                                )
                                st.info("Validate again before the next migrate.")
                            else:
                                st.error(result.get("error") or "Migrate failed")
                            with st.expander("Details"):
                                st.json(result)
                        except Exception as e:
                            st.error(str(e))

        with st.expander("Saved mappings for this module"):
            try:
                rows = services.list_mapping_files(module_id)
                if rows:
                    st.dataframe(rows, width="stretch", hide_index=True)
                else:
                    st.write("None yet.")
            except Exception as e:
                st.error(str(e))
