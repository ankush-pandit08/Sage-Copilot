"""Generic Sage X3 MCP Server — Pooled Connections, In-Memory Schema Cache & Read-Only SQL."""

from __future__ import annotations

import argparse
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer

from db import (
    DEFAULT_LANG,
    DICT_FOLDER,
    SQL_HARD_MAX_ROWS,
    SQL_MAX_ROWS,
    get_connection,
    resolve_connection,
    serialize_value,
    validate_identifier,
    validate_readonly_sql,
)

BASE_DIR = Path(__file__).resolve().parent
X3_CORE_DB = BASE_DIR / ".agents" / "skills" / "sage-x3-table-finder" / "data" / "x3_core.db"
X3_SOURCES_DIR = BASE_DIR / "x3_sources"
X3_SOURCES_DIR.mkdir(exist_ok=True)

_SAFE_4GL_NAME_RE = __import__("re").compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _safe_4gl_path(filename: str) -> Path:
    name = filename.strip()
    if not name.lower().endswith(".src"):
        name += ".src"
    if not _SAFE_4GL_NAME_RE.match(name) or ".." in name:
        raise ValueError(f"Invalid 4GL filename: {filename!r}. Use letters, numbers, underscore, dash only.")
    return X3_SOURCES_DIR / name

mcp = MCPServer("sage-x3-mcp")

# Thread-safe TTL cache for folders, live table lists, dictionary schemas & local menus
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[Any, ...], tuple[float, Any]] = {}
_TTL_SECONDS = 300.0  # 5 minutes


def _cache_get(key: tuple[Any, ...]) -> Any | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if not entry:
            return None
        expires_at, val = entry
        if now > expires_at:
            _CACHE.pop(key, None)
            return None
        return val


def _cache_set(key: tuple[Any, ...], val: Any, ttl: float = _TTL_SECONDS) -> Any:
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic() + ttl, val)
    return val


def _load_finder_index() -> dict[str, tuple[str, str]]:
    """Load Sage X3 Help Dictionary table descriptions into memory once."""
    if not X3_CORE_DB.exists():
        return {}
    out: dict[str, tuple[str, str]] = {}
    with sqlite3.connect(X3_CORE_DB) as sconn:
        for name, abbr, desc in sconn.execute("SELECT name, abbrev, description FROM tables"):
            out[name] = (abbr or "", desc or "")
    return out


_FINDER_INDEX: dict[str, tuple[str, str]] = _load_finder_index()


def _dict_schema(conn: Any, folder: str) -> str:
    """Return folder if it contains ATABLE, else fall back to DICT_FOLDER (X3)."""
    cur = conn.cursor()
    cur.execute(
        "SELECT 1 FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = ? AND TABLE_NAME = 'ATABLE'",
        (folder,),
    )
    if cur.fetchone():
        return folder
    return DICT_FOLDER


def _active_syracuse() -> tuple[dict[str, Any], Any] | None:
    """Return (project_cred, SyracuseConfig) if the current MCP request targets a Syracuse connection."""
    from db import ACTIVE_PROJECT_ID
    pid = ACTIVE_PROJECT_ID.get()
    if not pid:
        return None
    try:
        import projects_store, syracuse_client
        cred = projects_store.get_project_credentials(pid)
        if not cred or cred.get("conn_type") != "syracuse":
            return None
        s_cfg = syracuse_client.SyracuseConfig(
            base_url=cred.get("syracuse_url") or cred["server"],
            pool_alias=cred.get("pool_alias") or cred["database"],
            username=cred["username"],
            password=cred["password"],
            verify_ssl=bool(cred.get("verify_ssl", 1)),
        )
        return cred, s_cfg
    except Exception:
        return None


def _syracuse_exec_sql(s_cfg: Any, folder: str, sql: str, max_rows: int = 100) -> dict[str, Any]:
    import json, re, syracuse_client
    cleaned = sql.strip().rstrip(";").strip()
    if folder:
        cleaned = re.sub(rf"\[{re.escape(folder)}\]\.", "{SCHEMA}.", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(rf"\b{re.escape(folder)}\.", "{SCHEMA}.", cleaned, flags=re.IGNORECASE)
    cap = max(1, min(int(max_rows or 100), 200))
    payload = syracuse_client.build_copilot_sql_xml(cleaned, max_rows=cap)
    res = syracuse_client.soap_run(s_cfg, "ZCOPILOT_S", payload)
    flat = (res.get("records") or [{}])[0]
    ok = bool(res.get("ok")) and str(flat.get("O_STATUS", "")).strip() == "1"
    o_json = flat.get("O_JSON", "")
    rows = []
    if ok and o_json:
        try:
            parsed = json.loads(o_json)
            if isinstance(parsed, list):
                rows = parsed
        except Exception:
            return {"ok": False, "error": "Row data exceeded 250 chars per row. Select fewer columns (4–8 columns)."}
    cols = list({k for r in rows for k in r.keys()}) if rows else []
    return {
        "ok": ok,
        "columns": cols,
        "rows": rows,
        "row_count": len(rows),
        "error": "" if ok else (flat.get("O_MSG") or "; ".join(res.get("messages") or []) or "Syracuse SQL failed"),
    }


@mcp.tool()
def x3_databases(
    ctx: Context | None = None,
    db_server: str | None = None,
    db_port: str | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
) -> dict[str, Any]:
    """List user databases on the connected SQL Server (or Syracuse pool info for Syracuse connections)."""
    syr = _active_syracuse()
    if syr:
        cred, s_cfg = syr
        return {
            "connection_type": "syracuse",
            "syracuse_url": s_cfg.base_url,
            "pool_alias": s_cfg.pool_alias,
            "folder": cred["folder"],
            "databases": [s_cfg.pool_alias],
        }
    cfg = resolve_connection(
        ctx,
        db_server=db_server,
        db_port=db_port,
        db_name="master",
        db_user=db_user,
        db_password=db_password,
    )
    with get_connection(cfg) as conn:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sys.databases WHERE database_id > 4 ORDER BY name")
        databases = [r[0] for r in cur.fetchall()]
    return {"server": cfg.server, "databases": databases}


@mcp.tool()
def x3_folders(
    ctx: Context | None = None,
    db_server: str | None = None,
    db_port: str | None = None,
    db_name: str | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
) -> dict[str, Any]:
    """List available Sage X3 folders (SQL schemas) in the connected database or Syracuse pool."""
    syr = _active_syracuse()
    if syr:
        cred, s_cfg = syr
        folder = cred["folder"]
        cnt_res = _syracuse_exec_sql(
            s_cfg, folder,
            "SELECT COUNT(TABLE_NAME) AS CNT FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = '{SCHEMA}' AND TABLE_TYPE = 'BASE TABLE'",
            max_rows=1,
        )
        t_cnt = int((cnt_res.get("rows") or [{}])[0].get("CNT", 0)) if cnt_res.get("ok") else 0
        return {
            "connection_type": "syracuse",
            "syracuse_url": s_cfg.base_url,
            "pool_alias": s_cfg.pool_alias,
            "default_folder": folder,
            "folders": [{"folder": folder, "table_count": t_cnt}],
        }
    cfg = resolve_connection(
        ctx,
        db_server=db_server,
        db_port=db_port,
        db_name=db_name,
        db_user=db_user,
        db_password=db_password,
    )
    cache_key = ("folders", cfg.server, cfg.port, cfg.database, cfg.user)
    cached = _cache_get(cache_key)
    if cached is not None:
        return {
            "server": cfg.server,
            "database": cfg.database,
            "default_folder": cfg.folder,
            "dictionary_folder": DICT_FOLDER,
            "folders": cached,
        }

    with get_connection(cfg) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT s.name AS folder_name, COUNT(t.object_id) AS table_count
            FROM sys.schemas s
            INNER JOIN sys.tables t ON s.schema_id = t.schema_id
            GROUP BY s.name
            HAVING COUNT(t.object_id) > 0
            ORDER BY COUNT(t.object_id) DESC, s.name ASC
            """
        )
        folders = [{"folder": row[0], "table_count": row[1]} for row in cur.fetchall()]

    _cache_set(cache_key, folders)
    return {
        "server": cfg.server,
        "database": cfg.database,
        "default_folder": cfg.folder,
        "dictionary_folder": DICT_FOLDER,
        "folders": folders,
    }


@mcp.tool()
def x3_find_tables(keyword: str, limit: int = 12) -> dict[str, Any]:
    """Search the bundled Sage X3 Help Dictionary (1,193 tables) for tables matching a business term."""
    if not X3_CORE_DB.exists():
        return {"error": "sage-x3-table-finder database not found", "tables": []}

    cap = max(1, min(limit, 50))
    kw = f"%{keyword.strip()}%"
    with sqlite3.connect(X3_CORE_DB) as sconn:
        sconn.row_factory = sqlite3.Row
        rows = sconn.execute(
            """
            SELECT name, abbrev, module, description
            FROM tables
            WHERE name LIKE ? OR abbrev LIKE ? OR description LIKE ? OR module LIKE ?
            ORDER BY CASE WHEN name = ? OR abbrev = ? THEN 0 ELSE 1 END, name
            LIMIT ?
            """,
            (kw, kw, kw, kw, keyword.strip().upper(), keyword.strip().upper(), cap),
        ).fetchall()
    return {"keyword": keyword, "count": len(rows), "tables": [dict(r) for r in rows]}


@mcp.tool()
def x3_table_joins(table_name: str) -> dict[str, Any]:
    """Look up full Sage X3 Help Dictionary spec (table info, keys, fields, links) for a table."""
    if not X3_CORE_DB.exists():
        return {"error": "sage-x3-table-finder database not found"}

    t_upper = validate_identifier(table_name, "table name")
    with sqlite3.connect(X3_CORE_DB) as sconn:
        sconn.row_factory = sqlite3.Row
        t_row = sconn.execute(
            "SELECT name, abbrev, description, module, activity FROM tables WHERE name = ? OR abbrev = ?",
            (t_upper, t_upper),
        ).fetchone()
        if not t_row:
            return {"table": t_upper, "found": False}
        actual = t_row["name"]
        keys = [
            dict(r)
            for r in sconn.execute(
                "SELECT key, segments, duplicates, activity FROM table_keys WHERE tbl = ?",
                (actual,),
            ).fetchall()
        ]
        fields = [
            dict(r)
            for r in sconn.execute(
                "SELECT field, title, dim, type, length, menu, link_expr, cancel, act FROM table_fields WHERE tbl = ?",
                (actual,),
            ).fetchall()
        ]
        links = [
            dict(r)
            for r in sconn.execute(
                "SELECT from_field, to_tbl, to_field, expr FROM links WHERE from_tbl = ? LIMIT 40",
                (actual,),
            ).fetchall()
        ]
    return {"found": True, "table": dict(t_row), "keys": keys, "fields": fields, "links": links}


@mcp.tool()
def x3_datatype(code: str) -> dict[str, Any]:
    """Look up a Sage X3 data type definition (linked object, linked table, internal type, format, menu)."""
    if not X3_CORE_DB.exists():
        return {"found": False, "error": "sage-x3-table-finder database not found"}

    clean = validate_identifier(code, "type code")
    with sqlite3.connect(X3_CORE_DB) as sconn:
        sconn.row_factory = sqlite3.Row
        row = sconn.execute(
            "SELECT code, title, linked_object, linked_table, internal_type, format, menu_no FROM datatypes WHERE code = ?",
            (clean,),
        ).fetchone()
    if not row:
        return {"found": False, "code": clean}
    return {"found": True, "datatype": dict(row)}


@mcp.tool()
def x3_table_search(
    keyword: str,
    folder: str | None = None,
    limit: int = 30,
    ctx: Context | None = None,
    db_server: str | None = None,
    db_port: str | None = None,
    db_name: str | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
) -> dict[str, Any]:
    """Search live Sage X3 tables in the target folder by code or English description."""
    syr = _active_syracuse()
    if syr:
        import re
        cred, s_cfg = syr
        target_folder = (folder or cred["folder"]).strip().upper()
        kw = re.sub(r"[^A-Za-z0-9_]", "", (keyword or "").strip().upper())
        like_sql = f" AND TABLE_NAME LIKE '%{kw}%'" if kw else ""
        res = _syracuse_exec_sql(
            s_cfg, target_folder,
            f"SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = '{{SCHEMA}}' AND TABLE_TYPE = 'BASE TABLE'{like_sql}",
            max_rows=max(1, min(limit, 100)),
        )
        matches = [
            {
                "table_code": str(r.get("TABLE_NAME") or "").upper(),
                "description": (_FINDER_INDEX.get(str(r.get("TABLE_NAME") or "").upper(), {}) or {}).get("description", "Custom/Live Sage X3 table") if isinstance(_FINDER_INDEX.get(str(r.get("TABLE_NAME") or "").upper()), dict) else "Custom/Live Sage X3 table",
            }
            for r in (res.get("rows") or [])
            if r.get("TABLE_NAME")
        ]
        matches.sort(key=lambda x: x["table_code"])
        return {
            "connection_type": "syracuse",
            "folder": target_folder,
            "keyword": keyword,
            "count": len(matches),
            "matches": matches,
        }
    cfg = resolve_connection(
        ctx,
        folder=folder,
        db_server=db_server,
        db_port=db_port,
        db_name=db_name,
        db_user=db_user,
        db_password=db_password,
    )
    cap = max(1, min(limit, 100))
    cache_key = ("live_tables", cfg.server, cfg.port, cfg.database, cfg.folder)
    all_tables = _cache_get(cache_key)

    if all_tables is None:
        with get_connection(cfg) as conn:
            d_schema = _dict_schema(conn, cfg.folder)
            cur = conn.cursor()
            cur.execute(
                f"""
                SELECT
                    t.TABLE_NAME AS table_code,
                    a.ABRFIC_0 AS abbreviation,
                    a.MODULE_0 AS module_num,
                    COALESCE(NULLIF(txt.TEXTE_0, ''), '') AS description
                FROM INFORMATION_SCHEMA.TABLES t
                LEFT JOIN [{d_schema}].[ATABLE] a
                    ON a.CODFIC_0 = t.TABLE_NAME
                LEFT JOIN [{d_schema}].[ATEXTRA] txt
                    ON txt.CODFIC_0 = 'ATABLE'
                    AND txt.ZONE_0 = 'INTITFIC'
                    AND txt.LANGUE_0 = ?
                    AND txt.IDENT1_0 = t.TABLE_NAME
                WHERE t.TABLE_SCHEMA = ?
                ORDER BY t.TABLE_NAME
                """,
                (DEFAULT_LANG, cfg.folder),
            )
            all_tables = []
            for r in cur.fetchall():
                code = r[0]
                f_abbr, f_desc = _FINDER_INDEX.get(code, ("", ""))
                all_tables.append(
                    {
                        "table_code": code,
                        "abbreviation": (r[1] or "").strip() or f_abbr,
                        "module": r[2],
                        "description": (r[3] or "").strip() or f_desc,
                    }
                )
        _cache_set(cache_key, all_tables)

    kw_lower = keyword.strip().lower()
    kw_upper = keyword.strip().upper()
    if not kw_lower:
        results = all_tables[:cap]
    else:
        results = [
            t
            for t in all_tables
            if kw_lower in t["table_code"].lower()
            or kw_lower in t["abbreviation"].lower()
            or kw_lower in t["description"].lower()
        ]
        results.sort(key=lambda x: (0 if x["table_code"] == kw_upper else 1, x["table_code"]))
        results = results[:cap]

    return {
        "server": cfg.server,
        "database": cfg.database,
        "folder": cfg.folder,
        "keyword": keyword,
        "count": len(results),
        "tables": results,
    }


def _fetch_table_schema(cfg: Any, table: str) -> dict[str, Any]:
    cache_key = ("dict", cfg.server, cfg.port, cfg.database, cfg.folder, table)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    with get_connection(cfg) as conn:
        d_schema = _dict_schema(conn, cfg.folder)
        cur = conn.cursor()

        cur.execute(
            """
            SELECT COLUMN_NAME, DATA_TYPE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?
            ORDER BY ORDINAL_POSITION
            """,
            (cfg.folder, table),
        )
        sql_cols = [{"column": r[0], "data_type": r[1]} for r in cur.fetchall()]

        cur.execute(
            f"""
            SELECT
                z.CODZONE_0,
                z.CODTYP_0,
                z.LIEN_0,
                z.NOLIB_0,
                txt.TEXTE_0
            FROM [{d_schema}].[ATABZON] z
            LEFT JOIN [{d_schema}].[ATEXTRA] txt
                ON txt.CODFIC_0 = 'ATABZON'
                AND txt.ZONE_0 = 'NOLIB'
                AND txt.LANGUE_0 = ?
                AND txt.IDENT1_0 = z.CODFIC_0
                AND txt.IDENT2_0 = z.CODZONE_0
            WHERE z.CODFIC_0 = ?
            ORDER BY z.NUMLIG_0, z.CODZONE_0
            """,
            (DEFAULT_LANG, table),
        )
        x3_fields = [
            {
                "field": (r[0] or "").strip(),
                "x3_type": (r[1] or "").strip(),
                "linked_table": (r[2] or "").strip(),
                "local_menu_or_lib": r[3],
                "label": (r[4] or "").strip(),
            }
            for r in cur.fetchall()
        ]

        cur.execute(
            f"""
            SELECT TEXTE_0
            FROM [{d_schema}].[ATEXTRA]
            WHERE CODFIC_0 = 'ATABLE' AND ZONE_0 = 'INTITFIC' AND LANGUE_0 = ? AND IDENT1_0 = ?
            """,
            (DEFAULT_LANG, table),
        )
        desc_row = cur.fetchone()
        _, f_desc = _FINDER_INDEX.get(table, ("", ""))
        desc = ((desc_row[0] or "").strip() if desc_row else "") or f_desc

        payload = {
            "exists_in_folder": len(sql_cols) > 0,
            "description": desc,
            "dictionary_schema": d_schema,
            "sql_columns": sql_cols,
            "x3_dictionary_fields": x3_fields,
        }
    return _cache_set(cache_key, payload, ttl=600.0)


@mcp.tool()
def x3_dictionary(
    codes: list[str],
    folder: str | None = None,
    search: str | None = None,
    ctx: Context | None = None,
    db_server: str | None = None,
    db_port: str | None = None,
    db_name: str | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
) -> dict[str, Any]:
    """Inspect exact SQL columns, types, linked tables, and labels for Sage X3 table(s). Pass `search` to filter columns for speed."""
    cfg = resolve_connection(
        ctx,
        folder=folder,
        db_server=db_server,
        db_port=db_port,
        db_name=db_name,
        db_user=db_user,
        db_password=db_password,
    )
    if not codes:
        raise ValueError("Provide at least one table code in `codes`.")

    clean_codes = [validate_identifier(c, "table code") for c in codes[:10]]
    search_kw = search.strip().lower() if search and search.strip() else None
    tables_out: dict[str, Any] = {}
    d_schema = cfg.folder

    for table in clean_codes:
        full = _fetch_table_schema(cfg, table)
        d_schema = full["dictionary_schema"]
        sql_cols = full["sql_columns"]
        x3_fields = full["x3_dictionary_fields"]

        if search_kw:
            matching_fields = {
                f["field"]
                for f in x3_fields
                if search_kw in f["field"].lower() or search_kw in f["label"].lower()
            }
            sql_cols = [
                c
                for c in sql_cols
                if search_kw in c["column"].lower()
                or c["column"].rsplit("_", 1)[0] in matching_fields
            ]
            x3_fields = [
                f
                for f in x3_fields
                if search_kw in f["field"].lower() or search_kw in f["label"].lower()
            ]

        tables_out[table] = {
            "exists_in_folder": full["exists_in_folder"],
            "description": full["description"],
            "sql_columns": sql_cols,
            "x3_dictionary_fields": x3_fields,
        }

    return {
        "server": cfg.server,
        "database": cfg.database,
        "folder": cfg.folder,
        "dictionary_schema": d_schema,
        "tables": tables_out,
    }


@mcp.tool()
def x3_local_menu(
    menu_number: int,
    folder: str | None = None,
    lang: str | None = None,
    ctx: Context | None = None,
    db_server: str | None = None,
    db_port: str | None = None,
    db_name: str | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
) -> dict[str, Any]:
    """Look up Sage X3 Local Menu (APLSTD) integer-to-text mappings (e.g., statuses, types)."""
    cfg = resolve_connection(
        ctx,
        folder=folder,
        db_server=db_server,
        db_port=db_port,
        db_name=db_name,
        db_user=db_user,
        db_password=db_password,
    )
    target_lang = validate_identifier(lang or DEFAULT_LANG, "language")
    cache_key = ("menu", cfg.server, cfg.port, cfg.database, cfg.folder, menu_number, target_lang)
    items = _cache_get(cache_key)

    if items is None:
        with get_connection(cfg) as conn:
            d_schema = _dict_schema(conn, cfg.folder)
            cur = conn.cursor()
            cur.execute(
                f"""
                SELECT LANNUM_0, LANMES_0
                FROM [{d_schema}].[APLSTD]
                WHERE LANCHP_0 = ? AND LAN_0 = ?
                ORDER BY LANNUM_0
                """,
                (menu_number, target_lang),
            )
            items = [{"code": r[0], "label": (r[1] or "").strip()} for r in cur.fetchall()]
        _cache_set(cache_key, items, ttl=600.0)

    return {
        "server": cfg.server,
        "database": cfg.database,
        "folder": cfg.folder,
        "menu_number": menu_number,
        "lang": target_lang,
        "items": items,
    }


@mcp.tool()
def x3_sql_run(
    sql: str,
    purpose: str,
    folder: str | None = None,
    max_rows: int = SQL_MAX_ROWS,
    ctx: Context | None = None,
    db_server: str | None = None,
    db_port: str | None = None,
    db_name: str | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
) -> dict[str, Any]:
    """Execute a read-only SELECT / WITH ... SELECT query against the Sage X3 database or Syracuse pool."""
    syr = _active_syracuse()
    if syr:
        cred, s_cfg = syr
        target_folder = (folder or cred["folder"]).strip().upper()
        validated_sql = validate_readonly_sql(sql)
        res = _syracuse_exec_sql(s_cfg, target_folder, validated_sql, max_rows=max_rows)
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "Syracuse SQL query failed.")
        return {
            "connection_type": "syracuse",
            "pool_alias": s_cfg.pool_alias,
            "folder": target_folder,
            "purpose": purpose,
            "columns": res["columns"],
            "rows": res["rows"],
            "row_count": res["row_count"],
            "has_more": False,
        }
    cfg = resolve_connection(
        ctx,
        folder=folder,
        db_server=db_server,
        db_port=db_port,
        db_name=db_name,
        db_user=db_user,
        db_password=db_password,
    )
    validated_sql = validate_readonly_sql(sql)
    cap = max(1, min(max_rows, SQL_HARD_MAX_ROWS))

    with get_connection(cfg) as conn:
        cur = conn.cursor()
        cur.execute(validated_sql)
        if cur.description is None:
            return {
                "server": cfg.server,
                "database": cfg.database,
                "folder": cfg.folder,
                "purpose": purpose,
                "columns": [],
                "rows": [],
                "row_count": 0,
            }

        columns = [col[0] for col in cur.description]
        fetched = cur.fetchmany(cap + 1)
        has_more = len(fetched) > cap
        rows_raw = fetched[:cap]
        rows = [
            {col: serialize_value(val) for col, val in zip(columns, row)}
            for row in rows_raw
        ]

    return {
        "server": cfg.server,
        "database": cfg.database,
        "folder": cfg.folder,
        "purpose": purpose,
        "columns": columns,
        "row_count": len(rows),
        "has_more": has_more,
        "max_rows_applied": cap,
        "rows": rows,
    }


@mcp.tool()
def x3_4gl_list() -> dict[str, Any]:
    """List all saved Sage X3 4GL (.src) scripts in the workspace x3_sources folder."""
    files = []
    for p in sorted(X3_SOURCES_DIR.iterdir()):
        if not (p.is_file() and p.suffix.lower() == ".src"):
            continue
        st = p.stat()
        files.append({"filename": p.name, "size": st.st_size, "modified": st.st_mtime})
    return {"count": len(files), "files": files}


@mcp.tool()
def x3_4gl_read(filename: str) -> dict[str, Any]:
    """Read the full source code of a Sage X3 4GL (.src) file (checks local 4GL Studio first, then live Syracuse TRT)."""
    path = _safe_4gl_path(filename)
    if path.exists():
        return {"found": True, "source": "local", "filename": path.name, "content": path.read_text(encoding="utf-8", errors="replace")}
    syr = _active_syracuse()
    if syr:
        import syracuse_client
        cred, s_cfg = syr
        payload = syracuse_client.build_copilot_4gl_xml(filename, action="READ")
        res = syracuse_client.soap_run(s_cfg, "ZCOPILOT_4", payload)
        flat = (res.get("records") or [{}])[0]
        if res.get("ok") and str(flat.get("O_STATUS", "")).strip() == "1":
            return {
                "found": True,
                "source": "syracuse_live",
                "folder": cred["folder"],
                "filename": f"{filename.upper().removesuffix('.SRC')}.src",
                "content": flat.get("O_CONTENT", ""),
            }
    return {"found": False, "filename": path.name}


@mcp.tool()
def x3_4gl_save(filename: str, content: str) -> dict[str, Any]:
    """Create or update a Sage X3 4GL (.src) source file in x3_sources."""
    path = _safe_4gl_path(filename)
    path.write_text(content, encoding="utf-8")
    return {"saved": True, "filename": path.name, "size": path.stat().st_size}


@mcp.tool()
def x3_4gl_search(keyword: str, max_hits: int = 30) -> dict[str, Any]:
    """Search inside all saved Sage X3 4GL (.src) scripts for a keyword, table, field, or label."""
    kw = keyword.strip().lower()
    if not kw:
        return {"keyword": keyword, "hits": []}
    hits: list[dict[str, Any]] = []
    for p in sorted(X3_SOURCES_DIR.iterdir()):
        if not (p.is_file() and p.suffix.lower() == ".src"):
            continue
        for idx, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if kw in line.lower():
                hits.append({"filename": p.name, "line": idx, "text": line.strip()[:180]})
                if len(hits) >= max_hits:
                    return {"keyword": keyword, "hits": hits, "truncated": True}
    return {"keyword": keyword, "hits": hits, "truncated": False}


def main() -> None:
    parser = argparse.ArgumentParser(description="Generic Sage X3 Read-Only MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP transport mode (stdio for local clients, streamable-http for central server)",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Host for streamable-http mode")
    parser.add_argument("--port", type=int, default=8000, help="Port for streamable-http mode")
    args = parser.parse_args()

    if args.transport == "streamable-http":
        mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
