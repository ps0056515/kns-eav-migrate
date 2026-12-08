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


def _apply_streamlit_secrets() -> None:
    """Load Streamlit Cloud / local secrets.toml into process env (does not override existing env)."""
    try:
        import streamlit as st

        secrets = getattr(st, "secrets", None)
        if secrets is None:
            return
        # Accessing st.secrets raises if no secrets file and not on Cloud — ignore
        for key in _SECRET_KEYS:
            try:
                if key in secrets and key not in os.environ:
                    os.environ[key] = str(secrets[key])
                elif key in secrets and not (os.environ.get(key) or "").strip():
                    os.environ[key] = str(secrets[key])
            except Exception:
                continue
    except Exception:
        return


def load_settings(env_file: Path | None = None, override: bool = True) -> Settings:
    path = env_file or ENV_PATH
    load_dotenv(path, override=override)
    _apply_streamlit_secrets()
    # Prefer Streamlit secrets over .env when both exist (Cloud)
    try:
        import streamlit as st

        secrets = getattr(st, "secrets", None)
        if secrets is not None:
            for key in _SECRET_KEYS:
                try:
                    if key in secrets:
                        os.environ[key] = str(secrets[key])
                except Exception:
                    continue
    except Exception:
        pass
    return Settings(
        ssh_host=os.getenv("SSH_HOST", "127.0.0.1"),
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
    # refresh process env
    load_dotenv(path, override=True)
    return path


def settings_public_dict(settings: Settings) -> dict:
    d = asdict(settings)
    for secret in ("ssh_password", "mysql_password", "pg_password", "openai_api_key"):
        if d.get(secret):
            d[secret] = "********"
    return d
