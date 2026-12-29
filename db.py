"""Database connection, per-request project routing, and read-only SQL safety helpers."""

from __future__ import annotations

import contextvars
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterator

import pyodbc
from dotenv import load_dotenv

pyodbc.pooling = True
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

DEFAULT_SERVER = os.getenv("X3_DB_SERVER", "192.168.3.100").strip()
DEFAULT_PORT = os.getenv("X3_DB_PORT", "1433").strip()
DEFAULT_DATABASE = os.getenv("X3_DB_NAME", "x3v12").strip()
DEFAULT_USER = os.getenv("X3_DB_USER", "").strip()
DEFAULT_PASSWORD = os.getenv("X3_DB_PASSWORD", "")
DEFAULT_DRIVER = os.getenv("X3_DB_DRIVER", "ODBC Driver 17 for SQL Server").strip()
DEFAULT_TRUST_CERT = os.getenv("X3_DB_TRUST_CERT", "yes").strip()

DEFAULT_FOLDER = os.getenv("X3_DEFAULT_FOLDER", "SEED").strip().upper()
DICT_FOLDER = os.getenv("X3_DICT_FOLDER", "X3").strip().upper()
DEFAULT_LANG = os.getenv("X3_DEFAULT_LANG", "ENG").strip().upper()
SQL_TIMEOUT = int(os.getenv("X3_SQL_TIMEOUT", "30"))
SQL_MAX_ROWS = int(os.getenv("X3_SQL_MAX_ROWS", "200"))
SQL_HARD_MAX_ROWS = int(os.getenv("X3_SQL_HARD_MAX_ROWS", "1000"))

# Per-request active project ID (set by /mcp/{project_id} middleware or Web API)
ACTIVE_PROJECT_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "active_project_id", default=None
)

_IDENTIFIER_RE = re.compile(r"^[A-Z0-9_]{1,32}$")
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|MERGE|EXEC|EXECUTE|GRANT|REVOKE|DENY|BACKUP|RESTORE|DBCC|SHUTDOWN|KILL|OPENROWSET|OPENDATASOURCE|XP_CMDSHELL|SP_CONFIGURE)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ConnectionConfig:
    server: str = DEFAULT_SERVER
    port: str = DEFAULT_PORT
    database: str = DEFAULT_DATABASE
    user: str = DEFAULT_USER
    password: str = DEFAULT_PASSWORD
    driver: str = DEFAULT_DRIVER
    trust_cert: str = DEFAULT_TRUST_CERT
    folder: str = DEFAULT_FOLDER


def _header_get(headers: Any, key: str) -> str | None:
    if not headers:
        return None
    for k, v in headers.items():
        if k.lower() == key.lower() and v is not None and str(v).strip():
            return str(v).strip()
    return None


def resolve_connection(
    ctx: Any = None,
    *,
    project_id: str | None = None,
    folder: str | None = None,
    db_server: str | None = None,
    db_port: str | None = None,
    db_name: str | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
) -> ConnectionConfig:
    """Resolve DB connection: explicit args -> active project_id -> HTTP headers -> .env."""
    headers = getattr(ctx, "headers", None) if ctx is not None else None
    pid = project_id or ACTIVE_PROJECT_ID.get() or _header_get(headers, "X-X3-Project")

    base = ConnectionConfig()
    if pid:
        from projects_store import get_project_credentials

        proj = get_project_credentials(pid)
        if not proj:
            raise ValueError(f"Unknown project ID: {pid!r}")
        base = ConnectionConfig(
            server=proj["server"],
            port=proj["port"],
            database=proj["database"],
            user=proj["username"],
            password=proj["password"],
            driver=proj.get("driver") or DEFAULT_DRIVER,
            folder=proj["folder"],
        )

    server = (db_server or _header_get(headers, "X-X3-Server") or base.server).strip()
    port = (db_port or _header_get(headers, "X-X3-Port") or base.port).strip()
    database = (db_name or _header_get(headers, "X-X3-Database") or base.database).strip()

    user = db_user if db_user is not None else _header_get(headers, "X-X3-User")
    user = base.user if user is None else user.strip()

    password = db_password if db_password is not None else _header_get(headers, "X-X3-Password")
    if password is None:
        password = base.password

    raw_folder = folder or _header_get(headers, "X-X3-Folder") or base.folder
    resolved_folder = validate_identifier(raw_folder, "folder")

    return ConnectionConfig(
        server=server,
        port=port,
        database=database,
        user=user,
        password=password,
        driver=base.driver,
        folder=resolved_folder,
    )


def build_connection_string(cfg: ConnectionConfig | None = None) -> str:
    c = cfg or ConnectionConfig()
    server_part = f"{c.server},{c.port}" if c.port else c.server
    parts = [
        f"DRIVER={{{c.driver}}}",
        f"SERVER={server_part}",
        f"DATABASE={c.database}",
        f"TrustServerCertificate={c.trust_cert}",
    ]
    if c.user:
        parts.append(f"UID={c.user}")
        parts.append(f"PWD={c.password}")
    else:
        parts.append("Trusted_Connection=yes")
    return ";".join(parts)


@contextmanager
def get_connection(cfg: ConnectionConfig | None = None) -> Iterator[pyodbc.Connection]:
    conn = pyodbc.connect(build_connection_string(cfg), timeout=SQL_TIMEOUT, autocommit=True)
    conn.timeout = SQL_TIMEOUT
    try:
        cursor = conn.cursor()
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;")
        cursor.close()
        yield conn
    finally:
        conn.close()


def validate_identifier(name: str, label: str = "identifier") -> str:
    cleaned = name.strip().upper()
    if not _IDENTIFIER_RE.match(cleaned):
        raise ValueError(f"Invalid {label}: {name!r}. Expected alphanumeric/underscore only.")
    return cleaned


def strip_sql_comments(sql: str) -> str:
    no_block = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    no_line = re.sub(r"--[^\r\n]*", " ", no_block)
    return no_line.strip()


def validate_readonly_sql(sql: str) -> str:
    cleaned = sql.strip()
    if not cleaned:
        raise ValueError("SQL query cannot be empty.")

    stripped = strip_sql_comments(cleaned)
    if ";" in stripped.rstrip(";"):
        raise ValueError("Multiple SQL statements are not allowed.")
    stripped_no_semi = stripped.rstrip(";").strip()

    upper_start = stripped_no_semi.lstrip("(").upper()
    if not (upper_start.startswith("SELECT") or upper_start.startswith("WITH")):
        raise ValueError("Only read-only SELECT or WITH ... SELECT queries are allowed.")

    match = _FORBIDDEN_SQL_RE.search(stripped_no_semi)
    if match:
        raise ValueError(f"Forbidden SQL keyword detected: {match.group(1).upper()}")

    if re.search(r"\bSELECT\b[\s\S]*?\bINTO\b\s+[A-Z0-9_#\.]+", stripped_no_semi, re.IGNORECASE):
        raise ValueError("SELECT ... INTO is not allowed in read-only mode.")

    return cleaned.rstrip(";").strip()


def serialize_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, (datetime, date)):
        iso = val.isoformat()
        if iso.startswith("1753-01-01"):
            return None
        return iso
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, bytes):
        return val.hex()
    return val
