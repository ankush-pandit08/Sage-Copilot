# Generic Sage X3 MCP Server (`sage-x3`)

A portable, multi-database, read-only Model Context Protocol (MCP) server for **Sage X3 (SQL Server)** providing live Data Dictionary inspection, Local Menu decoding, and validated read-only SQL analytics.

## Tools Exposed
- `x3_databases` — Lists user databases on the connected SQL Server.
- `x3_folders` — Lists all Sage X3 folders (SQL schemas) in the connected database.
- `x3_table_search` — Searches Sage X3 tables by code or English description.
- `x3_dictionary` — Returns exact SQL columns, data types, linked tables, and English field labels (`ATABZON` + `ATEXTRA`).
- `x3_local_menu` — Decodes Sage X3 Local Menu (`APLSTD`) integer codes into labels.
- `x3_sql_run` — Executes strictly read-only `SELECT` / `WITH ... SELECT` queries with row caps and timeout protection.

## Configuration
Copy `.env.example` to `.env` and fill in your default SQL Server connection details.
> **Security tip:** For production use, create a dedicated read-only SQL Server login (`db_datareader`) instead of `sa`.

## Connecting to Any Sage X3 Database (Generic Mode)
When sharing one central MCP server across multiple users/clients, each user can connect to **their own** SQL Server database without modifying `.env`:

1. **Via HTTP Headers in `mcp_config.json`** (recommended — keeps credentials out of chat):
   ```json
   {
     "mcpServers": {
       "sage-x3": {
         "url": "http://192.168.3.138:8000/mcp",
         "headers": {
           "X-X3-Server": "their-sql-server-ip",
           "X-X3-Port": "1433",
           "X-X3-Database": "their_x3_db",
           "X-X3-User": "readonly_user",
           "X-X3-Password": "their_password",
           "X-X3-Folder": "PROD"
         }
       }
     }
   }
   ```
2. **Via Tool Parameters** (`db_server`, `db_port`, `db_name`, `db_user`, `db_password`, `folder`): overrides headers and `.env` per call.
3. **Fallback:** If neither headers nor tool parameters are provided, it uses `.env` defaults.

## Running Modes

### Mode 1: Local (`stdio`)
```json
{
  "mcpServers": {
    "sage-x3": {
      "command": "d:\\SageCopilot\\.venv\\Scripts\\python.exe",
      "args": ["d:\\SageCopilot\\server.py", "--transport", "stdio"]
    }
  }
}
```

### Mode 2: Central Server (`streamable-http`) — Share via URL
```powershell
d:\SageCopilot\.venv\Scripts\python.exe d:\SageCopilot\server.py --transport streamable-http --host 0.0.0.0 --port 8000
```
