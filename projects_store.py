"""Encrypted SQLite store for user/project-specific Sage X3 MCP connections."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DB_PATH = BASE_DIR / "projects.db"

load_dotenv(ENV_PATH)


def _get_fernet() -> Fernet:
    key = os.getenv("X3_MASTER_KEY", "").strip()
    if not key:
        key = Fernet.generate_key().decode("ascii")
        # Persist generated master key to .env so encrypted passwords survive restarts
        existing = ENV_PATH.read_text(encoding="utf-8") if ENV_PATH.exists() else ""
        sep = "\n" if existing and not existing.endswith("\n") else ""
        ENV_PATH.write_text(f"{existing}{sep}X3_MASTER_KEY={key}\n", encoding="utf-8")
        os.environ["X3_MASTER_KEY"] = key
    return Fernet(key.encode("ascii"))


def encrypt_secret(plain: str) -> str:
    if not plain:
        return ""
    return _get_fernet().encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_secret(token: str) -> str:
    if not token:
        return ""
    try:
        return _get_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        return ""


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                server TEXT NOT NULL,
                port TEXT NOT NULL DEFAULT '1433',
                database TEXT NOT NULL,
                folder TEXT NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                password_enc TEXT NOT NULL DEFAULT '',
                driver TEXT NOT NULL DEFAULT 'ODBC Driver 17 for SQL Server',
                created_at TEXT NOT NULL,
                last_status TEXT NOT NULL DEFAULT 'untested',
                table_count INTEGER NOT NULL DEFAULT 0,
                conn_type TEXT NOT NULL DEFAULT 'sql',
                syracuse_url TEXT NOT NULL DEFAULT '',
                pool_alias TEXT NOT NULL DEFAULT '',
                verify_ssl INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        # Safe migrations for existing projects.db
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
        for col_sql in (
            "ALTER TABLE projects ADD COLUMN conn_type TEXT NOT NULL DEFAULT 'sql'",
            "ALTER TABLE projects ADD COLUMN syracuse_url TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE projects ADD COLUMN pool_alias TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE projects ADD COLUMN verify_ssl INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE projects ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT ''",
        ):
            col_name = col_sql.split()[5]
            if col_name not in existing_cols:
                conn.execute(col_sql)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_threads (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                folder TEXT NOT NULL,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        ct_cols = {r[1] for r in conn.execute("PRAGMA table_info(chat_threads)").fetchall()}
        if "owner_user_id" not in ct_cols:
            conn.execute("ALTER TABLE chat_threads ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                tools_json TEXT NOT NULL DEFAULT '[]',
                table_json TEXT NOT NULL DEFAULT 'null',
                created_at TEXT NOT NULL,
                FOREIGN KEY(thread_id) REFERENCES chat_threads(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                password_hash TEXT NOT NULL DEFAULT '',
                auth_provider TEXT NOT NULL DEFAULT 'local',
                google_sub TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'user',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_mcp_permissions (
                user_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                can_chat INTEGER NOT NULL DEFAULT 1,
                can_sql INTEGER NOT NULL DEFAULT 0,
                can_4gl INTEGER NOT NULL DEFAULT 0,
                can_mcp INTEGER NOT NULL DEFAULT 1,
                granted_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, project_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_api_keys (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT 'MCP Token',
                key_prefix TEXT NOT NULL,
                key_hash TEXT UNIQUE NOT NULL,
                created_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1,
                expires_at TEXT NOT NULL DEFAULT '',
                can_chat INTEGER NOT NULL DEFAULT 1,
                can_sql INTEGER NOT NULL DEFAULT 1,
                can_4gl INTEGER NOT NULL DEFAULT 1,
                can_mcp INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        ak_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_api_keys)").fetchall()}
        for col_sql in (
            "ALTER TABLE user_api_keys ADD COLUMN expires_at TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE user_api_keys ADD COLUMN can_chat INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE user_api_keys ADD COLUMN can_sql INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE user_api_keys ADD COLUMN can_4gl INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE user_api_keys ADD COLUMN can_mcp INTEGER NOT NULL DEFAULT 1",
        ):
            col_name = col_sql.split()[5]
            if col_name not in ak_cols:
                conn.execute(col_sql)
        # Seed default project from .env ONLY once (never re-create after user deletes it)
        seeded_row = conn.execute("SELECT value FROM meta WHERE key = 'seeded_default'").fetchone()
        count = conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
        default_srv = os.getenv("X3_DB_SERVER", "").strip()
        if not seeded_row:
            if count == 0 and default_srv:
                conn.execute(
                    """
                    INSERT INTO projects (
                        id, name, server, port, database, folder, username, password_enc, driver, created_at, last_status, table_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "x3_default_100",
                        "Default Sage X3 (192.168.3.100)",
                        default_srv,
                        os.getenv("X3_DB_PORT", "1433").strip(),
                        os.getenv("X3_DB_NAME", "x3v12").strip(),
                        os.getenv("X3_DEFAULT_FOLDER", "SEED").strip().upper(),
                        os.getenv("X3_DB_USER", "").strip(),
                        encrypt_secret(os.getenv("X3_DB_PASSWORD", "")),
                        os.getenv("X3_DB_DRIVER", "ODBC Driver 17 for SQL Server").strip(),
                        datetime.now(timezone.utc).isoformat(),
                        "seeded",
                        0,
                    ),
                )
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seeded_default', '1')")
        conn.commit()


def create_project(
    *,
    name: str,
    server: str,
    port: str,
    database: str,
    folder: str,
    username: str,
    password: str,
    last_status: str = "connected",
    table_count: int = 0,
    conn_type: str = "sql",
    syracuse_url: str = "",
    pool_alias: str = "",
    verify_ssl: bool = True,
    owner_user_id: str = "",
) -> dict[str, Any]:
    init_db()
    project_id = f"x3_{secrets.token_hex(6)}"
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO projects (
                id, name, server, port, database, folder, username, password_enc, created_at,
                last_status, table_count, conn_type, syracuse_url, pool_alias, verify_ssl, owner_user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id,
                name.strip(),
                server.strip(),
                (port or "1433").strip(),
                database.strip(),
                folder.strip().upper(),
                username.strip(),
                encrypt_secret(password),
                now,
                last_status,
                table_count,
                conn_type,
                syracuse_url.strip().rstrip("/"),
                pool_alias.strip(),
                1 if verify_ssl else 0,
                owner_user_id,
            ),
        )
        conn.commit()
    return get_project_public(project_id)  # type: ignore[return-value]


def list_projects_public() -> list[dict[str, Any]]:
    init_db()
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT id, name, server, port, database, folder, username,
                   CASE WHEN password_enc != '' THEN 1 ELSE 0 END AS has_password,
                   created_at, last_status, table_count,
                   conn_type, syracuse_url, pool_alias, verify_ssl, owner_user_id
            FROM projects
            ORDER BY created_at DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def get_project_public(project_id: str) -> dict[str, Any] | None:
    init_db()
    with _conn() as conn:
        row = conn.execute(
            """
            SELECT id, name, server, port, database, folder, username,
                   CASE WHEN password_enc != '' THEN 1 ELSE 0 END AS has_password,
                   created_at, last_status, table_count,
                   conn_type, syracuse_url, pool_alias, verify_ssl, owner_user_id
            FROM projects WHERE id = ?
            """,
            (project_id,),
        ).fetchone()
    return dict(row) if row else None


def get_project_credentials(project_id: str) -> dict[str, Any] | None:
    init_db()
    with _conn() as conn:
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        return None
    data = dict(row)
    data["password"] = decrypt_secret(data.pop("password_enc", ""))
    return data


def update_project_status(project_id: str, status: str, table_count: int) -> None:
    init_db()
    with _conn() as conn:
        conn.execute(
            "UPDATE projects SET last_status = ?, table_count = ? WHERE id = ?",
            (status, table_count, project_id),
        )
        conn.commit()


def update_project(
    project_id: str,
    *,
    name: str,
    server: str,
    port: str,
    database: str,
    folder: str,
    username: str,
    password: str | None = None,
    last_status: str = "connected",
    table_count: int = 0,
    conn_type: str = "sql",
    syracuse_url: str = "",
    pool_alias: str = "",
    verify_ssl: bool = True,
) -> dict[str, Any] | None:
    init_db()
    with _conn() as conn:
        existing = conn.execute("SELECT password_enc FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not existing:
            return None
        pwd_enc = encrypt_secret(password) if (password is not None and password != "") else existing["password_enc"]
        conn.execute(
            """
            UPDATE projects
               SET name = ?, server = ?, port = ?, database = ?, folder = ?,
                   username = ?, password_enc = ?, last_status = ?, table_count = ?,
                   conn_type = ?, syracuse_url = ?, pool_alias = ?, verify_ssl = ?
             WHERE id = ?
            """,
            (
                name.strip(),
                server.strip(),
                (port or "1433").strip(),
                database.strip(),
                folder.strip().upper(),
                username.strip(),
                pwd_enc,
                last_status,
                table_count,
                conn_type,
                syracuse_url.strip().rstrip("/"),
                pool_alias.strip(),
                1 if verify_ssl else 0,
                project_id,
            ),
        )
        conn.commit()
    return get_project_public(project_id)


def delete_project(project_id: str) -> bool:
    init_db()
    with _conn() as conn:
        cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.commit()
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Persistent Chat Threads & Messages
# ---------------------------------------------------------------------------

def create_chat_thread(project_id: str, folder: str, title: str, owner_user_id: str = "") -> dict[str, Any]:
    init_db()
    thread_id = f"chat_{secrets.token_hex(6)}"
    now = datetime.now(timezone.utc).isoformat()
    clean_title = (title.strip()[:60] + ("…" if len(title.strip()) > 60 else "")) or "New Chat"
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO chat_threads (id, project_id, folder, title, created_at, updated_at, owner_user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (thread_id, project_id, folder.upper(), clean_title, now, now, owner_user_id),
        )
        conn.commit()
    return {"id": thread_id, "project_id": project_id, "folder": folder.upper(), "title": clean_title, "updated_at": now, "owner_user_id": owner_user_id}


def list_chat_threads(project_id: str | None = None, owner_user_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    init_db()
    clauses: list[str] = []
    params: list[Any] = []
    if project_id:
        clauses.append("project_id = ?")
        params.append(project_id)
    if owner_user_id is not None:
        clauses.append("owner_user_id = ?")
        params.append(owner_user_id)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    with _conn() as conn:
        rows = conn.execute(
            f"""
            SELECT id, project_id, folder, title, created_at, updated_at, owner_user_id
            FROM chat_threads {where_sql}
            ORDER BY updated_at DESC LIMIT ?
            """,
            tuple(params),
        ).fetchall()
    return [dict(r) for r in rows]


def append_chat_message(
    thread_id: str,
    role: str,
    content: str,
    tools_json: str = "[]",
    table_json: str = "null",
) -> None:
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO chat_messages (thread_id, role, content, tools_json, table_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (thread_id, role, content, tools_json, table_json, now),
        )
        conn.execute("UPDATE chat_threads SET updated_at = ? WHERE id = ?", (now, thread_id))
        conn.commit()


def get_chat_thread_with_messages(thread_id: str) -> dict[str, Any] | None:
    import json

    init_db()
    with _conn() as conn:
        thread = conn.execute(
            "SELECT id, project_id, folder, title, created_at, updated_at FROM chat_threads WHERE id = ?",
            (thread_id,),
        ).fetchone()
        if not thread:
            return None
        msgs = conn.execute(
            """
            SELECT role, content, tools_json, table_json, created_at
            FROM chat_messages WHERE thread_id = ? ORDER BY id ASC
            """,
            (thread_id,),
        ).fetchall()
    parsed = []
    for m in msgs:
        parsed.append(
            {
                "role": m["role"],
                "content": m["content"],
                "tools": json.loads(m["tools_json"] or "[]"),
                "table_data": json.loads(m["table_json"] or "null"),
                "created_at": m["created_at"],
            }
        )
    out = dict(thread)
    out["messages"] = parsed
    return out


def delete_chat_thread(thread_id: str) -> bool:
    init_db()
    with _conn() as conn:
        conn.execute("DELETE FROM chat_messages WHERE thread_id = ?", (thread_id,))
        cur = conn.execute("DELETE FROM chat_threads WHERE id = ?", (thread_id,))
        conn.commit()
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Users, Sessions & Per-Project MCP Permissions
# ---------------------------------------------------------------------------

def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"{salt}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    if not stored or "$" not in stored:
        return False
    salt, expected_hex = stored.split("$", 1)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return hmac.compare_digest(dk.hex(), expected_hex)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def count_users() -> int:
    init_db()
    with _conn() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def _public_user_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "email": row["email"],
        "name": row["name"],
        "auth_provider": row["auth_provider"],
        "role": row["role"],
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"],
    }


def create_user(
    *,
    email: str,
    name: str,
    password: str = "",
    auth_provider: str = "local",
    google_sub: str = "",
) -> dict[str, Any]:
    init_db()
    clean_email = email.strip().lower()
    if not clean_email or "@" not in clean_email:
        raise ValueError("Valid email address is required.")
    clean_name = name.strip() or clean_email.split("@")[0]
    if auth_provider == "local" and len(password) < 6:
        raise ValueError("Password must be at least 6 characters.")
    user_id = f"usr_{secrets.token_hex(6)}"
    now = datetime.now(timezone.utc).isoformat()
    pwd_hash = _hash_password(password) if password else ""
    with _conn() as conn:
        existing = conn.execute("SELECT id FROM users WHERE email = ?", (clean_email,)).fetchone()
        if existing:
            raise ValueError("An account with this email already exists.")
        total = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        # Solo-workspace mode: every new account is admin of its own isolated workspace
        role = "owner" if total == 0 else "admin"
        conn.execute(
            """
            INSERT INTO users (id, email, name, password_hash, auth_provider, google_sub, role, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (user_id, clean_email, clean_name, pwd_hash, auth_provider, google_sub, role, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _public_user_row(row)


def authenticate_user(email: str, password: str) -> dict[str, Any] | None:
    init_db()
    clean_email = (email or "").strip().lower()
    with _conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (clean_email,)).fetchone()
    if not row:
        return None
    if not bool(row["is_active"]):
        raise ValueError("This account has been deactivated by an administrator.")
    if row["auth_provider"] == "google" and not row["password_hash"]:
        raise ValueError("This account uses Google Sign-In. Click 'Continue with Google'.")
    if not _verify_password(password, row["password_hash"]):
        return None
    return _public_user_row(row)


def upsert_google_user(email: str, name: str, google_sub: str) -> dict[str, Any]:
    init_db()
    clean_email = email.strip().lower()
    with _conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (clean_email,)).fetchone()
        if row:
            if not bool(row["is_active"]):
                raise ValueError("This account has been deactivated by an administrator.")
            if not row["google_sub"] and google_sub:
                conn.execute("UPDATE users SET google_sub = ? WHERE id = ?", (google_sub, row["id"]))
                conn.commit()
                row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return _public_user_row(row)
    return create_user(email=clean_email, name=name, auth_provider="google", google_sub=google_sub)


def create_session(user_id: str, days: int = 14) -> str:
    init_db()
    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=days)
    with _conn() as conn:
        conn.execute(
            "INSERT INTO user_sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (_hash_token(raw_token), user_id, now.isoformat(), expires.isoformat()),
        )
        conn.commit()
    return raw_token


def get_user_by_session(raw_token: str | None) -> dict[str, Any] | None:
    if not raw_token:
        return None
    init_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with _conn() as conn:
        row = conn.execute(
            """
            SELECT u.*, s.expires_at
            FROM user_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (_hash_token(raw_token),),
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] < now_iso or not bool(row["is_active"]):
            conn.execute("DELETE FROM user_sessions WHERE token_hash = ?", (_hash_token(raw_token),))
            conn.commit()
            return None
    return _public_user_row(row)


def delete_session(raw_token: str | None) -> None:
    if not raw_token:
        return
    init_db()
    with _conn() as conn:
        conn.execute("DELETE FROM user_sessions WHERE token_hash = ?", (_hash_token(raw_token),))
        conn.commit()


def list_users_with_permissions() -> list[dict[str, Any]]:
    init_db()
    with _conn() as conn:
        u_rows = conn.execute("SELECT * FROM users ORDER BY created_at ASC").fetchall()
        p_rows = conn.execute("SELECT * FROM user_mcp_permissions").fetchall()
    perm_map: dict[str, list[dict[str, Any]]] = {}
    for p in p_rows:
        perm_map.setdefault(p["user_id"], []).append({
            "project_id": p["project_id"],
            "can_chat": bool(p["can_chat"]),
            "can_sql": bool(p["can_sql"]),
            "can_4gl": bool(p["can_4gl"]),
            "can_mcp": bool(p["can_mcp"]),
            "granted_by": p["granted_by"],
        })
    out = []
    for u in u_rows:
        item = _public_user_row(u)
        item["permissions"] = perm_map.get(u["id"], [])
        out.append(item)
    return out


def get_user_permissions(user_id: str) -> dict[str, dict[str, bool]]:
    init_db()
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM user_mcp_permissions WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    return {
        r["project_id"]: {
            "can_chat": bool(r["can_chat"]),
            "can_sql": bool(r["can_sql"]),
            "can_4gl": bool(r["can_4gl"]),
            "can_mcp": bool(r["can_mcp"]),
        }
        for r in rows
    }


def set_user_permission(
    *,
    user_id: str,
    project_id: str,
    can_chat: bool,
    can_sql: bool,
    can_4gl: bool,
    can_mcp: bool,
    granted_by: str,
) -> None:
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as conn:
        if not (can_chat or can_sql or can_4gl or can_mcp):
            conn.execute(
                "DELETE FROM user_mcp_permissions WHERE user_id = ? AND project_id = ?",
                (user_id, project_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO user_mcp_permissions (user_id, project_id, can_chat, can_sql, can_4gl, can_mcp, granted_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, project_id) DO UPDATE SET
                    can_chat = excluded.can_chat,
                    can_sql = excluded.can_sql,
                    can_4gl = excluded.can_4gl,
                    can_mcp = excluded.can_mcp,
                    granted_by = excluded.granted_by
                """,
                (user_id, project_id, int(can_chat), int(can_sql), int(can_4gl), int(can_mcp), granted_by, now),
            )
        conn.commit()


def update_user_status_role(user_id: str, *, role: str | None = None, is_active: bool | None = None) -> dict[str, Any] | None:
    init_db()
    with _conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            return None
        if row["role"] == "owner" and ((role and role != "owner") or is_active is False):
            raise ValueError("The owner account cannot be demoted or deactivated.")
        new_role = role if role in ("admin", "user", "owner") else row["role"]
        new_active = int(is_active) if is_active is not None else row["is_active"]
        conn.execute(
            "UPDATE users SET role = ?, is_active = ? WHERE id = ?",
            (new_role, new_active, user_id),
        )
        if not new_active:
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        conn.commit()
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _public_user_row(updated)


def delete_user(user_id: str) -> bool:
    init_db()
    with _conn() as conn:
        row = conn.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            return False
        if row["role"] == "owner":
            raise ValueError("The owner account cannot be deleted.")
        conn.execute("DELETE FROM user_mcp_permissions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM user_api_keys WHERE user_id = ?", (user_id,))
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Per-User API Keys / Personal MCP Tokens
# ---------------------------------------------------------------------------

def create_user_api_key(
    user_id: str,
    label: str = "MCP Token",
    *,
    can_chat: bool = True,
    can_sql: bool = True,
    can_4gl: bool = True,
    can_mcp: bool = True,
    expires_days: int | None = None,
) -> dict[str, Any]:
    """Create a revocable personal token with per-key permissions & optional expiry (raw token returned ONCE)."""
    init_db()
    key_id = f"key_{secrets.token_hex(6)}"
    raw_key = f"x3_{secrets.token_urlsafe(24)}"
    prefix = raw_key[:11] + "…"
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    expires_at = ""
    if expires_days is not None and int(expires_days) > 0:
        expires_at = (now_dt + timedelta(days=int(expires_days))).isoformat()
    clean_label = (label or "MCP Token").strip()[:60]
    with _conn() as conn:
        user_exists = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user_exists:
            raise ValueError("User not found.")
        conn.execute(
            """
            INSERT INTO user_api_keys (
                id, user_id, label, key_prefix, key_hash, created_at, is_active,
                expires_at, can_chat, can_sql, can_4gl, can_mcp
            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (
                key_id, user_id, clean_label, prefix, _hash_token(raw_key), now,
                expires_at, int(can_chat), int(can_sql), int(can_4gl), int(can_mcp),
            ),
        )
        conn.commit()
    return {
        "id": key_id,
        "user_id": user_id,
        "label": clean_label,
        "key_prefix": prefix,
        "api_key": raw_key,
        "created_at": now,
        "expires_at": expires_at,
        "can_chat": bool(can_chat),
        "can_sql": bool(can_sql),
        "can_4gl": bool(can_4gl),
        "can_mcp": bool(can_mcp),
    }


def list_user_api_keys(user_id: str | None = None) -> list[dict[str, Any]]:
    init_db()
    with _conn() as conn:
        if user_id:
            rows = conn.execute(
                """
                SELECT id, user_id, label, key_prefix, created_at, last_used_at, is_active,
                       expires_at, can_chat, can_sql, can_4gl, can_mcp
                FROM user_api_keys WHERE user_id = ? AND is_active = 1
                ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, user_id, label, key_prefix, created_at, last_used_at, is_active,
                       expires_at, can_chat, can_sql, can_4gl, can_mcp
                FROM user_api_keys WHERE is_active = 1
                ORDER BY created_at DESC
                """
            ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["can_chat"] = bool(d.get("can_chat", 1))
        d["can_sql"] = bool(d.get("can_sql", 1))
        d["can_4gl"] = bool(d.get("can_4gl", 1))
        d["can_mcp"] = bool(d.get("can_mcp", 1))
        out.append(d)
    return out


def revoke_user_api_key(key_id: str) -> bool:
    init_db()
    with _conn() as conn:
        cur = conn.execute("DELETE FROM user_api_keys WHERE id = ?", (key_id,))
        conn.commit()
        return cur.rowcount > 0


def get_user_by_api_key(raw_key: str | None) -> dict[str, Any] | None:
    if not raw_key or not raw_key.startswith("x3_"):
        return None
    init_db()
    key_hash = _hash_token(raw_key.strip())
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as conn:
        row = conn.execute(
            """
            SELECT u.*, k.id AS api_key_id, k.expires_at AS key_expires_at,
                   k.can_chat AS k_chat, k.can_sql AS k_sql, k.can_4gl AS k_4gl, k.can_mcp AS k_mcp
            FROM user_api_keys k
            JOIN users u ON u.id = k.user_id
            WHERE k.key_hash = ? AND k.is_active = 1
            """,
            (key_hash,),
        ).fetchone()
        if not row or not bool(row["is_active"]):
            return None
        if row["key_expires_at"] and row["key_expires_at"] < now:
            return None  # Expired token
        conn.execute("UPDATE user_api_keys SET last_used_at = ? WHERE id = ?", (now, row["api_key_id"]))
        conn.commit()
    user = _public_user_row(row)
    user["api_key_perms"] = {
        "can_chat": bool(row["k_chat"]),
        "can_sql": bool(row["k_sql"]),
        "can_4gl": bool(row["k_4gl"]),
        "can_mcp": bool(row["k_mcp"]),
    }
    return user


def has_project_permission(user: dict[str, Any] | None, project_id: str, perm_key: str) -> bool:
    """Enforce per-key permissions first (if authenticated by API key), then ownership/role/explicit grants."""
    if not user:
        return True
    key_perms = user.get("api_key_perms")
    if isinstance(key_perms, dict) and not key_perms.get(perm_key, False):
        return False
    if user.get("role") in ("owner", "admin"):
        return True
    proj = get_project_public(project_id)
    if proj and proj.get("owner_user_id") and proj["owner_user_id"] == user["id"]:
        return True
    perms = get_user_permissions(user["id"])
    return bool((perms.get(project_id) or {}).get(perm_key, False))
