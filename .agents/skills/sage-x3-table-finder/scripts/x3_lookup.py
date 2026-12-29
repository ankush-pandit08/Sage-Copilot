#!/usr/bin/env python3
"""
Sage X3 table finder - query the databases built from the X3 help file.

  python x3_lookup.py find "sales order customer address" [--module Sales] [--limit 15]
  python x3_lookup.py table SORDER            # description, keys, fields, joins out/in, functions using it
  python x3_lookup.py fields SORDER [--grep price]
  python x3_lookup.py field BPCNUM            # which tables hold this field + help text
  python x3_lookup.py func "customer"         # functions/screens (GESxxx) + the tables they manage
  python x3_lookup.py func GESBPC             # one function in detail
  python x3_lookup.py join SORDER BPCUSTOMER  # shortest join path(s) between two tables
  python x3_lookup.py module Sales            # all tables of a module (no arg: list modules)
  python x3_lookup.py menu 202                # local-menu (enumeration) values; or text: menu "exchange rate"
  python x3_lookup.py type AUS                # data type -> linked table
  python x3_lookup.py diff SORDER             # V5.3 / V145 vs V6.5 differences
  python x3_lookup.py text "tax determination" [--section FCT|OBJ|MODEL|L4G|MCD|INSTALLATION|CONSOLE] [--limit 10]   # full text of ALL help pages
  python x3_lookup.py sql "SELECT ..."        # read-only SQL on x3_core.db

Tables may be given by name (SORDER) or by 3-letter abbreviation (SOH).
"""
import os, re, sys, sqlite3, argparse, collections

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "..", "data")


def core():
    p = os.path.join(DATA, "x3_core.db")
    if not os.path.exists(p):
        sys.exit("x3_core.db not found in " + DATA)
    db = sqlite3.connect("file:" + p + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def fulltext():
    p = os.path.join(DATA, "x3_fulltext.db")
    if not os.path.exists(p):
        sys.exit("x3_fulltext.db not found (optional layer). Rebuild with scripts/build_index.py")
    db = sqlite3.connect("file:" + p + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


STOP = set("the a an of for to in on and or with by from is are was be as at this that it its my our do i how what which where get find list all any".split())


def words(q):
    return [w for w in re.findall(r"[A-Za-z0-9_]+", q) if w.lower() not in STOP] or re.findall(r"\w+", q)


def fts_queries(q, cols=None):
    ws = words(q)
    pre = (cols + ":") if cols else ""
    and_q = " AND ".join(f'{pre}"{w}"*' if len(w) > 2 else f'{pre}"{w}"' for w in ws)
    or_q = " OR ".join(f'{pre}"{w}"*' if len(w) > 2 else f'{pre}"{w}"' for w in ws)
    return and_q, or_q


def resolve_table(db, x):
    x = x.upper()
    r = db.execute("SELECT * FROM tables WHERE name=?", (x,)).fetchone()
    if r:
        return r
    rs = db.execute("SELECT * FROM tables WHERE abbrev=?", (x,)).fetchall()
    if len(rs) == 1:
        return rs[0]
    if len(rs) > 1:
        print(f"Abbreviation {x} is shared by: " + ", ".join(r["name"] for r in rs))
        return rs[0]
    rs = db.execute("SELECT * FROM tables WHERE name LIKE ? LIMIT 8", (x + "%",)).fetchall()
    if len(rs) == 1:
        return rs[0]
    if rs:
        print("Did you mean: " + ", ".join(r["name"] for r in rs))
    return None


def fmt_table_row(r):
    return f"{r['name']:<14} [{r['abbrev']}]  {r['description']}  ({r['module']})"


# ---------------------------------------------------------------- find
def _fts_set(db, table, col, w, extra=""):
    """names of rows whose column `col` matches the word (prefix for len>2)"""
    term = f'"{w}"*' if len(w) > 2 else f'"{w}"'
    try:
        return {r[0] for r in db.execute(f"SELECT name FROM {table} WHERE {table} MATCH ? {extra}", (f"{col}:{term}",))}
    except sqlite3.OperationalError:
        return set()


def cmd_find(a):
    db = core()
    q = " ".join(a.query)
    raw_words = re.findall(r"[A-Za-z0-9_]+", q)
    ws = words(q)
    score = collections.defaultdict(float)
    why = collections.defaultdict(list)
    # 0. exact table name / abbreviation typed by the user (abbrevs only when written in capitals)
    for w in raw_words:
        if len(w) >= 4 or w.isupper():
            for r in db.execute("SELECT name FROM tables WHERE name=? OR (abbrev=? AND ?)", (w.upper(), w.upper(), w.isupper())):
                # a table name typed in CAPITALS is deliberate; a lowercase word is usually just English
                score[r[0]] += 40 if w.isupper() else 4
                why[r[0]].append(f"name/abbrev = {w.upper()}")
    # 1. coverage: how many query words hit the table name / description / module
    n = max(1, len(ws))
    hits = collections.defaultdict(set)
    for w in ws:
        for t in _fts_set(db, "tables_fts", "{name description}", w):
            hits[t].add(w)
        for t in _fts_set(db, "tables_fts", "module", w):
            hits[t].add(w + "@module")
    for t, hs in hits.items():
        core_hits = {h for h in hs if not h.endswith("@module")}
        mod_hits = {h[:-7] for h in hs if h.endswith("@module")}
        covered = core_hits | mod_hits
        sc = 9 * len(core_hits) + 3 * len(mod_hits - core_hits)
        if len(covered) == len(set(ws)) and len(ws) > 1:
            sc += 10  # every word explained
        score[t] += sc
        why[t].append("table title/module matches: " + ", ".join(sorted(covered)))
    # 2. fields: words appearing in field titles / codes of the table
    fhits = collections.defaultdict(set)
    for w in ws:
        term = f'"{w}"*' if len(w) > 2 else f'"{w}"'
        try:
            for r in db.execute("SELECT DISTINCT tbl FROM fields_fts WHERE fields_fts MATCH ?", (f"title:{term} OR field:{term}",)):
                fhits[r[0]].add(w)
        except sqlite3.OperationalError:
            pass
    for t, hs in fhits.items():
        score[t] += 1.5 * len(hs)
        if len(hs) >= 2:
            why[t].append("fields mention: " + ", ".join(sorted(hs)))
    # 3. functions (screens) matching the query -> the tables they manage
    and_q, or_q = fts_queries(q)
    for fq in (and_q, or_q):
        try:
            frows = db.execute(
                "SELECT code, title, bm25(functions_fts,10,10,4,1) AS s FROM functions_fts WHERE functions_fts MATCH ? ORDER BY s LIMIT 8", (fq,)).fetchall()
        except sqlite3.OperationalError:
            frows = []
        if frows:
            break
    for i, f in enumerate(frows):
        tabs = db.execute("SELECT tbl FROM function_tables WHERE func=?", (f["code"],)).fetchall()
        w = (5 - min(i, 4) * 0.8) / max(1, len(tabs)) ** 0.5
        for t in tabs:
            score[t[0]] += w
            why[t[0]].append(f"managed by function {f['code']} ({f['title']})")
    if a.module:
        ok = {r[0] for r in db.execute("SELECT name FROM tables WHERE module LIKE ?", ("%" + a.module + "%",))}
        score = {k: v for k, v in score.items() if k in ok}
    ranked = sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))[: a.limit]
    if not ranked:
        print("No match. Try other words, a field code, or `text` for full-text search.")
        return
    print(f"Top tables for: {q}\n")
    for name, s in ranked:
        r = db.execute("SELECT * FROM tables WHERE name=?", (name,)).fetchone()
        if not r:
            continue
        reasons = list(dict.fromkeys(why[name]))[:3]
        print(f"{fmt_table_row(r)}   score={s:.1f}")
        print("     why: " + "; ".join(reasons))
    top = ranked[0][0]
    rel = db.execute(
        "SELECT child t, 'child' k FROM inferred_links WHERE parent=? AND confidence IN ('high','medium') "
        "UNION SELECT parent, 'parent' FROM inferred_links WHERE child=? AND confidence IN ('high','medium')", (top, top)).fetchall()
    seen_rel, rel2 = {n for n, _ in ranked} | {top}, []
    for x in rel:
        if x["t"] not in seen_rel:
            seen_rel.add(x["t"])
            rel2.append(x)
    if rel2:
        print(f"\nAlso related to {top} (header/detail family): " + ", ".join(f"{x['t']}({x['k']})" for x in rel2[:12]))
    print("\nNext: `table <NAME>` for keys/fields/joins, `join A B` for join paths.")


# ---------------------------------------------------------------- table
def key_columns(db, tbl, keyname):
    r = db.execute("SELECT segments FROM table_keys WHERE tbl=? AND key=?", (tbl, keyname)).fetchone()
    return r[0] if r else keyname


def cmd_table(a):
    db = core()
    r = resolve_table(db, a.name)
    if not r:
        sys.exit("table not found")
    n = r["name"]
    print(f"TABLE {n}  abbrev [{r['abbrev']}]  {r['description']}")
    print(f"Module: {r['module']}   Activity code: {r['activity'] or '-'}")
    if r["crumb"]:
        print("Path: " + r["crumb"])
    if r["in_v145"] or r["in_v53"]:
        print(f"Changed vs older versions: V145={r['in_v145'] or '-'}  V5.3={r['in_v53'] or '-'}  (see `diff {n}`)")
    ks = db.execute("SELECT * FROM table_keys WHERE tbl=?", (n,)).fetchall()
    if ks:
        print("\nKEYS (index name: segments, duplicates)")
        for k in ks:
            print(f"  {k['key']:<8} {k['segments']}   dup={k['duplicates']}")
    fs = db.execute("SELECT * FROM table_fields WHERE tbl=?", (n,)).fetchall()
    if not fs:
        print("\n(No field list in the help file for this table.)")
    else:
        print(f"\nFIELDS ({len(fs)})  field | title | dim | type | len | menu | link")
        lim = a.max_fields
        for f in fs[:lim]:
            ln = f"  {f['field']:<10} {f['title']:<34} {f['dim'] or '':<3} {f['type'] or '':<6} {f['length'] or '':<4} {f['menu'] or '':<4}"
            if f["link_expr"]:
                ln += " -> " + f["link_expr"]
            print(ln)
        if len(fs) > lim:
            print(f"  ... {len(fs) - lim} more (use `fields {n}`)")
    out = db.execute("SELECT * FROM links WHERE from_tbl=?", (n,)).fetchall()
    if out:
        print("\nJOINS OUT (this table -> parent/lookup tables)")
        seen = set()
        for l in out:
            tgt = l["to_tbl"] or f"[{l['to_abbrev']}]"
            kc = key_columns(db, l["to_tbl"], l["to_field"]) if l["to_tbl"] and "," not in l["to_tbl"] else l["to_field"]
            line = f"  {n}.{l['from_field']:<9} -> {tgt} (key {l['to_field']} = {kc})"
            if line not in seen:
                seen.add(line)
                print(line)
    inc = db.execute("SELECT from_tbl, from_field, to_field FROM links WHERE to_tbl=? OR (',' || to_tbl || ',') LIKE ?", (n, f"%,{n},%")).fetchall()
    if inc:
        by = collections.defaultdict(list)
        for l in inc:
            by[l["from_tbl"]].append(l["from_field"])
        print(f"\nREFERENCED BY ({len(by)} tables; child/detail tables that join to {n})")
        for t, fl in sorted(by.items())[: a.max_in]:
            d = db.execute("SELECT description FROM tables WHERE name=?", (t,)).fetchone()
            print(f"  {t:<14} via {','.join(sorted(set(fl)))}   {d[0] if d else ''}")
        if len(by) > a.max_in:
            print(f"  ... {len(by) - a.max_in} more")
    ch = db.execute("SELECT child, join_cols, relation, confidence FROM inferred_links WHERE parent=? AND confidence IN ('high','medium') ORDER BY confidence, child", (n,)).fetchall()
    if a.all_inferred:
        ch = db.execute("SELECT child, join_cols, relation, confidence FROM inferred_links WHERE parent=? ORDER BY confidence, child", (n,)).fetchall()
    if ch:
        print(f"\nCHILD / EXTENSION TABLES (inferred: their primary key starts with {n}'s key)")
        for x in ch[:30]:
            d = db.execute("SELECT description FROM tables WHERE name=?", (x["child"],)).fetchone()
            print(f"  {x['child']:<14} join on {x['join_cols']:<22} {x['relation']:<20} [{x['confidence']}]  {d[0] if d else ''}")
        if len(ch) > 30:
            print(f"  ... {len(ch) - 30} more")
    pa = db.execute("SELECT parent, join_cols, relation, confidence FROM inferred_links WHERE child=? AND confidence IN ('high','medium') ORDER BY confidence, parent", (n,)).fetchall()
    if pa:
        print(f"\nPARENT / HEADER TABLES (inferred)")
        for x in pa[:12]:
            d = db.execute("SELECT description FROM tables WHERE name=?", (x["parent"],)).fetchone()
            print(f"  {x['parent']:<14} join on {x['join_cols']:<22} {x['relation']:<20} [{x['confidence']}]  {d[0] if d else ''}")
    co = db.execute("SELECT b.tbl t, count(*) c FROM function_tables a JOIN function_tables b ON a.func=b.func AND b.tbl<>a.tbl WHERE a.tbl=? GROUP BY b.tbl ORDER BY c DESC, b.tbl LIMIT 14", (n,)).fetchall()
    if co:
        print("\nCO-MANAGED WITH (tables most often handled by the same screens/functions)")
        print("  " + ", ".join(f"{x['t']}({x['c']})" for x in co))
    fn = db.execute("SELECT f.func, x.title FROM function_tables f LEFT JOIN functions x ON x.code=f.func WHERE f.tbl=? ORDER BY f.func", (n,)).fetchall()
    if fn:
        print(f"\nFUNCTIONS/SCREENS THAT MANAGE THIS TABLE ({len(fn)})")
        for f in fn[:25]:
            print(f"  {f['func']:<12} {f['title'] or ''}")
        if len(fn) > 25:
            print(f"  ... {len(fn) - 25} more")
    refs = db.execute("SELECT section, page, title FROM page_table_refs WHERE tbl=? AND section<>'FCT' LIMIT 10", (n,)).fetchall()
    if refs:
        print("\nOTHER HELP PAGES LINKING TO IT")
        for x in refs:
            print(f"  {x['section']}/{x['page']}  {x['title']}")


def cmd_fields(a):
    db = core()
    r = resolve_table(db, a.name)
    if not r:
        sys.exit("table not found")
    fs = db.execute("SELECT * FROM table_fields WHERE tbl=?", (r["name"],)).fetchall()
    g = a.grep.lower() if a.grep else None
    print(f"{r['name']} [{r['abbrev']}] {r['description']} - {len(fs)} fields")
    for f in fs:
        if g and g not in (f["field"] + " " + f["title"]).lower():
            continue
        ln = f"  {f['field']:<10} {f['title']:<36} dim={f['dim'] or '-':<3} type={f['type'] or '-':<5} len={f['length'] or '-':<4} menu={f['menu'] or '-':<4}"
        if f["link_expr"]:
            ln += " " + f["link_expr"]
        print(ln)


def cmd_field(a):
    db = core()
    code = a.name.upper()
    rows = db.execute(
        "SELECT f.tbl, f.title, f.type, f.length, f.link_expr, t.description, t.module FROM table_fields f "
        "JOIN tables t ON t.name=f.tbl WHERE f.field=? ORDER BY t.module, f.tbl", (code,)).fetchall()
    print(f"FIELD {code}: in {len(rows)} tables")
    for r in rows[:60]:
        ln = f"  {r['tbl']:<14} {r['description']:<32} ({r['module']})  title='{r['title']}' type={r['type']}"
        if r["link_expr"]:
            ln += "  " + r["link_expr"]
        print(ln)
    if len(rows) > 60:
        print(f"  ... {len(rows) - 60} more")
    h = db.execute("SELECT text FROM field_help WHERE field=?", (code,)).fetchall()
    for x in h:
        print("\nHELP: " + x[0][:900])
    if not rows:
        print("Not an exact field code. Searching field titles...")
        _, or_q = fts_queries(a.name, "title")
        try:
            for r in db.execute("SELECT tbl, field, title FROM fields_fts WHERE fields_fts MATCH ? LIMIT 25", (or_q,)):
                print(f"  {r['tbl']}.{r['field']}  {r['title']}")
        except sqlite3.OperationalError:
            pass


# ---------------------------------------------------------------- functions
def cmd_func(a):
    db = core()
    q = " ".join(a.query)
    f = db.execute("SELECT * FROM functions WHERE code=?", (q.upper(),)).fetchone()
    if f:
        print(f"FUNCTION {f['code']}: {f['title']}\nMenu path: {f['crumb']}\nIntro: {f['intro'][:500]}\n")
        ts = db.execute("SELECT * FROM function_tables WHERE func=?", (f["code"],)).fetchall()
        print(f"TABLES MANAGED ({len(ts)})")
        for t in ts:
            print(f"  {t['tbl']:<14} [{t['abbrev']}] {t['description']}")
        return
    and_q, or_q = fts_queries(q)
    rows = []
    for fq in (and_q, or_q):
        try:
            rows = db.execute(
                "SELECT code, title, crumb, bm25(functions_fts,10,10,4,1) s, "
                "(SELECT count(*) FROM function_tables x WHERE x.func=functions_fts.code) nt "
                "FROM functions_fts WHERE functions_fts MATCH ? ORDER BY (nt=0), s LIMIT ?",
                (fq, a.limit)).fetchall()
        except sqlite3.OperationalError:
            rows = []
        if rows:
            break
    for r in rows:
        ts = db.execute("SELECT tbl FROM function_tables WHERE func=?", (r["code"],)).fetchall()
        print(f"{r['code']:<12} {r['title']}   [{r['crumb']}]")
        print("     tables: " + ", ".join(t[0] for t in ts[:14]) + (" ..." if len(ts) > 14 else ""))
    if not rows:
        print("No function matched.")


# ---------------------------------------------------------------- join path
def graph(db):
    g = collections.defaultdict(list)
    for l in db.execute("SELECT from_tbl, from_field, to_tbl, to_field FROM links WHERE to_tbl<>''"):
        for tt in l["to_tbl"].split(","):
            e = f"{l['from_tbl']}.{l['from_field']} = {tt} key {l['to_field']}  [documented link]"
            g[l["from_tbl"]].append((tt, e))
            g[tt].append((l["from_tbl"], e))
    for l in db.execute("SELECT parent, child, join_cols, confidence FROM inferred_links WHERE confidence IN ('high','medium')"):
        e = f"{l['parent']} 1-N {l['child']} on {l['join_cols']}  [inferred from keys, {l['confidence']}]"
        g[l["parent"]].append((l["child"], e))
        g[l["child"]].append((l["parent"], e))
    return g


def _bfs(g, A, B, maxd, banned):
    prev = {A: None}
    depth = {A: 0}
    q = collections.deque([A])
    while q:
        x = q.popleft()
        if x == B:
            break
        if depth[x] >= maxd:
            continue
        for y, e in g[x]:
            if y in prev or (y in banned and y != B):
                continue
            prev[y] = (x, e)
            depth[y] = depth[x] + 1
            q.append(y)
    if B not in prev:
        return None
    chain, x = [], B
    while prev[x]:
        chain.append((prev[x][0], x, prev[x][1]))
        x = prev[x][0]
    return list(reversed(chain))


def cmd_join(a):
    db = core()
    A, B = resolve_table(db, a.a), resolve_table(db, a.b)
    if not A or not B:
        sys.exit("table not found")
    A, B = A["name"], B["name"]
    g = graph(db)
    # shared lookup tables (units, sites, currencies, ...) connect everything: not real business joins
    indeg = collections.Counter({t: len({y for y, _ in v}) for t, v in g.items()})
    hubs = {t for t, d in indeg.items() if d > a.hub_degree}
    chain = _bfs(g, A, B, a.max_depth, hubs)
    note = ""
    if chain is None:
        chain = _bfs(g, A, B, a.max_depth, set())
        note = "(only reachable through shared lookup tables - treat as weak, check with `text`/`func`)"
    if chain is None:
        print(f"No join path within {a.max_depth} hops between {A} and {B}.")
        return
    print(f"Join path {A} -> {B}: " + " -> ".join([chain[0][0]] + [c[1] for c in chain]) + f"  ({len(chain)} hop(s)) {note}")
    for x, y, e in chain:
        print("  " + e)
    print("\nKey names (e.g. SOH0) expand to field lists under KEYS in `table <NAME>`.")


# ---------------------------------------------------------------- misc
def cmd_module(a):
    db = core()
    if not a.name:
        for r in db.execute("SELECT module, count(*) n FROM tables GROUP BY module ORDER BY n DESC"):
            print(f"  {r['module']:<22} {r['n']} tables")
        return
    for r in db.execute("SELECT * FROM tables WHERE module LIKE ? ORDER BY name", ("%" + a.name + "%",)):
        print(fmt_table_row(r))


def cmd_menu(a):
    db = core()
    q = " ".join(a.query)
    if q.isdigit():
        m = db.execute("SELECT * FROM menus WHERE no=?", (q,)).fetchall()
        for x in m:
            print(f"MENU {x['no']}: {x['title']} ({x['module']})")
            for v in db.execute("SELECT value,text FROM menu_values WHERE no=?", (q,)):
                print(f"  {v['value']:>3} = {v['text']}")
        if not m:
            print("no such menu")
    else:
        for x in db.execute("SELECT * FROM menus WHERE title LIKE ? LIMIT ?", ("%" + q + "%", a.limit)):
            print(f"  {x['no']:>5}  {x['title']} ({x['module']})")


def cmd_type(a):
    db = core()
    for r in db.execute("SELECT * FROM datatypes WHERE code=? OR title LIKE ?", (a.name.upper(), "%" + a.name + "%")):
        print(f"{r['code']}: {r['title']} | linked table={r['linked_table'] or '-'} | object={r['linked_object'] or '-'} | menu={r['menu_no'] or '-'} | format={r['format']}")


def cmd_diff(a):
    db = core()
    r = resolve_table(db, a.name)
    n = r["name"] if r else a.name.upper()
    rows = db.execute("SELECT versions, text FROM version_diffs WHERE tbl=?", (n,)).fetchall()
    if not rows:
        print("No version differences recorded.")
    for x in rows:
        print(f"== {x['versions']}\n{x['text'][:1500]}\n")


def cmd_text(a):
    db = fulltext()
    q = " ".join(a.query)
    and_q, or_q = fts_queries(q)
    sec = "AND p.section=?" if a.section else ""
    if not a.include_diffs:
        sec += " AND p.code NOT LIKE 'ATD\\_%' ESCAPE '\\' AND p.code NOT LIKE 'AT3\\_%' ESCAPE '\\'"
    for fq in (and_q, or_q):
        args = [fq] + ([a.section] if a.section else []) + [a.limit]
        try:
            rows = db.execute(
                f"SELECT p.section, p.file, p.title, p.crumb, snippet(pages_fts,4,'[',']','...',24) sn "
                f"FROM pages_fts JOIN pages p ON p.id=pages_fts.rowid WHERE pages_fts MATCH ? {sec} "
                f"ORDER BY bm25(pages_fts,10,4,4,4,1) LIMIT ?", args).fetchall()
        except sqlite3.OperationalError as e:
            print("query error:", e)
            return
        if rows:
            break
    for r in rows:
        print(f"{r['section']}/{r['file']}  {r['title']}\n   {r['crumb']}\n   {r['sn']}")
    if not rows:
        print("No page matched.")


def cmd_sql(a):
    db = core()
    q = " ".join(a.query)
    if not re.match(r"^\s*select\b", q, re.I):
        sys.exit("read-only: SELECT only")
    cur = db.execute(q)
    for r in cur.fetchmany(a.limit):
        print(" | ".join(str(x) for x in r))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("find"); p.add_argument("query", nargs="+"); p.add_argument("--module"); p.add_argument("--limit", type=int, default=15); p.set_defaults(f=cmd_find)
    p = sp.add_parser("table"); p.add_argument("name"); p.add_argument("--max-fields", type=int, default=80); p.add_argument("--max-in", type=int, default=30); p.add_argument("--all-inferred", action="store_true"); p.set_defaults(f=cmd_table)
    p = sp.add_parser("fields"); p.add_argument("name"); p.add_argument("--grep"); p.set_defaults(f=cmd_fields)
    p = sp.add_parser("field"); p.add_argument("name"); p.set_defaults(f=cmd_field)
    p = sp.add_parser("func"); p.add_argument("query", nargs="+"); p.add_argument("--limit", type=int, default=10); p.set_defaults(f=cmd_func)
    p = sp.add_parser("join"); p.add_argument("a"); p.add_argument("b"); p.add_argument("--max-depth", type=int, default=6); p.add_argument("--hub-degree", type=int, default=60); p.set_defaults(f=cmd_join)
    p = sp.add_parser("module"); p.add_argument("name", nargs="?"); p.set_defaults(f=cmd_module)
    p = sp.add_parser("menu"); p.add_argument("query", nargs="+"); p.add_argument("--limit", type=int, default=20); p.set_defaults(f=cmd_menu)
    p = sp.add_parser("type"); p.add_argument("name"); p.set_defaults(f=cmd_type)
    p = sp.add_parser("diff"); p.add_argument("name"); p.set_defaults(f=cmd_diff)
    p = sp.add_parser("text"); p.add_argument("query", nargs="+"); p.add_argument("--section"); p.add_argument("--include-diffs", action="store_true"); p.add_argument("--limit", type=int, default=10); p.set_defaults(f=cmd_text)
    p = sp.add_parser("sql"); p.add_argument("query", nargs="+"); p.add_argument("--limit", type=int, default=50); p.set_defaults(f=cmd_sql)
    a = ap.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
