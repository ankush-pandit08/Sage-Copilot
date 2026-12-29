"""Sage X3 Copilot Web Portal + Multi-Project MCP Hub."""

from __future__ import annotations

import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel

import projects_store
import server as x3_mcp
import syracuse_client
from db import ACTIVE_PROJECT_ID, ConnectionConfig, get_connection, validate_identifier

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)

_allowed_hosts = ["127.0.0.1:*", "localhost:*", "192.168.3.138:*"]
_extra_hosts = [h.strip() for h in os.getenv("X3_ALLOWED_HOSTS", "").split(",") if h.strip()]
_allowed_hosts.extend(_extra_hosts)

_transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=os.getenv("X3_DNS_REBINDING_PROTECTION", "true").lower() == "true",
    allowed_hosts=_allowed_hosts,
)

mcp_http_app = x3_mcp.mcp.streamable_http_app(transport_security=_transport_security)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    projects_store.init_db()
    async with mcp_http_app.router.lifespan_context(mcp_http_app):
        yield


app = FastAPI(title="Sage X3 Copilot Hub", lifespan=lifespan)


class ProjectCreateRequest(BaseModel):
    name: str
    conn_type: str = "sql"  # "sql" or "syracuse"
    server: str = ""
    port: str = "1433"
    database: str = ""
    folder: str = "SEED"
    username: str = ""
    password: str = ""
    syracuse_url: str = ""
    pool_alias: str = ""
    verify_ssl: bool = True


class SyracuseQueryRequest(BaseModel):
    public_name: str
    list_size: int = 25
    object_keys: list[dict[str, str]] = []


class SyracuseReadRequest(BaseModel):
    public_name: str
    object_keys: list[dict[str, str]] = []


class SyracuseSaveRequest(BaseModel):
    public_name: str
    object_xml: str


class SyracuseRunRequest(BaseModel):
    public_name: str = "ZCOPILOT_Q"
    input_xml: str = ""
    table: str | None = None
    fields: str | None = None
    where: str = ""
    order_by: str = ""
    max_rows: int = 50


class SqlRunRequest(BaseModel):
    sql: str
    folder: str | None = None
    max_rows: int = 200


class FourGLSaveRequest(BaseModel):
    filename: str
    content: str


class ChatRequest(BaseModel):
    project_id: str
    folder: str | None = None
    chat_id: str | None = None
    message: str
    history: list[dict[str, str]] = []
    provider: str = ""
    base_url: str = ""
    model: str = ""
    api_key: str = ""


# ---------------------------------------------------------------------------
# Auth (Email/Password + Google Sign-In) & User Management APIs
# ---------------------------------------------------------------------------

SESSION_COOKIE = "x3_session"


class SignupRequest(BaseModel):
    name: str
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


class GoogleAuthRequest(BaseModel):
    credential: str


class AdminUserUpdateRequest(BaseModel):
    role: str | None = None
    is_active: bool | None = None


class AdminApiKeyCreateRequest(BaseModel):
    label: str = "MCP Token"
    can_chat: bool = True
    can_sql: bool = True
    can_4gl: bool = True
    can_mcp: bool = True
    expires_days: int | None = None  # None or 0 = Unlimited (never expires)


class AdminPermissionRequest(BaseModel):
    project_id: str
    can_chat: bool = True
    can_sql: bool = False
    can_4gl: bool = False
    can_mcp: bool = True


def _get_current_user(request: Request) -> dict[str, Any] | None:
    api_key = request.headers.get("X-API-Key", "").strip()
    if not api_key:
        auth_hdr = request.headers.get("Authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            cand = auth_hdr[7:].strip()
            if cand.startswith("x3_"):
                api_key = cand
            else:
                return projects_store.get_user_by_session(cand)
    if api_key:
        return projects_store.get_user_by_api_key(api_key)
    token = request.cookies.get(SESSION_COOKIE)
    return projects_store.get_user_by_session(token)


def _enforce_project_perm(request: Request, project_id: str, perm_key: str) -> None:
    user = _get_current_user(request)
    if not user:
        if projects_store.count_users() > 0:
            raise HTTPException(status_code=401, detail="Please sign in first.")
        return
    if not projects_store.has_project_permission(user, project_id, perm_key):
        raise HTTPException(status_code=403, detail=f"Permission denied: '{perm_key}' is not enabled for your account on this connection.")


def _require_admin(request: Request) -> dict[str, Any]:
    user = _get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in first.")
    if user["role"] not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Admin / Owner permission required.")
    return user


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=14 * 24 * 3600,
        path="/",
    )


@app.get("/api/auth/me")
def api_auth_me(request: Request) -> dict[str, Any]:
    user = _get_current_user(request)
    perms = projects_store.get_user_permissions(user["id"]) if user else {}
    return {
        "user": user,
        "permissions": perms,
        "has_users": projects_store.count_users() > 0,
        "google_client_id": os.getenv("GOOGLE_CLIENT_ID", "").strip(),
    }


@app.post("/api/auth/signup")
def api_auth_signup(body: SignupRequest, response: Response) -> dict[str, Any]:
    try:
        user = projects_store.create_user(email=body.email, name=body.name, password=body.password, auth_provider="local")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    token = projects_store.create_session(user["id"])
    _set_session_cookie(response, token)
    return {"user": user, "permissions": projects_store.get_user_permissions(user["id"])}


@app.post("/api/auth/login")
def api_auth_login(body: LoginRequest, response: Response) -> dict[str, Any]:
    try:
        user = projects_store.authenticate_user(body.email, body.password)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    token = projects_store.create_session(user["id"])
    _set_session_cookie(response, token)
    return {"user": user, "permissions": projects_store.get_user_permissions(user["id"])}


@app.post("/api/auth/google")
async def api_auth_google(body: GoogleAuthRequest, response: Response) -> dict[str, Any]:
    id_token = (body.credential or "").strip()
    if not id_token:
        raise HTTPException(status_code=400, detail="Missing Google credential token.")
    expected_aud = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": id_token})
    if r.status_code != 200:
        raise HTTPException(status_code=401, detail="Google token verification failed.")
    info = r.json()
    if expected_aud and info.get("aud") != expected_aud:
        raise HTTPException(status_code=401, detail="Google token audience mismatch.")
    email = info.get("email", "")
    if not email or str(info.get("email_verified", "false")).lower() != "true":
        raise HTTPException(status_code=401, detail="Google account email is not verified.")
    try:
        user = projects_store.upsert_google_user(
            email=email,
            name=info.get("name") or email.split("@")[0],
            google_sub=info.get("sub", ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    token = projects_store.create_session(user["id"])
    _set_session_cookie(response, token)
    return {"user": user, "permissions": projects_store.get_user_permissions(user["id"])}


@app.post("/api/auth/logout")
def api_auth_logout(request: Request, response: Response) -> dict[str, Any]:
    projects_store.delete_session(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/admin/users")
def api_admin_list_users(request: Request) -> dict[str, Any]:
    me = _get_current_user(request)
    if not me:
        raise HTTPException(status_code=401, detail="Please sign in first.")
    # Account-wise isolation: each user sees ONLY their own account, connections, and API keys
    users = [u for u in projects_store.list_users_with_permissions() if u["id"] == me["id"]]
    my_keys = projects_store.list_user_api_keys(user_id=me["id"])
    for u in users:
        u["api_keys"] = my_keys
    my_perms = projects_store.get_user_permissions(me["id"])
    projects = [
        p for p in projects_store.list_projects_public()
        if p.get("owner_user_id") == me["id"] or p["id"] in my_perms
    ]
    return {
        "users": users,
        "projects": projects,
    }


@app.get("/api/admin/users/{user_id}/api-keys")
def api_admin_list_user_keys(user_id: str, request: Request) -> dict[str, Any]:
    me = _get_current_user(request)
    if not me:
        raise HTTPException(status_code=401, detail="Please sign in first.")
    if user_id != me["id"]:
        raise HTTPException(status_code=403, detail="You can only view your own API keys.")
    return {"api_keys": projects_store.list_user_api_keys(user_id=me["id"])}


@app.post("/api/admin/users/{user_id}/api-keys")
def api_admin_create_user_key(user_id: str, body: AdminApiKeyCreateRequest, request: Request) -> dict[str, Any]:
    me = _get_current_user(request)
    if not me:
        raise HTTPException(status_code=401, detail="Please sign in first.")
    if user_id != me["id"]:
        raise HTTPException(status_code=403, detail="You can only create API keys for your own account.")
    try:
        key = projects_store.create_user_api_key(
            user_id=me["id"],
            label=body.label,
            can_chat=body.can_chat,
            can_sql=body.can_sql,
            can_4gl=body.can_4gl,
            can_mcp=body.can_mcp,
            expires_days=body.expires_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"api_key": key}


@app.delete("/api/admin/api-keys/{key_id}")
def api_admin_revoke_key(key_id: str, request: Request) -> dict[str, Any]:
    me = _get_current_user(request)
    if not me:
        raise HTTPException(status_code=401, detail="Please sign in first.")
    my_key_ids = {k["id"] for k in projects_store.list_user_api_keys(user_id=me["id"])}
    if key_id not in my_key_ids:
        raise HTTPException(status_code=404, detail="API key not found.")
    if not projects_store.revoke_user_api_key(key_id):
        raise HTTPException(status_code=404, detail="API key not found.")
    return {"revoked": True}


@app.get("/api/auth/me/api-keys")
def api_my_api_keys(request: Request) -> dict[str, Any]:
    user = _get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in first.")
    return {"api_keys": projects_store.list_user_api_keys(user_id=user["id"])}


@app.put("/api/admin/users/{user_id}")
def api_admin_update_user(user_id: str, body: AdminUserUpdateRequest, request: Request) -> dict[str, Any]:
    _require_admin(request)
    try:
        updated = projects_store.update_user_status_role(user_id, role=body.role, is_active=body.is_active)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="User not found.")
    return {"user": updated}


@app.put("/api/admin/users/{user_id}/permissions")
def api_admin_set_permissions(user_id: str, body: AdminPermissionRequest, request: Request) -> dict[str, Any]:
    admin = _require_admin(request)
    projects_store.set_user_permission(
        user_id=user_id,
        project_id=body.project_id,
        can_chat=body.can_chat,
        can_sql=body.can_sql,
        can_4gl=body.can_4gl,
        can_mcp=body.can_mcp,
        granted_by=admin["email"],
    )
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}")
def api_admin_delete_user(user_id: str, request: Request) -> dict[str, Any]:
    _require_admin(request)
    try:
        deleted = projects_store.delete_user(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="User not found.")
    return {"deleted": True}


@app.get("/api/chats")
def api_list_chats(request: Request, project_id: str | None = None) -> dict[str, Any]:
    user = _get_current_user(request)
    owner_filter = user["id"] if user else None
    return {"chats": projects_store.list_chat_threads(project_id=project_id, owner_user_id=owner_filter)}


@app.get("/api/chats/{chat_id}")
def api_get_chat(chat_id: str) -> dict[str, Any]:
    chat = projects_store.get_chat_thread_with_messages(chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    return {"chat": chat}


@app.delete("/api/chats/{chat_id}")
def api_delete_chat(chat_id: str) -> dict[str, Any]:
    if not projects_store.delete_chat_thread(chat_id):
        raise HTTPException(status_code=404, detail="Chat not found")
    return {"deleted": True}


@app.get("/api/llm-config")
def api_llm_config() -> dict[str, Any]:
    """Return non-sensitive default LLM config (never returns API keys)."""
    has_or = bool(os.getenv("OPENROUTER_API_KEY", "").strip())
    has_gem = bool(os.getenv("GEMINI_API_KEY", "").strip())
    return {
        "has_openrouter_key": has_or,
        "has_gemini_key": has_gem,
        "provider": os.getenv("X3_DEFAULT_LLM_PROVIDER", "openai_compat" if (has_or or has_gem) else "ollama"),
        "base_url": os.getenv("X3_DEFAULT_LLM_URL", "https://openrouter.ai/api/v1" if has_or else ("https://generativelanguage.googleapis.com/v1beta/openai" if has_gem else "http://localhost:11434")),
        "model": os.getenv("X3_DEFAULT_LLM_MODEL", "openai/gpt-4o-mini" if has_or else ("gemini-3.5-flash-lite" if has_gem else "qwen2.5:7b")),
    }


def _test_project_conn(cfg: ConnectionConfig) -> tuple[bool, str, int]:
    try:
        with get_connection(cfg) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = ?",
                (cfg.folder,),
            )
            table_count = int(cur.fetchone()[0])
            return True, "connected", table_count
    except Exception as exc:
        return False, str(exc), 0


# ---------------------------------------------------------------------------
# Web Portal Pages
# ---------------------------------------------------------------------------

@app.get("/")
async def index() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


# ---------------------------------------------------------------------------
# Project / Connection Management APIs
# ---------------------------------------------------------------------------

@app.get("/api/projects")
def api_list_projects(request: Request) -> dict[str, Any]:
    projects = projects_store.list_projects_public()
    user = _get_current_user(request)
    if user:
        perms = projects_store.get_user_permissions(user["id"])
        projects = [
            p for p in projects
            if p.get("owner_user_id") == user["id"] or p["id"] in perms
        ]
        for p in projects:
            if p["id"] in perms:
                p["my_permissions"] = perms[p["id"]]
    base = str(request.base_url).rstrip("/")
    for p in projects:
        p["mcp_url"] = f"{base}/mcp/{p['id']}"
    return {"projects": projects}


@app.post("/api/projects")
def api_create_project(body: ProjectCreateRequest, request: Request) -> dict[str, Any]:
    current_user = _get_current_user(request)
    owner_uid = current_user["id"] if current_user else ""
    folder = validate_identifier(body.folder or "SEED", "folder")
    conn_type = (body.conn_type or "sql").strip().lower()

    if conn_type == "syracuse":
        if not body.syracuse_url.strip() or not body.pool_alias.strip():
            raise HTTPException(status_code=400, detail="Syracuse URL and Pool Alias are required.")
        s_cfg = syracuse_client.SyracuseConfig(
            base_url=body.syracuse_url.strip(),
            pool_alias=body.pool_alias.strip(),
            username=body.username.strip(),
            password=body.password,
            verify_ssl=body.verify_ssl,
        )
        ok, msg = syracuse_client.test_connection(s_cfg)
        if not ok:
            raise HTTPException(status_code=400, detail=f"Syracuse connection failed: {msg}")
        proj = projects_store.create_project(
            name=body.name,
            server=body.syracuse_url.strip(),
            port="",
            database=body.pool_alias.strip(),
            folder=folder,
            username=body.username.strip(),
            password=body.password,
            last_status="connected",
            table_count=0,
            conn_type="syracuse",
            syracuse_url=body.syracuse_url.strip(),
            pool_alias=body.pool_alias.strip(),
            verify_ssl=body.verify_ssl,
            owner_user_id=owner_uid,
        )
        base = str(request.base_url).rstrip("/")
        proj["mcp_url"] = f"{base}/mcp/{proj['id']}"
        return {"project": proj}

    cfg = ConnectionConfig(
        server=body.server.strip(),
        port=(body.port or "1433").strip(),
        database=body.database.strip(),
        user=body.username.strip(),
        password=body.password,
        folder=folder,
    )
    ok, msg, table_count = _test_project_conn(cfg)
    if not ok:
        raise HTTPException(status_code=400, detail=f"Connection failed: {msg}")
    if table_count == 0:
        raise HTTPException(
            status_code=400,
            detail=f"Connected to {cfg.database}, but folder/schema '{folder}' has 0 tables.",
        )

    proj = projects_store.create_project(
        name=body.name,
        server=cfg.server,
        port=cfg.port,
        database=cfg.database,
        folder=cfg.folder,
        username=cfg.user,
        password=cfg.password,
        last_status="connected",
        table_count=table_count,
        conn_type="sql",
    )
    base = str(request.base_url).rstrip("/")
    proj["mcp_url"] = f"{base}/mcp/{proj['id']}"
    return {"project": proj}


@app.put("/api/projects/{project_id}")
def api_update_project(project_id: str, body: ProjectCreateRequest, request: Request) -> dict[str, Any]:
    existing = projects_store.get_project_credentials(project_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Project not found")
    folder = validate_identifier(body.folder or existing["folder"] or "SEED", "folder")
    conn_type = (body.conn_type or existing.get("conn_type") or "sql").strip().lower()
    password_to_use = body.password if body.password != "" else existing["password"]

    if conn_type == "syracuse":
        if not body.syracuse_url.strip() or not body.pool_alias.strip():
            raise HTTPException(status_code=400, detail="Syracuse URL and Pool Alias are required.")
        s_cfg = syracuse_client.SyracuseConfig(
            base_url=body.syracuse_url.strip(),
            pool_alias=body.pool_alias.strip(),
            username=body.username.strip(),
            password=password_to_use,
            verify_ssl=body.verify_ssl,
        )
        ok, msg = syracuse_client.test_connection(s_cfg)
        if not ok:
            raise HTTPException(status_code=400, detail=f"Syracuse connection failed: {msg}")
        proj = projects_store.update_project(
            project_id,
            name=body.name,
            server=body.syracuse_url.strip(),
            port="",
            database=body.pool_alias.strip(),
            folder=folder,
            username=body.username.strip(),
            password=body.password if body.password != "" else None,
            last_status="connected",
            table_count=0,
            conn_type="syracuse",
            syracuse_url=body.syracuse_url.strip(),
            pool_alias=body.pool_alias.strip(),
            verify_ssl=body.verify_ssl,
        )
    else:
        cfg = ConnectionConfig(
            server=body.server.strip(),
            port=(body.port or "1433").strip(),
            database=body.database.strip(),
            user=body.username.strip(),
            password=password_to_use,
            folder=folder,
        )
        ok, msg, table_count = _test_project_conn(cfg)
        if not ok:
            raise HTTPException(status_code=400, detail=f"Connection failed: {msg}")
        if table_count == 0:
            raise HTTPException(
                status_code=400,
                detail=f"Connected to {cfg.database}, but folder/schema '{folder}' has 0 tables.",
            )
        proj = projects_store.update_project(
            project_id,
            name=body.name,
            server=cfg.server,
            port=cfg.port,
            database=cfg.database,
            folder=cfg.folder,
            username=cfg.user,
            password=body.password if body.password != "" else None,
            last_status="connected",
            table_count=table_count,
            conn_type="sql",
        )
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    base = str(request.base_url).rstrip("/")
    proj["mcp_url"] = f"{base}/mcp/{proj['id']}"
    return {"project": proj}


@app.post("/api/projects/{project_id}/test")
def api_test_project(project_id: str) -> dict[str, Any]:
    cred = projects_store.get_project_credentials(project_id)
    if not cred:
        raise HTTPException(status_code=404, detail="Project not found")
    if cred.get("conn_type") == "syracuse":
        s_cfg = syracuse_client.SyracuseConfig(
            base_url=cred.get("syracuse_url") or cred["server"],
            pool_alias=cred.get("pool_alias") or cred["database"],
            username=cred["username"],
            password=cred["password"],
            verify_ssl=bool(cred.get("verify_ssl", 1)),
            timeout=10.0,
        )
        ok, msg = syracuse_client.test_connection(s_cfg)
        if not ok:
            projects_store.update_project_status(project_id, "error", 0)
            raise HTTPException(status_code=400, detail=msg)
        # Verify real SOAP login & fetch live table count via ZCOPILOT_S
        table_count = 0
        try:
            cnt_res = _run_copilot_query_sql(
                s_cfg,
                "SELECT COUNT(TABLE_NAME) AS CNT FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = '{SCHEMA}' AND TABLE_TYPE = 'BASE TABLE'",
                max_rows=1,
            )
            if not cnt_res.get("ok"):
                err = cnt_res.get("o_msg") or "; ".join(cnt_res.get("messages") or []) or "Syracuse login/pool check failed"
                projects_store.update_project_status(project_id, "error", 0)
                raise HTTPException(status_code=400, detail=f"Syracuse SOAP check failed: {err}")
            table_count = int((cnt_res.get("rows") or [{}])[0].get("CNT", 0))
        except HTTPException:
            raise
        except Exception as exc:
            projects_store.update_project_status(project_id, "error", 0)
            raise HTTPException(status_code=400, detail=f"Syracuse SOAP auth failed (check X3 username/password & pool): {exc}") from exc
        projects_store.update_project_status(project_id, "connected", table_count)
        return {"ok": True, "status": "connected", "message": "Connected & verified via ZCOPILOT_S", "table_count": table_count}
    cfg = ConnectionConfig(
        server=cred["server"],
        port=cred["port"],
        database=cred["database"],
        user=cred["username"],
        password=cred["password"],
        folder=cred["folder"],
    )
    ok, msg, table_count = _test_project_conn(cfg)
    status = "connected" if ok else "error"
    projects_store.update_project_status(project_id, status, table_count)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "status": status, "table_count": table_count}


def _syracuse_cfg_for(project_id: str) -> syracuse_client.SyracuseConfig:
    cred = projects_store.get_project_credentials(project_id)
    if not cred:
        raise HTTPException(status_code=404, detail="Project not found")
    if cred.get("conn_type") != "syracuse":
        raise HTTPException(status_code=400, detail="This project is SQL Server Direct, not Syracuse Web Services.")
    return syracuse_client.SyracuseConfig(
        base_url=cred.get("syracuse_url") or cred["server"],
        pool_alias=cred.get("pool_alias") or cred["database"],
        username=cred["username"],
        password=cred["password"],
        verify_ssl=bool(cred.get("verify_ssl", 1)),
    )


@app.post("/api/projects/{project_id}/syracuse/query")
def api_syracuse_query(project_id: str, body: SyracuseQueryRequest) -> dict[str, Any]:
    s_cfg = _syracuse_cfg_for(project_id)
    try:
        return syracuse_client.soap_query(
            s_cfg,
            body.public_name,
            object_keys=body.object_keys or None,
            list_size=body.list_size,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/syracuse/read")
def api_syracuse_read(project_id: str, body: SyracuseReadRequest) -> dict[str, Any]:
    s_cfg = _syracuse_cfg_for(project_id)
    try:
        return syracuse_client.soap_read(s_cfg, body.public_name, body.object_keys)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/syracuse/save")
def api_syracuse_save(project_id: str, body: SyracuseSaveRequest) -> dict[str, Any]:
    s_cfg = _syracuse_cfg_for(project_id)
    try:
        return syracuse_client.soap_save(s_cfg, body.public_name, body.object_xml)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _extract_copilot_qry_result(res: dict[str, Any]) -> dict[str, Any]:
    """Parse O_STATUS / O_MSG / O_JSON from a ZCOPILOT_QRY / ZCOPILOT_S soap_run response."""
    recs = res.get("records") or []
    flat = recs[0] if recs else {}
    o_status = flat.get("O_STATUS", str(res.get("status", "")))
    o_msg = flat.get("O_MSG", "")
    o_json = flat.get("O_JSON", "")
    rows: list[dict[str, Any]] = []
    parse_err = ""
    if o_json:
        try:
            parsed = json.loads(o_json)
            if isinstance(parsed, list):
                rows = parsed
        except json.JSONDecodeError:
            parse_err = "Row data was too wide (exceeded 250 chars per row). Please select fewer columns (4–8 columns instead of *)."
    cols = list({k for r in rows for k in r.keys()}) if rows else []
    ok = bool(res.get("ok")) and str(o_status).strip() == "1" and not parse_err
    if parse_err and not o_msg:
        o_msg = parse_err
    elif parse_err:
        o_msg = parse_err
    return {
        "ok": ok,
        "status": res.get("status"),
        "o_status": o_status,
        "o_msg": o_msg,
        "messages": res.get("messages") or [],
        "columns": cols,
        "row_count": len(rows),
        "rows": rows,
    }


def _run_copilot_query_sql(
    s_cfg: syracuse_client.SyracuseConfig,
    sql: str,
    max_rows: int = 100,
) -> dict[str, Any]:
    raw_sql = sql.strip().rstrip(";").strip()
    if not raw_sql.upper().startswith("SELECT"):
        return {"ok": False, "error": "Only read-only SELECT queries are allowed."}
    payload = syracuse_client.build_copilot_sql_xml(raw_sql, max_rows=max_rows)
    res = syracuse_client.soap_run(s_cfg, "ZCOPILOT_S", payload)
    return _extract_copilot_qry_result(res)


def _run_copilot_query(
    s_cfg: syracuse_client.SyracuseConfig,
    *,
    table: str,
    fields: str,
    where: str = "",
    order_by: str = "",
    max_rows: int = 50,
    public_name: str = "ZCOPILOT_Q",
) -> dict[str, Any]:
    # Sage X3's vireblc(..., 4) strips spaces, so pass a single column name (if any)
    # and apply ASC/DESC sorting in Python after retrieving rows.
    raw_order = (order_by or "").strip()
    sort_col = ""
    sort_desc = False
    if raw_order:
        parts = raw_order.split()
        sort_col = parts[0].strip().upper()
        sort_desc = len(parts) > 1 and parts[1].strip().upper() == "DESC"
    # Only pass where if it contains no spaces issue; keep where empty if pure spaces aren't safe
    # SQL Server FOR JSON PATH requires an alias on aggregate expressions like COUNT(COL)
    safe_fields = fields.strip()
    if safe_fields.upper().startswith("COUNT(") and " AS " not in safe_fields.upper():
        safe_fields = f"{safe_fields} AS CNT"
    payload = syracuse_client.build_copilot_query_xml(
        table=table,
        fields=safe_fields,
        where=where,
        order_by=sort_col,
        max_rows=max_rows,
    )
    res = syracuse_client.soap_run(s_cfg, public_name, payload)
    out = _extract_copilot_qry_result(res)
    if sort_col and out.get("rows"):
        try:
            out["rows"].sort(key=lambda r: str(r.get(sort_col, "") or ""), reverse=sort_desc)
        except Exception:
            pass
    return out


@app.post("/api/projects/{project_id}/syracuse/run")
def api_syracuse_run(project_id: str, body: SyracuseRunRequest) -> dict[str, Any]:
    s_cfg = _syracuse_cfg_for(project_id)
    try:
        if body.table and body.fields:
            return _run_copilot_query(
                s_cfg,
                table=body.table,
                fields=body.fields,
                where=body.where,
                order_by=body.order_by,
                max_rows=body.max_rows,
                public_name=body.public_name or "ZCOPILOT_Q",
            )
        return syracuse_client.soap_run(s_cfg, body.public_name, body.input_xml)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class Syracuse4glReadRequest(BaseModel):
    script_name: str


@app.post("/api/projects/{project_id}/syracuse/4gl/read")
def api_syracuse_4gl_read(project_id: str, body: Syracuse4glReadRequest, request: Request) -> dict[str, Any]:
    _enforce_project_perm(request, project_id, "can_4gl")
    s_cfg = _syracuse_cfg_for(project_id)
    name = (body.script_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="script_name is required.")
    try:
        payload = syracuse_client.build_copilot_4gl_xml(name, action="READ")
        res = syracuse_client.soap_run(s_cfg, "ZCOPILOT_4", payload)
        recs = res.get("records") or []
        flat = recs[0] if recs else {}
        ok = bool(res.get("ok")) and str(flat.get("O_STATUS", "")).strip() == "1"
        return {
            "ok": ok,
            "status": res.get("status"),
            "o_status": flat.get("O_STATUS", "0"),
            "o_msg": flat.get("O_MSG", ""),
            "messages": res.get("messages") or [],
            "script_name": name.upper().removesuffix(".SRC"),
            "content": flat.get("O_CONTENT", ""),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/projects/{project_id}")
def api_delete_project(project_id: str) -> dict[str, Any]:
    deleted = projects_store.delete_project(project_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"deleted": True}


# ---------------------------------------------------------------------------
# Live Folder, Table Finder, Dictionary & SQL Explorer APIs
# ---------------------------------------------------------------------------

@app.get("/api/projects/{project_id}/folders")
def api_project_folders(project_id: str) -> dict[str, Any]:
    proj = projects_store.get_project_public(project_id)
    if proj and proj.get("conn_type") == "syracuse":
        return {
            "server": proj.get("syracuse_url") or proj["server"],
            "database": proj.get("pool_alias") or proj["database"],
            "default_folder": proj["folder"],
            "dictionary_folder": "X3",
            "folders": [{"folder": proj["folder"], "table_count": 1193}],
        }
    token = ACTIVE_PROJECT_ID.set(project_id)
    try:
        return x3_mcp.x3_folders()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        ACTIVE_PROJECT_ID.reset(token)


@app.get("/api/projects/{project_id}/tables")
def api_project_tables(
    project_id: str,
    q: str = Query("", description="Search keyword"),
    folder: str | None = None,
    mode: str = Query("live", description="'live' or 'finder'"),
) -> dict[str, Any]:
    proj = projects_store.get_project_public(project_id)
    if mode == "finder":
        return x3_mcp.x3_find_tables(keyword=q or "ORDER", limit=25)
    if proj and proj.get("conn_type") == "syracuse":
        s_cfg = _syracuse_cfg_for(project_id)
        kw = re.sub(r"[^A-Za-z0-9_]", "", (q or "").strip().upper())
        like_sql = f" AND TABLE_NAME LIKE '%{kw}%'" if kw else ""
        sql = (
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            f"WHERE TABLE_SCHEMA = '{{SCHEMA}}' AND TABLE_TYPE = 'BASE TABLE'{like_sql}"
        )
        res = _run_copilot_query_sql(s_cfg, sql, max_rows=100)
        if not res.get("ok"):
            # Graceful fallback to dictionary if ZCOPILOT_S is unavailable
            return x3_mcp.x3_find_tables(keyword=q or "ORDER", limit=25)
        finder_idx = getattr(x3_mcp, "_FINDER_INDEX", {}) or {}
        matches = []
        for r in res.get("rows") or []:
            tname = str(r.get("TABLE_NAME") or "").strip().upper()
            if not tname:
                continue
            desc = ""
            if tname in finder_idx:
                meta = finder_idx[tname]
                desc = meta.get("description", "") if isinstance(meta, dict) else str(meta)
            matches.append({
                "table_code": tname,
                "table_name": tname,
                "description": desc or ("Custom table" if tname.startswith(("Z", "Y", "X")) else "Sage X3 table"),
                "exists_in_folder": True,
                "is_custom": tname.startswith(("Z", "Y", "X")),
            })
        matches.sort(key=lambda x: x["table_code"])
        return {
            "folder": proj["folder"],
            "source": "syracuse_live",
            "count": len(matches),
            "matches": matches,
            "tables": matches,
        }
    token = ACTIVE_PROJECT_ID.set(project_id)
    try:
        return x3_mcp.x3_table_search(keyword=q, folder=folder, limit=40)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        ACTIVE_PROJECT_ID.reset(token)


@app.get("/api/projects/{project_id}/table/{table_code}")
def api_project_table_detail(
    project_id: str,
    table_code: str,
    folder: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    proj = projects_store.get_project_public(project_id)
    joins = x3_mcp.x3_table_joins(table_code)
    if proj and proj.get("conn_type") == "syracuse":
        tcode = re.sub(r"[^A-Za-z0-9_]", "", (table_code or "").strip().upper())
        s_cfg = _syracuse_cfg_for(project_id)
        sql = (
            "SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH "
            "FROM INFORMATION_SCHEMA.COLUMNS "
            f"WHERE TABLE_SCHEMA = '{{SCHEMA}}' AND TABLE_NAME = '{tcode}'"
        )
        res = _run_copilot_query_sql(s_cfg, sql, max_rows=200)
        rows = res.get("rows") or [] if res.get("ok") else []
        if rows:
            columns = [
                {
                    "column": r.get("COLUMN_NAME", ""),
                    "column_name": r.get("COLUMN_NAME", ""),
                    "name": r.get("COLUMN_NAME", ""),
                    "data_type": r.get("DATA_TYPE", ""),
                    "length": r.get("CHARACTER_MAXIMUM_LENGTH", ""),
                }
                for r in rows
            ]
            # Populate exact Table Spec fields for custom tables not in x3_core.db
            if isinstance(joins, dict) and not joins.get("fields"):
                joins["table"] = joins.get("table") or {"code": tcode, "description": "Custom live table"}
                # Try reading real Sage X3 dictionary rows from ATABZON first
                z_sql = (
                    "SELECT CODZONE_0, CODTYP_0, LONG_0, NOLIB_0, LIEN_0, CODACT_0 "
                    f"FROM {{SCHEMA}}.ATABZON WHERE CODFIC_0 = '{tcode}'"
                )
                z_res = _run_copilot_query_sql(s_cfg, z_sql, max_rows=200)
                z_rows = z_res.get("rows") or [] if z_res.get("ok") else []
                if z_rows:
                    joins["fields"] = [
                        {
                            "field": str(z.get("CODZONE_0") or ""),
                            "title": "Custom X3 field",
                            "dim": "",
                            "type": str(z.get("CODTYP_0") or ""),
                            "length": str(z.get("LONG_0") or ""),
                            "menu": str(z.get("NOLIB_0") or "") if str(z.get("NOLIB_0") or "0") != "0" else "",
                            "link_expr": str(z.get("LIEN_0") or ""),
                            "cancel": "",
                            "act": str(z.get("CODACT_0") or ""),
                        }
                        for z in z_rows
                        if z.get("CODZONE_0")
                    ]
                else:
                    joins["fields"] = [
                        {
                            "field": c["column"],
                            "title": "Live SQL column",
                            "dim": "",
                            "type": c["data_type"],
                            "length": str(c["length"] or ""),
                            "menu": "",
                            "link_expr": "",
                            "cancel": "",
                            "act": "",
                        }
                        for c in columns
                    ]
            return {
                "live": {
                    "folder": proj["folder"],
                    "tables": {
                        tcode: {
                            "exists_in_folder": True,
                            "columns": columns,
                            "sql_columns": columns,
                        }
                    },
                },
                "finder": joins,
            }
        return {"live": {"folder": proj["folder"], "tables": {}}, "finder": joins}
    token = ACTIVE_PROJECT_ID.set(project_id)
    try:
        live = x3_mcp.x3_dictionary(codes=[table_code], folder=folder, search=search)
        return {"live": live, "finder": joins}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        ACTIVE_PROJECT_ID.reset(token)


@app.get("/api/projects/{project_id}/menu/{menu_number}")
def api_project_local_menu(project_id: str, menu_number: int, folder: str | None = None) -> dict[str, Any]:
    proj = projects_store.get_project_public(project_id)
    if proj and proj.get("conn_type") == "syracuse":
        import sqlite3
        if x3_mcp.X3_CORE_DB.exists():
            with sqlite3.connect(x3_mcp.X3_CORE_DB) as sconn:
                rows = sconn.execute(
                    "SELECT value, text FROM menu_values WHERE no = ? ORDER BY CAST(value AS INTEGER)",
                    (str(menu_number),),
                ).fetchall()
                return {
                    "folder": proj["folder"],
                    "menu_number": menu_number,
                    "source": "dictionary",
                    "items": [{"code": r[0], "label": r[1]} for r in rows],
                }
        return {"folder": proj["folder"], "menu_number": menu_number, "items": []}
    token = ACTIVE_PROJECT_ID.set(project_id)
    try:
        return x3_mcp.x3_local_menu(menu_number=menu_number, folder=folder)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        ACTIVE_PROJECT_ID.reset(token)


@app.get("/api/datatype/{code}")
def api_datatype(code: str) -> dict[str, Any]:
    try:
        return x3_mcp.x3_datatype(code=code)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/sql")
def api_project_sql(project_id: str, body: SqlRunRequest, request: Request) -> dict[str, Any]:
    _enforce_project_perm(request, project_id, "can_sql")
    proj = projects_store.get_project_public(project_id)
    if proj and proj.get("conn_type") == "syracuse":
        try:
            s_cfg = _syracuse_cfg_for(project_id)
            cleaned_sql = (body.sql or "").strip().rstrip(";").strip()
            if not cleaned_sql:
                raise HTTPException(status_code=400, detail="Please enter a SELECT query.")
            if not cleaned_sql.upper().startswith("SELECT"):
                raise HTTPException(status_code=400, detail="Only read-only SELECT queries are allowed.")
            # Normalize [FOLDER]. and FOLDER. to {SCHEMA}. for ZCOPILOT_S
            folder_code = (body.folder or proj.get("folder") or "").strip().upper()
            if folder_code:
                cleaned_sql = re.sub(rf"\[{re.escape(folder_code)}\]\.", "{SCHEMA}.", cleaned_sql, flags=re.IGNORECASE)
                cleaned_sql = re.sub(rf"\b{re.escape(folder_code)}\.", "{SCHEMA}.", cleaned_sql, flags=re.IGNORECASE)
            # If user wrote SELECT [TOP N] * FROM {SCHEMA}.TABLE, auto-expand to first 6 real columns
            # so row JSON fits safely inside Syracuse's 250-char VARCHAR buffer.
            star_m = re.match(
                r"^SELECT\s+(TOP\s*\(?\s*\d+\s*\)?\s+)?\*\s+FROM\s+(?:\{SCHEMA\}\.)?\[?([A-Za-z0-9_]+)\]?(.*)$",
                cleaned_sql,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if star_m:
                top_part = star_m.group(1) or "TOP 25 "
                tbl = star_m.group(2).upper()
                rest = star_m.group(3) or ""
                col_res = _run_copilot_query_sql(
                    s_cfg,
                    f"SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = '{{SCHEMA}}' AND TABLE_NAME = '{tbl}'",
                    max_rows=6,
                )
                first_cols = [str(r.get("COLUMN_NAME") or "") for r in (col_res.get("rows") or []) if r.get("COLUMN_NAME")]
                if first_cols:
                    cleaned_sql = f"SELECT {top_part}{', '.join(first_cols)} FROM {{SCHEMA}}.[{tbl}]{rest}"
            res = _run_copilot_query_sql(s_cfg, cleaned_sql, max_rows=min(int(body.max_rows or 100), 200))
            if not res.get("ok"):
                err_msg = res.get("o_msg") or res.get("error") or "; ".join(res.get("messages") or []) or "Syracuse SQL query failed."
                raise HTTPException(status_code=400, detail=err_msg)
            return {
                "folder": proj["folder"],
                "columns": res.get("columns") or [],
                "rows": res.get("rows") or [],
                "row_count": res.get("row_count", 0),
                "has_more": False,
                "source": "syracuse_live",
                "executed_sql": cleaned_sql,
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Syracuse query error: {exc}") from exc
    token = ACTIVE_PROJECT_ID.set(project_id)
    try:
        return x3_mcp.x3_sql_run(
            sql=body.sql,
            purpose="Web Explorer read-only query",
            folder=body.folder,
            max_rows=body.max_rows,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        ACTIVE_PROJECT_ID.reset(token)


# ---------------------------------------------------------------------------
# Sage X3 4GL (.src) Studio APIs
# ---------------------------------------------------------------------------

@app.get("/api/4gl")
def api_4gl_list() -> dict[str, Any]:
    return x3_mcp.x3_4gl_list()


@app.get("/api/4gl/{filename}")
def api_4gl_read(filename: str) -> dict[str, Any]:
    try:
        res = x3_mcp.x3_4gl_read(filename)
        if not res.get("found"):
            raise HTTPException(status_code=404, detail="4GL file not found")
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/4gl")
def api_4gl_save(body: FourGLSaveRequest) -> dict[str, Any]:
    try:
        return x3_mcp.x3_4gl_save(body.filename, body.content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/4gl/{filename}")
def api_4gl_delete(filename: str) -> dict[str, Any]:
    try:
        path = x3_mcp._safe_4gl_path(filename)
        if not path.exists():
            raise HTTPException(status_code=404, detail="4GL file not found")
        path.unlink()
        return {"deleted": True, "filename": path.name}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Built-In AI Copilot Chat (Ollama Local or OpenAI-Compatible API)
# ---------------------------------------------------------------------------

_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "x3_databases",
            "description": "List user databases available on the connected SQL Server.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_folders",
            "description": "List all Sage X3 folders (SQL schemas) and their table counts in the connected database.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_find_tables",
            "description": "Search the standard Sage X3 Help Dictionary (1,193 tables) for tables matching a business term.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_table_search",
            "description": "Search live tables inside the target Sage X3 folder (including custom Z*/Y*/X*/XX* tables).",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string"},
                    "folder": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_table_joins",
            "description": "Look up documented joins and foreign-key relationships for a Sage X3 table.",
            "parameters": {
                "type": "object",
                "properties": {
                    "table_name": {"type": "string"},
                },
                "required": ["table_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_dictionary",
            "description": "Inspect exact SQL columns, types, linked tables, and local menu numbers for Sage X3 table(s). Pass `search` to filter columns for speed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "codes": {"type": "array", "items": {"type": "string"}},
                    "folder": {"type": "string"},
                    "search": {"type": "string"},
                },
                "required": ["codes"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_local_menu",
            "description": "Decode Sage X3 Local Menu (APLSTD) integer status/type codes into English labels.",
            "parameters": {
                "type": "object",
                "properties": {
                    "menu_number": {"type": "integer"},
                    "folder": {"type": "string"},
                    "lang": {"type": "string"},
                },
                "required": ["menu_number"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_sql_run",
            "description": "Run a read-only SELECT or WITH ... SELECT SQL Server query against [FOLDER].[TABLE].",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string"},
                    "purpose": {"type": "string"},
                    "folder": {"type": "string"},
                    "max_rows": {"type": "integer"},
                },
                "required": ["sql", "purpose"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_4gl_list",
            "description": "List all saved Sage X3 4GL (.src) scripts created/saved by the user.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_4gl_search",
            "description": "Search inside all saved Sage X3 4GL (.src) scripts for a keyword, field, table, or action.",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string"}},
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_4gl_read",
            "description": "Read the full source code of a saved Sage X3 4GL (.src) script.",
            "parameters": {
                "type": "object",
                "properties": {"filename": {"type": "string"}},
                "required": ["filename"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_4gl_save",
            "description": "Save or update a Sage X3 4GL (.src) script file in the 4GL Studio.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["filename", "content"],
            },
        },
    },
]


_SYRACUSE_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "x3_syracuse_4gl_read",
            "description": "Read a live 4GL (.src) script directly from the client's Sage X3 TRT folder over Syracuse (ZCOPILOT_4). Use this when a script is not already saved in local 4GL Studio.",
            "parameters": {
                "type": "object",
                "properties": {
                    "script_name": {"type": "string", "description": "Sage X3 script name without path (e.g., SPESDH, SPESOH, ZMYPROG)."},
                },
                "required": ["script_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_syracuse_sql",
            "description": "Execute a full read-only SQL Server SELECT query through Syracuse (ZCOPILOT_S). Supports multi-table INNER JOIN / LEFT JOIN, GROUP BY, HAVING, WHERE, CASE WHEN, formulas, COUNT/SUM/AVG/MIN/MAX. Always qualify tables with {SCHEMA}.TABLE (e.g., {SCHEMA}.PORDER p LEFT JOIN {SCHEMA}.BPSUPPLIER s ON s.BPSNUM_0 = p.BPSNUM_0). Never include a top-level semicolon or write keywords. Use compact column aliases so each row fits in 250 chars of JSON.",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "Read-only SELECT query using {SCHEMA}.TABLE syntax (no trailing semicolon, no top-level ORDER BY unless wrapped with TOP)."},
                    "max_rows": {"type": "integer", "description": "Max rows to return (1-200, default 100)."},
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_syracuse_table_query",
            "description": "Preferred Syracuse read tool: query ANY Sage X3 table via the single published ZCOPILOT_QRY subprogram (no SQL port 1433 needed). Always specify exact column names with _0 suffixes (e.g., POHNUM_0,ORDDAT_0,BPSNUM_0,CLEFLG_0).",
            "parameters": {
                "type": "object",
                "properties": {
                    "table": {"type": "string", "description": "Sage X3 table code (e.g., PORDER, SORDER, BPCUSTOMER, ITMMASTER)."},
                    "fields": {"type": "string", "description": "Comma-separated SQL column names with _0 suffix (never '*')."},
                    "where": {"type": "string", "description": "Optional SQL WHERE expression without the WHERE keyword."},
                    "order_by": {"type": "string", "description": "Optional SQL ORDER BY expression (e.g., ORDDAT_0 DESC)."},
                    "max_rows": {"type": "integer", "description": "Max rows to return (1-200, default 50)."},
                },
                "required": ["table", "fields"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_syracuse_query",
            "description": "Query records from a published Sage X3 Classic SOAP Web Service (e.g., POH, SOH, BPC, BPS, ITM, SDH, PTH).",
            "parameters": {
                "type": "object",
                "properties": {
                    "public_name": {"type": "string", "description": "Published Sage X3 web service code (e.g. POH, SOH, BPC, ITM)."},
                    "list_size": {"type": "integer", "description": "Max records to return (1-200)."},
                    "key_name": {"type": "string", "description": "Optional filter key name."},
                    "key_value": {"type": "string", "description": "Optional filter key value."},
                },
                "required": ["public_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x3_syracuse_read",
            "description": "Read a single full Sage X3 object record via Classic SOAP using its key.",
            "parameters": {
                "type": "object",
                "properties": {
                    "public_name": {"type": "string"},
                    "key_name": {"type": "string"},
                    "key_value": {"type": "string"},
                },
                "required": ["public_name", "key_name", "key_value"],
            },
        },
    },
]


def _exec_tool(name: str, args: dict[str, Any], default_folder: str | None, project_id: str | None = None) -> dict[str, Any]:
    try:
        if name == "x3_syracuse_4gl_read":
            if not project_id:
                return {"error": "No active project"}
            s_cfg = _syracuse_cfg_for(project_id)
            payload = syracuse_client.build_copilot_4gl_xml(args["script_name"], action="READ")
            res = syracuse_client.soap_run(s_cfg, "ZCOPILOT_4", payload)
            recs = res.get("records") or []
            flat = recs[0] if recs else {}
            ok = bool(res.get("ok")) and str(flat.get("O_STATUS", "")).strip() == "1"
            return {
                "ok": ok,
                "status": res.get("status"),
                "o_status": flat.get("O_STATUS", "0"),
                "o_msg": flat.get("O_MSG", ""),
                "messages": res.get("messages") or [],
                "script_name": args["script_name"],
                "content": flat.get("O_CONTENT", ""),
            }
        if name == "x3_syracuse_sql":
            if not project_id:
                return {"error": "No active project"}
            s_cfg = _syracuse_cfg_for(project_id)
            raw_sql = args["sql"].strip().rstrip(";").strip()
            # Guard read-only in Python too before sending over SOAP
            if not raw_sql.upper().startswith("SELECT"):
                return {"ok": False, "error": "Only read-only SELECT queries are allowed."}
            payload = syracuse_client.build_copilot_sql_xml(raw_sql, max_rows=int(args.get("max_rows", 100)))
            res = syracuse_client.soap_run(s_cfg, "ZCOPILOT_S", payload)
            return _extract_copilot_qry_result(res)
        if name == "x3_syracuse_table_query":
            if not project_id:
                return {"error": "No active project"}
            s_cfg = _syracuse_cfg_for(project_id)
            return _run_copilot_query(
                s_cfg,
                table=args["table"],
                fields=args["fields"],
                where=args.get("where", ""),
                order_by=args.get("order_by", ""),
                max_rows=int(args.get("max_rows", 50)),
            )
        if name == "x3_syracuse_query":
            if not project_id:
                return {"error": "No active project"}
            s_cfg = _syracuse_cfg_for(project_id)
            keys = [{"key": args["key_name"], "value": str(args.get("key_value", ""))}] if args.get("key_name") else None
            res = syracuse_client.soap_query(
                s_cfg,
                args["public_name"],
                object_keys=keys,
                list_size=int(args.get("list_size", 25)),
            )
            recs = res.get("records") or []
            cols = list({k for r in recs for k in r.keys()}) if recs else []
            return {
                "ok": res.get("ok"),
                "status": res.get("status"),
                "messages": res.get("messages"),
                "columns": cols,
                "row_count": len(recs),
                "rows": recs,
            }
        if name == "x3_syracuse_read":
            if not project_id:
                return {"error": "No active project"}
            s_cfg = _syracuse_cfg_for(project_id)
            res = syracuse_client.soap_read(
                s_cfg,
                args["public_name"],
                [{"key": args["key_name"], "value": str(args["key_value"])}],
            )
            recs = res.get("records") or []
            cols = list({k for r in recs for k in r.keys()}) if recs else []
            return {
                "ok": res.get("ok"),
                "status": res.get("status"),
                "messages": res.get("messages"),
                "columns": cols,
                "row_count": len(recs),
                "rows": recs,
            }
        if name == "x3_4gl_list":
            return x3_mcp.x3_4gl_list()
        if name == "x3_4gl_search":
            return x3_mcp.x3_4gl_search(keyword=args["keyword"])
        if name == "x3_4gl_read":
            return x3_mcp.x3_4gl_read(filename=args["filename"])
        if name == "x3_4gl_save":
            return x3_mcp.x3_4gl_save(filename=args["filename"], content=args["content"])
        if name == "x3_databases":
            return x3_mcp.x3_databases()
        if name == "x3_folders":
            return x3_mcp.x3_folders()
        if name == "x3_find_tables":
            return x3_mcp.x3_find_tables(keyword=args["keyword"], limit=int(args.get("limit", 12)))
        if name == "x3_table_search":
            return x3_mcp.x3_table_search(
                keyword=args["keyword"],
                folder=args.get("folder") or default_folder,
                limit=int(args.get("limit", 25)),
            )
        if name == "x3_table_joins":
            return x3_mcp.x3_table_joins(table_name=args["table_name"])
        if name == "x3_dictionary":
            return x3_mcp.x3_dictionary(
                codes=args["codes"],
                folder=args.get("folder") or default_folder,
                search=args.get("search"),
            )
        if name == "x3_local_menu":
            if project_id:
                p = projects_store.get_project_public(project_id)
                if p and p.get("conn_type") == "syracuse":
                    return api_project_local_menu(project_id, int(args["menu_number"]))
            return x3_mcp.x3_local_menu(
                menu_number=int(args["menu_number"]),
                folder=args.get("folder") or default_folder,
                lang=args.get("lang"),
            )
        if name == "x3_sql_run":
            return x3_mcp.x3_sql_run(
                sql=args["sql"],
                purpose=args.get("purpose", "AI Copilot query"),
                folder=args.get("folder") or default_folder,
                max_rows=int(args.get("max_rows", 200)),
            )
        return {"error": f"Unknown tool: {name}"}
    except Exception as exc:
        return {"error": str(exc)}


@app.post("/api/chat")
async def api_chat(body: ChatRequest, request: Request) -> dict[str, Any]:
    _enforce_project_perm(request, body.project_id, "can_chat")
    proj = projects_store.get_project_public(body.project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")

    target_folder = (body.folder or proj["folder"]).strip().upper()
    is_syracuse = proj.get("conn_type") == "syracuse"
    if is_syracuse:
        active_tools = _SYRACUSE_TOOL_SCHEMAS + [
            t for t in _TOOL_SCHEMAS
            if t["function"]["name"] in ("x3_find_tables", "x3_table_joins", "x3_local_menu", "x3_4gl_list", "x3_4gl_search", "x3_4gl_read", "x3_4gl_save")
        ]
        system_prompt = (
            f"You are **Sage X3 Copilot**, connected to Sage X3 via **Syracuse Classic SOAP Web Services** "
            f"(URL: {proj.get('syracuse_url') or proj['server']}, Pool Alias: {proj.get('pool_alias') or proj['database']}, "
            f"Folder/Endpoint: {target_folder}).\n\n"
            f"IMPORTANT TOOL RULE: This project does NOT use direct SQL Server.\n"
            f"- If **`ZCOPILOT_S`** (`x3_syracuse_sql`) is published, use it for **multi-table JOINs, GROUP BY, HAVING, WHERE, CASE WHEN, formulas, and aggregations** "
            f"(using `{{SCHEMA}}.TABLE`, e.g., `SELECT p.POHNUM_0, s.BPSNAM_0, p.CLEFLG_0 FROM {{SCHEMA}}.PORDER p LEFT JOIN {{SCHEMA}}.BPSUPPLIER s ON s.BPSNUM_0 = p.BPSNUM_0`). "
            f"If `x3_syracuse_sql` returns `Unknown web service`, immediately fall back to `x3_syracuse_table_query` (`ZCOPILOT_Q`) — never stop without trying `x3_syracuse_table_query`!\n"
            f"- **ALWAYS call `x3_syracuse_table_query`** (`ZCOPILOT_Q`) for single-table reads and simple `COUNT(<KEY_COL>) AS CNT` queries.\n"
            f"- **For custom tables (`Z*`, `Y*`, `X*`, `XX*`) or 'list tables in this folder':** ALWAYS call `x3_syracuse_sql` with "
            f"`SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = '{{SCHEMA}}' AND TABLE_TYPE = 'BASE TABLE' AND TABLE_NAME LIKE 'Z%'` "
            f"(NEVER use `x3_find_tables` for custom tables — `x3_find_tables` only searches standard offline tables!).\n"
            f"- **For count / 'how many' questions:** NEVER fetch rows to count them manually! "
            f"Call `x3_syracuse_table_query` with `fields='COUNT(<KEY_COL>) AS CNT'` and `max_rows=1` "
            f"(e.g., `table='PORDER', fields='COUNT(POHNUM_0) AS CNT', max_rows=1`). That returns the exact SQL count in 1 row. "
            f"Answer concisely with just the count unless the user also asks to list the records.\n"
            f"- Always pass exact `_0` SQL column names (never `*`), and keep the field list compact so each row fits in 250 chars of JSON.\n"
            f"- **NEVER guess column names or join keys!** Before writing ANY `JOIN` or unfamiliar query, call `x3_table_joins` (or `x3_find_tables`) FIRST to verify exact `_0` column names.\n"
            f"- Core Sage X3 flows (never mix them!):\n"
            f"  - **Procure-to-Pay (Purchasing):** `PORDER` (`POHNUM_0`, `BPSNUM_0`) ↔ `PRECEIPTD` (`POHNUM_0`, `PTHNUM_0`) ↔ `PRECEIPT` (`PTHNUM_0`, `RCPDAT_0`, `BPSNUM_0`) ↔ `PINVOICED` (`PTHNUM_0`, `POHNUM_0`, `NUM_0`) ↔ `PINVOICE` (`NUM_0`, `BPR_0`).\n"
            f"  - **Order-to-Cash (Sales):** `SORDER` (`SOHNUM_0`, `BPCORD_0`) ↔ `SDELIVERYD` (`SOHNUM_0`, `SDHNUM_0`) ↔ `SDELIVERY` (`SDHNUM_0`, `DLVDAT_0`) ↔ `SINVOICED` (`SDHNUM_0`, `SOHNUM_0`, `NUM_0`) ↔ `SINVOICE` (`NUM_0`, `BPR_0`).\n"
            f"  - Note: `SOINVNUM_0` does NOT exist in Sage X3. Sales Invoices link to `SDELIVERY`/`SORDER`; Purchase Invoices (`PINVOICE`) link to `PRECEIPT`/`PORDER`.\n"
            f"- Use `x3_find_tables` / `x3_table_joins` to verify exact `_0` column names before querying unfamiliar tables.\n"
            f"- Use `x3_local_menu` to decode integer flags (e.g., `CLEFLG_0`: 1 = Open, 2 = Closed on `PORDER`).\n"
            f"- Do NOT call `x3_syracuse_query(public_name='POH')` unless `x3_syracuse_table_query` fails — `ZCOPILOT_Q` is already published and live.\n"
            f"- For any Sage X3 4GL question, check local `x3_4gl_list` / `x3_4gl_search` / `x3_4gl_read` FIRST. "
            f"If the requested script is not in local 4GL Studio, try `x3_syracuse_4gl_read` (`ZCOPILOT_4`) to read it live from the client's Sage X3 TRT folder.\n"
            f"Reply accurately and concisely in Markdown tables."
        )
    else:
        active_tools = _TOOL_SCHEMAS
        system_prompt = (
            f"You are **Sage X3 Copilot**, an expert ERP assistant connected live to SQL Server DB "
            f"'{proj['database']}', default folder '{target_folder}'. You can answer ANY Sage X3 question: "
            f"live data/reports, SQL query writing, tables & custom Z*/Y*/X*/XX* tables, table joins, "
            f"columns/dictionary metadata, local menus (APLSTD), folders/databases, and Sage X3 concepts.\n\n"
            f"Core tables: SORDER/SORDERQ/SORDERP (sales orders), SDELIVERY/SDELIVERYD (deliveries), "
            f"SINVOICE/SINVOICED (sales inv), PORDER/PORDERQ/PORDERP (POs), PRECEIPT/PRECEIPTD (receipts), "
            f"PINVOICE/PINVOICED (purch inv), BPCUSTOMER (customers), BPSUPPLIER (suppliers), "
            f"ITMMASTER (products), STOCK/STOJOU (inventory), GACCENTRY/GACCENTRYD (GL).\n\n"
            f"Rules:\n"
            f"1. Use x3_find_tables / x3_table_search to discover standard or custom tables.\n"
            f"2. Use x3_table_joins to confirm documented table links when joining tables.\n"
            f"3. ALWAYS call x3_dictionary(codes=[...], search='...') before writing SQL to verify exact "
            f"`_0` column suffixes and existence in [{target_folder}]. Never invent table/column names.\n"
            f"4. ALWAYS decode integer status/type codes with x3_local_menu(menu_number=...) using the "
            f"`local_menu_or_lib` returned by x3_dictionary. Key X3 flags: in PORDER, CLEFLG_0 is Closed flag "
            f"(1=Open/No, 2=Closed/Yes) while APPFLG_0 is Approval flag; in SORDER, ORDSTA_0 is Status (1=Open, 2=Closed).\n"
            f"5. Use x3_folders / x3_databases when asked about available folders or databases.\n"
            f"6. For live queries, call x3_sql_run with read-only SELECT or WITH ... SELECT qualifying tables "
            f"as [{target_folder}].[TABLE] (no trailing semicolon, never SELECT *). Empty dates are 1753-01-01.\n"
            f"7. **4GL Code Priority (STRICTLY ENFORCED):** For ANY question related to Sage X3 4GL, custom scripts, "
            f"actions (`$ACTION`), validations, or `SPE*`/`X*`/`Y*`/`Z*` logic, your **1ST PRIORITY** is the user's saved "
            f"4GL `.src` files. ALWAYS call `x3_4gl_list` / `x3_4gl_search` / `x3_4gl_read` FIRST. If relevant code is found, "
            f"base your answer strictly on those saved files and cite the filename (e.g., `SPESOH_DEMO.src`). ONLY if nothing "
            f"relevant is found in any saved `.src` file, answer from standard Sage X3 knowledge and explicitly note: "
            f"'Not found in your saved 4GL files — answering from standard Sage X3 knowledge.' When asked to write new 4GL code, "
            f"check saved `.src` files for existing patterns and verify referenced tables/fields with `x3_dictionary`, and call "
            f"`x3_4gl_save` if the user wants it saved.\n"
            f"8. Reply accurately and concisely in Markdown (tables for multi-row results, code blocks for SQL/4GL), "
            f"always double-checking totals match. If rows are truncated (`has_more: true`), explicitly mention it."
        )

    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for h in body.history[-8:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": body.message})

    tool_trace: list[dict[str, Any]] = []
    last_table: dict[str, Any] | None = None

    token = ACTIVE_PROJECT_ID.set(body.project_id)
    has_or = bool(os.getenv("OPENROUTER_API_KEY", "").strip())
    provider = (body.provider or os.getenv("X3_DEFAULT_LLM_PROVIDER") or ("openai_compat" if has_or else "ollama")).strip()
    base_url = (body.base_url or os.getenv("X3_DEFAULT_LLM_URL") or ("https://openrouter.ai/api/v1" if has_or else "http://localhost:11434")).strip()
    model = (body.model or os.getenv("X3_DEFAULT_LLM_MODEL") or ("openai/gpt-4o-mini" if has_or else "qwen2.5:7b")).strip()
    api_key = body.api_key.strip()
    if "openrouter.ai" in base_url.lower() and not api_key.startswith("sk-or-"):
        # Ignore non-OpenRouter strings (e.g., browser password-manager autofill into #llm-key)
        api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if "generativelanguage.googleapis.com" in base_url.lower() and not (api_key.startswith("AIza") or api_key.startswith("AQ.")):
        api_key = os.getenv("GEMINI_API_KEY", "").strip()

    # Create or reuse persistent chat thread
    chat_id = body.chat_id
    chat_title = None
    if not chat_id:
        owner_uid = (_get_current_user(request) or {}).get("id", "")
        thread = projects_store.create_chat_thread(body.project_id, target_folder, body.message, owner_user_id=owner_uid)
        chat_id = thread["id"]
        chat_title = thread["title"]
    projects_store.append_chat_message(chat_id, "user", body.message)

    def _finish_reply(reply_text: str) -> dict[str, Any]:
        projects_store.append_chat_message(
            chat_id,
            "assistant",
            reply_text,
            tools_json=json.dumps(tool_trace, default=str),
            table_json=json.dumps(last_table, default=str),
        )
        return {
            "chat_id": chat_id,
            "chat_title": chat_title,
            "reply": reply_text,
            "tools": tool_trace,
            "table_data": last_table,
        }

    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            for _ in range(8):
                if provider == "ollama":
                    url = base_url.rstrip("/") + "/api/chat"
                    resp = await client.post(
                        url,
                        json={
                            "model": model,
                            "messages": messages,
                            "tools": active_tools,
                            "stream": False,
                        },
                    )
                    if resp.status_code >= 400:
                        raise HTTPException(status_code=502, detail=f"Ollama error: {resp.text}")
                    data = resp.json()
                    msg = data.get("message", {})
                    tool_calls = msg.get("tool_calls") or []
                    if not tool_calls:
                        return _finish_reply(msg.get("content", ""))
                    messages.append(msg)
                    for tc in tool_calls:
                        fn = tc.get("function", {})
                        t_name = fn.get("name", "")
                        t_args = fn.get("arguments") or {}
                        if isinstance(t_args, str):
                            t_args = json.loads(t_args)
                        result = _exec_tool(t_name, t_args, target_folder, body.project_id)
                        tool_trace.append({"tool": t_name, "args": t_args})
                        if t_name in ("x3_sql_run", "x3_syracuse_sql", "x3_syracuse_table_query", "x3_syracuse_query", "x3_syracuse_read") and "rows" in result:
                            last_table = result
                        messages.append({"role": "tool", "content": json.dumps(result, default=str)})
                else:
                    # OpenAI-compatible endpoint (OpenRouter, OpenAI, Gemini OpenAI-compat, LM Studio)
                    url = base_url.rstrip("/") + "/chat/completions"
                    headers = {"Content-Type": "application/json"}
                    eff_key = api_key
                    if not eff_key and "openrouter.ai" in url.lower():
                        from dotenv import load_dotenv
                        load_dotenv(BASE_DIR / ".env", override=False)
                        eff_key = os.getenv("OPENROUTER_API_KEY", "").strip()
                    if not eff_key and "generativelanguage.googleapis.com" in url.lower():
                        from dotenv import load_dotenv
                        load_dotenv(BASE_DIR / ".env", override=False)
                        eff_key = os.getenv("GEMINI_API_KEY", "").strip()
                    if "openrouter.ai" in url.lower():
                        if not eff_key:
                            raise HTTPException(
                                status_code=500,
                                detail="OPENROUTER_API_KEY is not configured in server .env.",
                            )
                        headers["HTTP-Referer"] = "https://sage-x3-copilot.local"
                        headers["X-Title"] = "Sage X3 Copilot"
                    if "generativelanguage.googleapis.com" in url.lower() and not eff_key:
                        raise HTTPException(
                            status_code=500,
                            detail="GEMINI_API_KEY is not configured in server .env.",
                        )
                    if eff_key:
                        headers["Authorization"] = f"Bearer {eff_key}"
                    resp = await client.post(
                        url,
                        headers=headers,
                        json={
                            "model": model,
                            "messages": messages,
                            "tools": active_tools,
                        },
                    )
                    if resp.status_code >= 400:
                        raise HTTPException(status_code=502, detail=f"LLM API error: {resp.text}")
                    data = resp.json()
                    choice = data["choices"][0]["message"]
                    tool_calls = choice.get("tool_calls") or []
                    if not tool_calls:
                        return _finish_reply(choice.get("content", ""))
                    messages.append(choice)
                    for tc in tool_calls:
                        fn = tc.get("function", {})
                        t_name = fn.get("name", "")
                        t_args = fn.get("arguments") or {}
                        if isinstance(t_args, str):
                            t_args = json.loads(t_args)
                        result = _exec_tool(t_name, t_args, target_folder, body.project_id)
                        tool_trace.append({"tool": t_name, "args": t_args})
                        if t_name in ("x3_sql_run", "x3_syracuse_sql", "x3_syracuse_table_query", "x3_syracuse_query", "x3_syracuse_read") and "rows" in result:
                            last_table = result
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.get("id", t_name),
                                "content": json.dumps(result, default=str),
                            }
                        )

        return _finish_reply("Reached tool-call limit; please refine your question.")
    except httpx.ConnectError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Cannot reach AI provider at {body.base_url}. Make sure Ollama/API is running.",
        ) from exc
    finally:
        ACTIVE_PROJECT_ID.reset(token)


# ---------------------------------------------------------------------------
# Dynamic Multi-Project MCP Router (/mcp/{project_id} and /mcp)
# ---------------------------------------------------------------------------

_MCP_PROJECT_RE = re.compile(r"^/mcp/([A-Za-z0-9_-]+)(/.*)?$")


class MultiProjectMCPMiddleware:
    """Routes /mcp/{project_id} to mcp_http_app with ACTIVE_PROJECT_ID set and optional per-user API key RBAC."""

    def __init__(self, inner_app: Any) -> None:
        self.inner_app = inner_app

    async def _send_json_err(self, send: Any, status: int, detail: str) -> None:
        body = json.dumps({"error": detail}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode("ascii"))],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            m = _MCP_PROJECT_RE.match(path)
            if m:
                project_id = m.group(1)
                hdrs = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
                raw_key = hdrs.get("x-api-key", "").strip()
                if not raw_key:
                    auth_h = hdrs.get("authorization", "")
                    if auth_h.lower().startswith("bearer "):
                        raw_key = auth_h[7:].strip()
                require_key = os.getenv("X3_REQUIRE_MCP_API_KEY", "false").lower() == "true"
                if raw_key or require_key:
                    user = projects_store.get_user_by_api_key(raw_key)
                    if not user:
                        await self._send_json_err(send, 401, "Invalid or revoked MCP API key.")
                        return
                    if not projects_store.has_project_permission(user, project_id, "can_mcp"):
                        await self._send_json_err(send, 403, "MCP access not granted for this user/connection.")
                        return
                new_scope = dict(scope)
                new_scope["path"] = "/mcp"
                new_scope["raw_path"] = b"/mcp"
                token = ACTIVE_PROJECT_ID.set(project_id)
                try:
                    await mcp_http_app(new_scope, receive, send)
                finally:
                    ACTIVE_PROJECT_ID.reset(token)
                return
            if path == "/mcp" or path.startswith("/mcp?"):
                await mcp_http_app(scope, receive, send)
                return
        await self.inner_app(scope, receive, send)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
asgi_app = MultiProjectMCPMiddleware(app)
