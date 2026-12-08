from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterator

import paramiko
import pymysql
import psycopg2
from psycopg2.extras import RealDictCursor

from .config import Settings


class RemoteRunner:
    """Execute SQL on remote host via SSH (DBs bound to localhost)."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: paramiko.SSHClient | None = None

    def connect(self) -> None:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            self.settings.ssh_host,
            username=self.settings.ssh_user,
            password=self.settings.ssh_password,
            timeout=30,
            allow_agent=False,
            look_for_keys=False,
        )
        self._client = client

    def close(self) -> None:
        if self._client:
            self._client.close()
            self._client = None

    def _exec(self, cmd: str, timeout: int = 300) -> str:
        assert self._client is not None
        stdin, stdout, stderr = self._client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode(errors="replace")
        err = stderr.read().decode(errors="replace")
        code = stdout.channel.recv_exit_status()
        if code != 0 and not out.strip():
            raise RuntimeError(f"Remote command failed ({code}): {err or cmd}")
        return out

    def mysql_json(self, sql: str) -> Any:
        s = self.settings
        # Use python on remote for reliable JSON results
        script = f"""
import json, pymysql
conn = pymysql.connect(host={s.mysql_host!r}, port={s.mysql_port}, user={s.mysql_user!r},
    password={s.mysql_password!r}, database={s.mysql_database!r}, charset='utf8mb4',
    cursorclass=pymysql.cursors.DictCursor)
cur = conn.cursor()
cur.execute({sql!r})
rows = cur.fetchall()
# datetime/decimal safe
def conv(o):
    import datetime, decimal
    if isinstance(o, (datetime.datetime, datetime.date)): return o.isoformat()
    if isinstance(o, decimal.Decimal): return float(o)
    if isinstance(o, bytes): return o.decode('utf-8', 'replace')
    return o
print(json.dumps(rows, default=conv))
cur.close(); conn.close()
"""
        return json.loads(self._run_python(script))

    def pg_json(self, sql: str, params: list | None = None) -> Any:
        s = self.settings
        script = f"""
import json, psycopg2
from psycopg2.extras import RealDictCursor
conn = psycopg2.connect(host={s.pg_host!r}, port={s.pg_port}, user={s.pg_user!r},
    password={s.pg_password!r}, dbname={s.pg_database!r})
cur = conn.cursor(cursor_factory=RealDictCursor)
cur.execute({sql!r}, {params!r})
try:
    rows = cur.fetchall()
except psycopg2.ProgrammingError:
    rows = []
def conv(o):
    import datetime, decimal, uuid
    if isinstance(o, (datetime.datetime, datetime.date)): return o.isoformat()
    if isinstance(o, decimal.Decimal): return float(o)
    if isinstance(o, uuid.UUID): return str(o)
    return o
print(json.dumps(rows, default=conv))
cur.close(); conn.close()
"""
        return json.loads(self._run_python(script))

    def _run_python(self, script: str) -> str:
        assert self._client is not None
        sftp = self._client.open_sftp()
        path = "/tmp/kns_eav_tool_query.py"
        with sftp.file(path, "w") as f:
            f.write(script)
        sftp.close()
        return self._exec(f"python3 {path}")


@contextmanager
def mysql_local(settings: Settings) -> Iterator[Any]:
    conn = pymysql.connect(
        host=settings.mysql_host,
        port=settings.mysql_port,
        user=settings.mysql_user,
        password=settings.mysql_password,
        database=settings.mysql_database,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def pg_local(settings: Settings) -> Iterator[Any]:
    conn = psycopg2.connect(
        host=settings.pg_host,
        port=settings.pg_port,
        user=settings.pg_user,
        password=settings.pg_password,
        dbname=settings.pg_database,
    )
    try:
        yield conn
    finally:
        conn.close()


class Db:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.remote: RemoteRunner | None = None

    def __enter__(self) -> "Db":
        if self.settings.db_mode == "ssh":
            self.remote = RemoteRunner(self.settings)
            self.remote.connect()
        return self

    def __exit__(self, *args) -> None:
        if self.remote:
            self.remote.close()

    def mysql_query(self, sql: str) -> list[dict]:
        if self.remote:
            return self.remote.mysql_json(sql)
        with mysql_local(self.settings) as conn:
            cur = conn.cursor()
            cur.execute(sql)
            rows = cur.fetchall()
            cur.close()
            return list(rows)

    def pg_query(self, sql: str, params: list | None = None) -> list[dict]:
        if self.remote:
            return self.remote.pg_json(sql, params)
        with pg_local(self.settings) as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(sql, params)
            try:
                rows = cur.fetchall()
            except psycopg2.ProgrammingError:
                rows = []
            cur.close()
            return [dict(r) for r in rows]

    def upload_and_run(self, local_script: str, remote_path: str = "/tmp/kns_eav_migrate_job.py") -> str:
        """Upload a Python job and run it on the SSH host (for migrate/validate writes)."""
        if not self.remote:
            raise RuntimeError("upload_and_run requires DB_MODE=ssh")
        assert self.remote._client is not None
        sftp = self.remote._client.open_sftp()
        with sftp.file(remote_path, "w") as f:
            f.write(local_script)
        sftp.close()
        return self.remote._exec(f"python3 {remote_path}", timeout=1800)