from __future__ import annotations

import json
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

from .ai_mapper import ai_map
from .config import MAPPINGS_DIR, ROOT, load_settings
from .db import Db
from .eav_migrate_job import JOB_TEMPLATE
from .mapping_schema import validate_mapping_doc

console = Console()


def _mapping_path(module: str, table: str) -> Path:
    return MAPPINGS_DIR / module / f"{table}.json"


def _load_mapping(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _build_job(settings, mapping: dict, mode: str) -> str:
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


@click.group()
@click.version_option(package_name=None, version="0.1.0")
def main() -> None:
    """KNS EAV migrate — MySQL logical tables → knsteamdev EAV (AI-assisted mapping)."""


@main.command("inspect")
@click.option("--module", default="hrms", show_default=True)
@click.option("--table", required=True, help="Source MySQL table name")
@click.option("--record-type", default=None, help="Optional dest record_type code to inspect fields")
def inspect_cmd(module: str, table: str, record_type: str | None) -> None:
    """Inspect source table + destination record types/fields."""
    settings = load_settings()
    with Db(settings) as db:
        cols = db.mysql_query(f"SHOW COLUMNS FROM `{table}`")
        count = db.mysql_query(f"SELECT COUNT(*) AS c FROM `{table}`")
        sample = db.mysql_query(f"SELECT * FROM `{table}` LIMIT 3")
        rts = db.pg_query(
            "SELECT code, name, seed_group FROM record_type ORDER BY code"
        )
        console.print(f"[bold]Source[/bold] {settings.mysql_database}.{table}  rows={count[0]['c']}")
        t = Table(title="Columns")
        t.add_column("Field"); t.add_column("Type"); t.add_column("Key"); t.add_column("Null")
        for c in cols:
            t.add_row(str(c.get("Field")), str(c.get("Type")), str(c.get("Key")), str(c.get("Null")))
        console.print(t)
        console.print("[bold]Sample rows[/bold]")
        console.print_json(data=sample)

        if record_type:
            fields = db.pg_query(
                """
                SELECT f.catalog_code, f.label, f.data_type, f.ordinal
                FROM field f
                JOIN record_type rt ON rt.id = f.record_type_id
                WHERE rt.code = %s
                ORDER BY f.ordinal, f.catalog_code
                """,
                [record_type],
            )
            # remote path may not support params the same — fallback
            if not fields:
                fields = db.pg_query(
                    f"""
                    SELECT f.catalog_code, f.label, f.data_type, f.ordinal
                    FROM field f
                    JOIN record_type rt ON rt.id = f.record_type_id
                    WHERE rt.code = '{record_type}'
                    ORDER BY f.ordinal, f.catalog_code
                    """
                )
            console.print(f"[bold]Dest fields for record_type={record_type}[/bold]")
            ft = Table()
            ft.add_column("catalog_code"); ft.add_column("label"); ft.add_column("data_type"); ft.add_column("ordinal")
            for f in fields:
                ft.add_row(str(f.get("catalog_code")), str(f.get("label")), str(f.get("data_type")), str(f.get("ordinal")))
            console.print(ft)
        else:
            console.print(f"[bold]Dest record_types[/bold] ({len(rts)}) — pass --record-type to zoom")
            # show likely matches
            needle = table.lower()
            matches = [r for r in rts if needle.split("_")[0] in (r.get("code") or "").lower() or needle.split("_")[0] in (r.get("name") or "").lower()]
            if matches:
                console.print("[cyan]Likely matches:[/cyan]")
                for r in matches[:20]:
                    console.print(f"  {r.get('code'):30} {r.get('name')}")


@main.command("map")
@click.option("--module", default="hrms", show_default=True)
@click.option("--table", required=True)
@click.option("--record-type", default=None, help="Force destination record_type code")
@click.option("--force", is_flag=True, help="Overwrite existing mapping file")
def map_cmd(module: str, table: str, record_type: str | None, force: bool) -> None:
    """AI/heuristic propose a mapping JSON under mappings/<module>/<table>.json."""
    settings = load_settings()
    out = _mapping_path(module, table)
    if out.exists() and not force:
        raise click.ClickException(f"Mapping exists: {out} (use --force to overwrite)")

    with Db(settings) as db:
        cols = db.mysql_query(f"SHOW COLUMNS FROM `{table}`")
        sample = db.mysql_query(f"SELECT * FROM `{table}` LIMIT 3")
        rts = db.pg_query("SELECT code, name, seed_group FROM record_type ORDER BY code")
        # limit field fetch to candidate rts for prompt size
        fields_by_rt: dict[str, list] = {}
        candidate_codes = []
        if record_type:
            candidate_codes = [record_type]
        else:
            stem = table.lower().split("_")[0]
            candidate_codes = [r["code"] for r in rts if stem in (r.get("code") or "").lower() or stem in (r.get("name") or "").lower()][:12]
            if not candidate_codes:
                candidate_codes = [r["code"] for r in rts if any(k in (r.get("code") or "") for k in ("employee", "hr_", "designation", "employment", "attendance"))][:20]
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

    errors = validate_mapping_doc(doc)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    mapper = (doc.get("meta") or {}).get("mapper", "?")
    console.print(f"[green]Wrote[/green] {out}  (mapper={mapper})")
    if errors:
        console.print("[yellow]Validation warnings:[/yellow]")
        for e in errors:
            console.print(f"  - {e}")
    console.print_json(data=doc)


@main.command("validate")
@click.option("--module", default="hrms", show_default=True)
@click.option("--table", required=True)
def validate_cmd(module: str, table: str) -> None:
    """Dry-run mapping against staging DBs (no writes committed)."""
    settings = load_settings()
    path = _mapping_path(module, table)
    if not path.exists():
        raise click.ClickException(f"Missing mapping: {path}. Run: map --table {table}")
    mapping = _load_mapping(path)
    errors = validate_mapping_doc(mapping)
    if errors:
        raise click.ClickException("Invalid mapping:\n- " + "\n- ".join(errors))

    if settings.db_mode != "ssh":
        raise click.ClickException("validate currently supports DB_MODE=ssh (remote job runner)")

    script = _build_job(settings, mapping, "validate")
    with Db(settings) as db:
        out = db.upload_and_run(script)
    # last JSON line
    line = [ln for ln in out.strip().splitlines() if ln.startswith("{")][-1]
    result = json.loads(line)
    console.print_json(data=result)
    if not result.get("ok"):
        raise click.ClickException(result.get("error") or "validate failed")


@main.command("migrate")
@click.option("--module", default="hrms", show_default=True)
@click.option("--table", required=True)
@click.option("--yes", is_flag=True, help="Skip confirmation")
def migrate_cmd(module: str, table: str, yes: bool) -> None:
    """Apply mapping into public EAV tables (data_record/data_value/field)."""
    settings = load_settings()
    path = _mapping_path(module, table)
    if not path.exists():
        raise click.ClickException(f"Missing mapping: {path}")
    mapping = _load_mapping(path)
    errors = validate_mapping_doc(mapping)
    if errors:
        raise click.ClickException("Invalid mapping:\n- " + "\n- ".join(errors))

    rt = mapping["destination"]["record_type"]
    console.print(f"Migrate [bold]{table}[/bold] → record_type [bold]{rt}[/bold]")
    if not yes and not click.confirm("Proceed with write to Postgres staging?"):
        raise click.Abort()

    if settings.db_mode != "ssh":
        raise click.ClickException("migrate currently supports DB_MODE=ssh (remote job runner)")

    script = _build_job(settings, mapping, "migrate")
    with Db(settings) as db:
        out = db.upload_and_run(script)
    line = [ln for ln in out.strip().splitlines() if ln.startswith("{")][-1]
    result = json.loads(line)
    console.print_json(data=result)
    if not result.get("ok"):
        raise click.ClickException(result.get("error") or "migrate failed")
    console.print("[green]Done.[/green] No new SQL tables are created — data lands in existing EAV tables.")


@main.command("list-mappings")
@click.option("--module", default="hrms", show_default=True)
def list_mappings(module: str) -> None:
    """List saved mapping files for a module."""
    d = MAPPINGS_DIR / module
    if not d.exists():
        console.print(f"No mappings in {d}")
        return
    for p in sorted(d.glob("*.json")):
        doc = _load_mapping(p)
        console.print(f"{p.name:40} → {doc.get('destination', {}).get('record_type')}")


if __name__ == "__main__":
    main()