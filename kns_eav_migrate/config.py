from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
MAPPINGS_DIR = ROOT / "mappings"
ENV_PATH = ROOT / ".env"


@dataclass
class Settings:
    ssh_host: str
    ssh_user: str
    ssh_password: str
    mysql_host: str
    mysql_port: int
    mysql_user: str
    mysql_password: str
    mysql_database: str
    pg_host: str
    pg_port: int
    pg_user: str
    pg_password: str
    pg_database: str
    openai_api_key: str
    openai_model: str
    db_mode: str  # ssh | local
    project_name: str = "EAV Migrate"

    @property
    def ai_enabled(self) -> bool:
        return bool(self.openai_api_key.strip())

    def connection_problems(self) -> list[str]:
        """Human-readable config problems (especially for Streamlit Cloud)."""
        problems: list[str] = []
        if self.db_mode == "ssh":
            host = (self.ssh_host or "").strip()
            if not host or host in {"127.0.0.1", "localhost", "::1"}:
                problems.append(
                    "SSH host is missing or set to localhost. On Streamlit Cloud, "
                    "SSH_HOST must be your staging server IP (e.g. 92.204.168.59), "
                    "not 127.0.0.1. Set it under App settings → Secrets."
                )
            if not (self.ssh_password or "").strip() and not (self.ssh_user or "").strip():
                problems.append("SSH user/password are empty.")
            elif not (self.ssh_password or "").strip():
                problems.append("SSH password is empty.")
        if not (self.mysql_database or "").strip():
            problems.append("MYSQL_DATABASE is empty.")
        if not (self.pg_database or "").strip():
            problems.append("PG_DATABASE is empty.")
        if not (self.mysql_user or "").strip() or not (self.mysql_password or "").strip():
            problems.append("MySQL user/password are incomplete.")
        if not (self.pg_user or "").strip() or not (self.pg_password or "").strip():
            problems.append("Postgres user/password are incomplete.")
        return problems


def _quote(value: str) -> str:
    if any(ch in value for ch in ['$', ' ', '#', '"', "'", "\n"]):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


_SECRET_KEYS = (
    "PROJECT_NAME",
    "DB_MODE",
    "SSH_HOST",
    "SSH_USER",
    "SSH_PASSWORD",
    "MYSQL_HOST",
    "MYSQL_PORT",
    "MYSQL_USER",
    "MYSQL_PASSWORD",
    "MYSQL_DATABASE",
    "PG_HOST",
    "PG_PORT",
    "PG_USER",
    "PG_PASSWORD",
    "PG_DATABASE",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
)


def _secret_get(secrets: object, key: str) -> str | None:
    try:
        if key in secrets:  # type: ignore[operator]
            val = secrets[key]  # type: ignore[index]
            if val is None:
                return None
            return str(val)
    except Exception:
        pass
    try:
        val = secrets.get(key)  # type: ignore[attr-defined]
        if val is None:
            return None
        return str(val)
    except Exception:
        return None


def _streamlit_secrets_dict() -> dict[str, str]:
    """Return flat secret key→value from Streamlit (Cloud or secrets.toml)."""
    out: dict[str, str] = {}
    try:
        import streamlit as st

        secrets = st.secrets
    except Exception:
        return out

    # Flat keys
    for key in _SECRET_KEYS:
        val = _secret_get(secrets, key)
        if val is not None and val != "":
            out[key] = val

    # Optional nested tables: [ssh] host=..., [mysql] ..., [postgres] ...
    try:
        ssh = secrets["ssh"]  # type: ignore[index]
        mapping = {
            "host": "SSH_HOST",
            "user": "SSH_USER",
            "password": "SSH_PASSWORD",
        }
        for k, envk in mapping.items():
            val = _secret_get(ssh, k)
            if val:
                out[envk] = val
    except Exception:
        pass
    try:
        mysql = secrets["mysql"]  # type: ignore[index]
        mapping = {
            "host": "MYSQL_HOST",
            "port": "MYSQL_PORT",
            "user": "MYSQL_USER",
            "password": "MYSQL_PASSWORD",
            "database": "MYSQL_DATABASE",
        }
        for k, envk in mapping.items():
            val = _secret_get(mysql, k)
            if val:
                out[envk] = val
    except Exception:
        pass
    try:
        pg = secrets["postgres"]  # type: ignore[index]
        mapping = {
            "host": "PG_HOST",
            "port": "PG_PORT",
            "user": "PG_USER",
            "password": "PG_PASSWORD",
            "database": "PG_DATABASE",
        }
        for k, envk in mapping.items():
            val = _secret_get(pg, k)
            if val:
                out[envk] = val
    except Exception:
        pass
    return out


def load_settings(env_file: Path | None = None, override: bool = True) -> Settings:
    path = env_file or ENV_PATH
    load_dotenv(path, override=override)

    # Streamlit Cloud secrets always win over .env (ephemeral .env can be wrong)
    for key, val in _streamlit_secrets_dict().items():
        os.environ[key] = val

    return Settings(
        ssh_host=os.getenv("SSH_HOST", ""),
        ssh_user=os.getenv("SSH_USER", "root"),
        ssh_password=os.getenv("SSH_PASSWORD", ""),
        mysql_host=os.getenv("MYSQL_HOST", "127.0.0.1"),
        mysql_port=int(os.getenv("MYSQL_PORT", "3306") or "3306"),
        mysql_user=os.getenv("MYSQL_USER", ""),
        mysql_password=os.getenv("MYSQL_PASSWORD", ""),
        mysql_database=os.getenv("MYSQL_DATABASE", ""),
        pg_host=os.getenv("PG_HOST", "127.0.0.1"),
        pg_port=int(os.getenv("PG_PORT", "5432") or "5432"),
        pg_user=os.getenv("PG_USER", ""),
        pg_password=os.getenv("PG_PASSWORD", ""),
        pg_database=os.getenv("PG_DATABASE", ""),
        openai_api_key=os.getenv("OPENAI_API_KEY", ""),
        openai_model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        db_mode=(os.getenv("DB_MODE", "ssh") or "ssh").lower(),
        project_name=os.getenv("PROJECT_NAME", "EAV Migrate") or "EAV Migrate",
    )


def save_settings(settings: Settings, env_file: Path | None = None) -> Path:
    """Persist settings to .env so the tool is configurable without code changes."""
    path = env_file or ENV_PATH
    rows = [
        ("PROJECT_NAME", settings.project_name),
        ("DB_MODE", settings.db_mode),
        ("SSH_HOST", settings.ssh_host),
        ("SSH_USER", settings.ssh_user),
        ("SSH_PASSWORD", settings.ssh_password),
        ("MYSQL_HOST", settings.mysql_host),
        ("MYSQL_PORT", str(settings.mysql_port)),
        ("MYSQL_USER", settings.mysql_user),
        ("MYSQL_PASSWORD", settings.mysql_password),
        ("MYSQL_DATABASE", settings.mysql_database),
        ("PG_HOST", settings.pg_host),
        ("PG_PORT", str(settings.pg_port)),
        ("PG_USER", settings.pg_user),
        ("PG_PASSWORD", settings.pg_password),
        ("PG_DATABASE", settings.pg_database),
        ("OPENAI_API_KEY", settings.openai_api_key),
        ("OPENAI_MODEL", settings.openai_model),
    ]
    lines = [f"{k}={_quote(v)}" for k, v in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    load_dotenv(path, override=True)
    return path


def settings_public_dict(settings: Settings) -> dict:
    d = asdict(settings)
    for secret in ("ssh_password", "mysql_password", "pg_password", "openai_api_key"):
        if d.get(secret):
            d[secret] = "********"
    return d
