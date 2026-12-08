# kns-eav-migrate

Small **AI-assisted** CLI to migrate MySQL ERP logical tables into the knsteamdev **EAV** model on Postgres — **without creating new SQL tables**.

```
MySQL table  →  (AI/heuristic map)  →  mapping JSON
                                     →  validate (dry-run)
                                     →  migrate → data_record / data_value / field
```

## Setup

```powershell
cd C:\Users\User\Documents\kns-eav-migrate
python -m pip install -r requirements.txt
copy .env.example .env   # then fill credentials
```

`.env` defaults to `DB_MODE=ssh` because staging MySQL/Postgres listen on localhost on `SSH_HOST`.

Optional: set `OPENAI_API_KEY` for AI mapping. Without it, `map` uses a deterministic heuristic.

## UI (Streamlit)

```powershell
cd C:\Users\User\Documents\kns-eav-migrate
python -m streamlit run app.py
```

Flow: **Setup** → refresh modules → **Migrate** (choose pair → map → validate → migrate).

### Deploy on Streamlit Community Cloud

1. Push this repo to GitHub (private is fine).
2. Open [share.streamlit.io](https://share.streamlit.io) → **New app**.
3. Select the repo, branch `main`, main file `app.py`.
4. Under **Advanced settings → Secrets**, paste values from `.streamlit/secrets.toml.example` (with real passwords).
5. Deploy.

Notes:
- Use `DB_MODE = "ssh"` so Cloud reaches MySQL/Postgres on your staging host.
- Ensure the staging server allows SSH from the public internet.
- Container disk is ephemeral: mappings saved in the UI can reset after app sleep — keep important mapping JSON in git or re-save after wake.

Approach doc: `docs/MIGRATION_APPROACH.md`

## Commands

```powershell
# Inspect source + destination
python -m kns_eav_migrate inspect --module hrms --table designation
python -m kns_eav_migrate inspect --module hrms --table designation --record-type hr_role_designation

# Propose mapping JSON (AI or heuristic)
python -m kns_eav_migrate map --module hrms --table designation --record-type hr_role_designation

# Dry-run
python -m kns_eav_migrate validate --module hrms --table designation

# Apply into EAV (asks for confirmation unless --yes)
python -m kns_eav_migrate migrate --module hrms --table designation --yes

# List saved mappings
python -m kns_eav_migrate list-mappings --module hrms
```

## Safety rules

- Does **not** create new schemas/tables
- Writes only to existing EAV tables: `record_type`, `field`, `field_catalog`, `data_record`, `data_value`
- May **add fields** on a `record_type` when `create_missing_fields: true`
- Idempotent via `attributes.legacy_mysql_id` when enabled
- Skip `*_view` tables in your mapping plan

## HRMS seed mappings

| File | Source | Dest `record_type` |
|------|--------|--------------------|
| `mappings/hrms/designation.json` | `designation` | `hr_role_designation` |
| `mappings/hrms/employment_type.json` | `employment_type` | `hr_employment_type` |
| `mappings/hrms/employee_account.json` | `employee_account` | `employee_creation` *(bank details — review first)* |

**Note:** `kns_erp_live` has no clear employee master table; `employee_account` is payroll/bank info keyed by `employee_id`.

## Mapping JSON shape

```json
{
  "module": "hrms",
  "source": { "table": "designation" },
  "destination": { "record_type": "hr_role_designation" },
  "columns": [
    { "from": "designation_id", "to": "legacy_mysql_id", "data_type": "text", "store": ["data_value", "attributes"] },
    { "from": "designation_name", "to": "name", "data_type": "text", "store": ["data_value", "attributes"] }
  ],
  "options": {
    "skip_if_legacy_exists": true,
    "create_missing_fields": true,
    "legacy_source_prefix": "mysql.designation"
  }
}
```

## Suggested HRMS order

1. `designation` → `hr_role_designation`
2. `employment_type` → `hr_employment_type`
3. Review `employee_account` mapping before migrate
4. Then attendance / checkin / family / PF / ESI with new mappings via `map`
