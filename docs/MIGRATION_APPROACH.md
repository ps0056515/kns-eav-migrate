# Migration approach

## Goal
Move MySQL ERP data (`kns_erp_live` / staging) into Postgres `knsteamdev` **EAV** tables only:

`record_type` → `field` → `data_record` → `data_value`

Do **not** create new physical SQL tables per ERP entity.

## How we know the module
Modules are defined in `modules/catalog.json`, built from:

- MySQL table-name patterns (`employee_*`, `bd_*`, `acc_*`, …)
- Existing Postgres `record_type` codes

Pick a module in the UI; related **source tables** and **destination record_types** are listed together.

## Recommended sequence (waves)

| Wave | Module | Why this order |
|-----:|--------|----------------|
| 0 | Shared masters | Companies, banks, vendors, geo — referenced everywhere |
| 1 | HRMS + lookups | People/lookups before transactional HR/finance |
| 2 | BD / Projects | Land & projects before civil/sales detail |
| 3 | Sales / CRM | Bookings & leads after project masters |
| 4 | Finance | Payments/expenses after org + project refs |
| 5 | Assets & Admin | Lower coupling |
| 6 | Civil / BOQ | Heavy; needs projects |
| 7 | APF / Compliance / Audit | After core ops |
| 9 | Other | Unassigned leftovers |

## Per-table workflow
1. **Select module** (catalog).
2. **Select source table** ↔ **destination record_type** (suggested pair shown).
3. **Inspect** columns + dest fields.
4. **Map** (AI or heuristic) → review JSON.
5. **Validate** dry-run (counts, skips, preview).
6. **Migrate** into EAV (`legacy_mysql_id` for idempotency).

Within a module, prefer: **lookups → masters → headers → line/action tables**. Skip `*_view` unless needed.

## Dependencies (migrate these first)

The UI shows:

1. **Upstream modules** for the selected module (from `depends_on_modules` in `modules/catalog.json`)
2. **Prerequisite tables** for the selected MySQL table:
   - catalog preferred order inside the module
   - heuristic from `*_id` columns (e.g. `company_id` → `company_master`)
   - optional **AI analysis** if `OPENAI_API_KEY` is set

Click **Analyze dependencies for this pair** after selecting a source table.

Example module graph:

- `masters` → (none)
- `lookups` → masters
- `hrms` → masters, lookups
- `bd` → masters, lookups, projects
- `finance` → masters, lookups, hrms, projects, bd
- `civil` → masters, lookups, projects, bd, finance

## Gaps
If a MySQL table has no good `record_type`, either:

- map into the closest existing type with extra fields, or
- add a new **record_type / fields** inside EAV (still no new SQL tables).
