#!/usr/bin/env python3
"""
Build the Sage X3 table-finder databases from an EXTRACTED X3 help CHM.

Usage:
    7z x X3_help.chm -oX3_help_extracted
    python build_index.py X3_help_extracted  OUT_DIR

Outputs (in OUT_DIR):
    x3_core.db      structured data: tables, keys, fields, joins, functions, menus, ...
    x3_fulltext.db  every page's full text with an FTS5 index (optional layer)
    coverage.json   how many pages of each kind were parsed
"""
import os, re, sys, json, sqlite3, collections
from multiprocessing import Pool
from lxml import html

SECTIONS = ["MCD", "FCT", "OBJ", "FLD", "MODEL", "L4G", "INSTALLATION", "CONSOLE"]
LINK_RE = re.compile(r"\[(\w+)\](\w+)")


def norm(s):
    return " ".join((s or "").split())


def cell_text(c):
    return norm(" ".join(c.itertext()))


def parse_page(args):
    section, path = args
    rel = os.path.basename(path)
    try:
        raw = open(path, "rb").read().decode("utf-8", errors="replace")
        doc = html.fromstring(raw)
    except Exception as e:  # pragma: no cover
        return {"section": section, "file": rel, "error": str(e)}
    for bad in doc.xpath("//script|//style"):
        bad.drop_tree()
    title = ""
    h1 = doc.xpath("//h1")
    if h1:
        title = cell_text(h1[0])
    if not title:
        t = doc.xpath("//title")
        title = cell_text(t[0]) if t else ""
    crumb = ""
    el = doc.xpath('//*[@id="topNBPath"]')
    if el:
        crumb = cell_text(el[0])
        crumb = re.sub(r"\s*Display all.*$", "", crumb)
        crumb = crumb.replace(" > ", " > ")
    kw = doc.xpath('//meta[@name="keywords"]/@content')
    ds = doc.xpath('//meta[@name="description"]/@content')
    # tables (skip the open/close widget)
    tables = []
    for t in doc.xpath('//table[not(@id="topTabOpen")]'):
        rows = []
        for tr in t.xpath(".//tr"):
            cells = [cell_text(c) for c in tr.xpath("./th|./td")]
            if any(cells):
                rows.append(cells)
        if rows:
            tables.append(rows)
    # links to table pages
    refs = set()
    for href in doc.xpath("//a/@href"):
        m = re.match(r"^(?:\.\./)?MCD/([A-Za-z0-9_]+)\.htm$", href, re.I)
        if m:
            refs.add(m.group(1).upper())
    for bad in doc.xpath('//*[@id="topNavBar" or @id="linkList"]'):
        bad.drop_tree()
    body = norm(" ".join(doc.itertext()))
    body = re.sub(r"\s*©\s*Sage 1999-2012\s*$", "", body)
    return {
        "section": section, "file": rel, "code": os.path.splitext(rel)[0].upper(),
        "title": title, "crumb": crumb,
        "keywords": norm(kw[0]) if kw else "", "description": norm(ds[0]) if ds else "",
        "tables": tables, "refs": sorted(refs), "body": body,
    }


def is_hdr(row, *names):
    return len(row) >= len(names) and all(row[i].lower().startswith(n.lower()) for i, n in enumerate(names))


def main(src, out):
    os.makedirs(out, exist_ok=True)
    jobs = []
    for sec in SECTIONS:
        d = os.path.join(src, sec)
        for f in sorted(os.listdir(d)):
            if f.lower().endswith(".htm"):
                jobs.append((sec, os.path.join(d, f)))
    print("pages to parse:", len(jobs))
    with Pool() as p:
        pages = p.map(parse_page, jobs, chunksize=50)
    errs = [x for x in pages if "error" in x]
    pages = [x for x in pages if "error" not in x]
    print("parsed", len(pages), "errors", len(errs))

    core_path = os.path.join(out, "x3_core.db")
    ft_path = os.path.join(out, "x3_fulltext.db")
    for pth in (core_path, ft_path):
        if os.path.exists(pth):
            os.remove(pth)
    db = sqlite3.connect(core_path)
    c = db.cursor()
    c.executescript("""
    CREATE TABLE tables(name TEXT PRIMARY KEY, abbrev TEXT, description TEXT, module TEXT,
        activity TEXT, page TEXT, crumb TEXT, in_v145 TEXT, in_v53 TEXT);
    CREATE TABLE table_keys(tbl TEXT, key TEXT, segments TEXT, duplicates TEXT, activity TEXT);
    CREATE TABLE table_fields(tbl TEXT, field TEXT, title TEXT, dim TEXT, type TEXT, length TEXT,
        menu TEXT, link_expr TEXT, cancel TEXT, act TEXT);
    CREATE TABLE links(from_tbl TEXT, from_field TEXT, to_abbrev TEXT, to_tbl TEXT, to_field TEXT,
        expr TEXT, cancel TEXT);
    CREATE TABLE datatypes(code TEXT PRIMARY KEY, title TEXT, linked_object TEXT, linked_table TEXT,
        internal_type TEXT, format TEXT, menu_no TEXT, page TEXT);
    CREATE TABLE menus(no TEXT, title TEXT, module TEXT, page TEXT);
    CREATE TABLE menu_values(no TEXT, value TEXT, text TEXT);
    CREATE TABLE functions(code TEXT PRIMARY KEY, title TEXT, crumb TEXT, intro TEXT, page TEXT);
    CREATE TABLE function_tables(func TEXT, tbl TEXT, abbrev TEXT, description TEXT);
    CREATE TABLE page_table_refs(section TEXT, page TEXT, title TEXT, tbl TEXT);
    CREATE TABLE field_help(field TEXT, text TEXT);
    CREATE TABLE objects(code TEXT, section TEXT, title TEXT, crumb TEXT, description TEXT, keywords TEXT, intro TEXT);
    CREATE TABLE version_diffs(tbl TEXT, versions TEXT, text TEXT, page TEXT);
    CREATE TABLE misc_tables(no TEXT, description TEXT, module TEXT, dependent TEXT, alpha1 TEXT,
        alpha2 TEXT, num1 TEXT, num2 TEXT);
    CREATE TABLE module_pages(module TEXT, page TEXT, title TEXT);
    CREATE TABLE inferred_links(parent TEXT, child TEXT, join_cols TEXT, relation TEXT, confidence TEXT, reason TEXT);
    """)

    by_sec = collections.Counter()
    table_rows = {}
    atb0_rows = []
    abbrev_map = collections.defaultdict(list)
    # ---------------- MCD ----------------
    for pg in pages:
        by_sec[pg["section"]] += 1
        if pg["section"] != "MCD":
            continue
        code, T = pg["code"], pg["tables"]
        # master listing pages (ATB_n)
        if code.startswith("ATB_") and T and is_hdr(T[0][0], "Table"):
            mod = re.sub(r"^.*Module\s+", "", pg["title"]).strip() or pg["title"]
            c.execute("INSERT INTO module_pages VALUES(?,?,?)", (mod, pg["file"], pg["title"]))
            if code == "ATB_0":
                for r in T[0][1:]:
                    if len(r) >= 7:
                        table_rows[r[0]] = (r[1], r[2])  # v145, v53 flags
                        atb0_rows.append(r)
            continue
        # misc tables
        if code == "ADI_0" and T:
            for r in T[0][1:]:
                if len(r) >= 3:
                    r = r + [""] * (9 - len(r))
                    c.execute("INSERT INTO misc_tables VALUES(?,?,?,?,?,?,?,?)", tuple(r[:8]))
            continue
        # version diffs
        if code.startswith(("ATD_", "AT3_")):
            m = re.search(r"Table\s+(\w+)\s+\[(\w+)\]", pg["body"])
            v = re.search(r"Version differences\s*:\s*(.+?)\s+Modified", pg["body"])
            c.execute("INSERT INTO version_diffs VALUES(?,?,?,?)",
                      (m.group(1) if m else code.split("_", 1)[1], v.group(1) if v else code[:3],
                       pg["body"][:4000], pg["file"]))
            continue
        # data type pages (ATY_x)
        if code.startswith("ATY_") and T and is_hdr(T[0][0], "Linked object"):
            row = (T[0][1] + [""] * 6)[:6] if len(T[0]) > 1 else [""] * 6
            c.execute("INSERT OR REPLACE INTO datatypes VALUES(?,?,?,?,?,?,?,?)",
                      (code[4:], pg["title"], row[0], row[1], row[2], row[3], row[4], pg["file"]))
            continue
        # local menu pages (MENnnnn)
        if code.startswith("MEN") and T and is_hdr(T[0][0], "Local menu"):
            mod = pg["crumb"].split(">")[1].strip() if ">" in pg["crumb"] else ""
            r = (T[0][1] + [""] * 5)[:5] if len(T[0]) > 1 else [""] * 5
            c.execute("INSERT INTO menus VALUES(?,?,?,?)", (r[0], r[1], mod, pg["file"]))
            for t2 in T[1:]:
                if is_hdr(t2[0], "Number", "Text"):
                    for vr in t2[1:]:
                        if len(vr) >= 2:
                            c.execute("INSERT INTO menu_values VALUES(?,?,?)", (r[0], vr[0], vr[1]))
            continue
        # real table pages
        hit = None
        for t in T:
            if is_hdr(t[0], "Table", "Abbreviation", "Description", "Module"):
                hit = t
                break
        fld = None
        for t in T:
            if is_hdr(t[0], "Field", "Normal title"):
                fld = t
        if hit and len(hit) > 1 and fld is not None:
            name, abbr, desc, mod = (hit[1] + [""] * 5)[:4]
            act = hit[1][4] if len(hit[1]) > 4 else ""
            v145, v53 = table_rows.get(name, ("", ""))
            c.execute("INSERT OR REPLACE INTO tables VALUES(?,?,?,?,?,?,?,?,?)",
                      (name, abbr, desc, mod, act, pg["file"], pg["crumb"], v145, v53))
            abbrev_map[abbr].append(name)
            for t in T:
                if is_hdr(t[0], "Key", "Description"):
                    for r in t[1:]:
                        r = (r + [""] * 4)[:4]
                        c.execute("INSERT INTO table_keys VALUES(?,?,?,?,?)", (name, *r))
            for r in fld[1:]:
                r = (r + [""] * 9)[:9]
                c.execute("INSERT INTO table_fields VALUES(?,?,?,?,?,?,?,?,?,?)", (name, *r))
    # stubs: tables listed in the master dictionary (ATB_0) that have no detail page in this help file
    have = {r[0] for r in c.execute("SELECT name FROM tables")}
    for r in atb0_rows:
        if r[0] not in have:
            c.execute("INSERT INTO tables VALUES(?,?,?,?,?,?,?,?,?)",
                      (r[0], r[3], r[4], r[5], r[6], "", "NO DETAIL PAGE in help (listed in dictionary only)", r[1], r[2]))
            abbrev_map[r[3]].append(r[0])
    db.commit()

    # resolve foreign-key style links
    rows = c.execute("SELECT tbl, field, link_expr, cancel FROM table_fields WHERE link_expr<>''").fetchall()
    for tbl, field, expr, cancel in rows:
        m = LINK_RE.findall(expr)
        if not m:
            continue
        to_abbrev, to_field = m[0]
        tos = abbrev_map.get(to_abbrev, [])
        to_tbl = tos[0] if len(tos) == 1 else (",".join(tos) if tos else "")
        c.execute("INSERT INTO links VALUES(?,?,?,?,?,?,?)", (tbl, field, to_abbrev, to_tbl, to_field, expr, cancel))
    db.commit()
    known_tables = {r[0] for r in c.execute("SELECT name FROM tables")}

    # ---- inferred parent/child joins from the X3 key convention:
    # a child's primary key starts with the parent's primary key (e.g. SORDERQ SOQ0 = SOHNUM+SOPLIN+SOQSEQ,
    # SORDER SOH0 = SOHNUM). The help file does not state these as link expressions.
    prim = {}
    for tbl, key, seg, dup in c.execute("SELECT tbl, key, segments, duplicates FROM table_keys ORDER BY rowid"):
        segs = [x.strip() for x in re.split(r"[+]", seg) if x.strip()]
        if tbl not in prim or (dup == "No" and key.endswith("0") and not prim[tbl][2]):
            prim[tbl] = (key, segs, dup == "No" and key.endswith("0"))
    mod_of = dict(c.execute("SELECT name, module FROM tables"))
    desc_of = dict(c.execute("SELECT name, description FROM tables"))
    by_first = collections.defaultdict(list)
    for t, (k, segs, _) in prim.items():
        if segs:
            by_first[segs[0]].append(t)
    inferred = []
    for a, (ka, sa, okA) in prim.items():
        if not sa or not okA:
            continue
        cands = [b for b in by_first.get(sa[0], []) if b != a]
        kids = []
        for b in cands:
            sb = prim[b][1]
            if sb[: len(sa)] == sa:
                kids.append(b)
        for b in kids:
            sb = prim[b][1]
            rel = "1:N (child/detail)" if len(sb) > len(sa) else "1:1 (same key)"
            name_rel = b.startswith(a) or a.startswith(b)
            if name_rel:
                conf, why = "high", "child key starts with parent key + table-name prefix"
            elif len(sa) >= 2:
                conf, why = "medium", "child primary key starts with parent primary key (multi-segment)"
            elif len(kids) <= 12 and mod_of.get(a) == mod_of.get(b):
                conf, why = "medium", "child primary key starts with parent key, same module"
            else:
                conf, why = "low", "single generic key segment shared"
            inferred.append((a, b, "+".join(sa), rel, conf, why))
    c.executemany("INSERT INTO inferred_links VALUES(?,?,?,?,?,?)", inferred)
    c.execute("CREATE INDEX i_il1 ON inferred_links(parent)")
    c.execute("CREATE INDEX i_il2 ON inferred_links(child)")
    db.commit()

    # ---------------- other sections ----------------
    for pg in pages:
        sec, code = pg["section"], pg["code"]
        T = pg["tables"]
        for ref in pg["refs"]:
            if ref in known_tables and sec != "MCD":
                c.execute("INSERT INTO page_table_refs VALUES(?,?,?,?)", (sec, pg["file"], pg["title"], ref))
        if sec == "FLD":
            c.execute("INSERT INTO field_help VALUES(?,?)", (code, pg["body"]))
        elif sec == "FCT":
            intro = pg["body"][:700]
            c.execute("INSERT OR REPLACE INTO functions VALUES(?,?,?,?,?)",
                      (code, pg["title"], pg["crumb"], intro, pg["file"]))
            for t in T:
                if is_hdr(t[0], "Table", "Table description"):
                    for r in t[1:]:
                        m = re.match(r"^(\w+)\s*\[(\w+)\]", r[0])
                        if m:
                            c.execute("INSERT INTO function_tables VALUES(?,?,?,?)",
                                      (code, m.group(1), m.group(2), r[1] if len(r) > 1 else ""))
        if sec in ("OBJ", "MODEL", "L4G", "INSTALLATION", "CONSOLE") or sec == "FCT":
            c.execute("INSERT INTO objects VALUES(?,?,?,?,?,?,?)",
                      (code, sec, pg["title"], pg["crumb"], pg["description"], pg["keywords"], pg["body"][:500]))
    db.commit()
    for idx in [
        "CREATE INDEX i_tf ON table_fields(field)", "CREATE INDEX i_tf2 ON table_fields(tbl)",
        "CREATE INDEX i_lk ON links(from_tbl)", "CREATE INDEX i_lk2 ON links(to_tbl)",
        "CREATE INDEX i_ft ON function_tables(tbl)", "CREATE INDEX i_ft2 ON function_tables(func)",
        "CREATE INDEX i_tk ON table_keys(tbl)", "CREATE INDEX i_ptr ON page_table_refs(tbl)",
        "CREATE INDEX i_tab ON tables(abbrev)", "CREATE INDEX i_fh ON field_help(field)",
        "CREATE INDEX i_mv ON menu_values(no)",
    ]:
        c.execute(idx)
    # FTS over tables / fields / functions
    c.executescript("""
    CREATE VIRTUAL TABLE tables_fts USING fts5(name, abbrev, description, module, fields, tokenize='porter unicode61');
    CREATE VIRTUAL TABLE fields_fts USING fts5(tbl, field, title, tokenize='porter unicode61');
    CREATE VIRTUAL TABLE functions_fts USING fts5(code, title, crumb, intro, tokenize='porter unicode61');
    CREATE VIRTUAL TABLE fieldhelp_fts USING fts5(field, text, tokenize='porter unicode61');
    """)
    c.execute("""INSERT INTO tables_fts SELECT t.name, t.abbrev, t.description, t.module,
        (SELECT group_concat(field||' '||title, ' ; ') FROM table_fields f WHERE f.tbl=t.name) FROM tables t""")
    c.execute("INSERT INTO fields_fts SELECT tbl, field, title FROM table_fields")
    c.execute("INSERT INTO functions_fts SELECT code, title, crumb, intro FROM functions")
    c.execute("INSERT INTO fieldhelp_fts SELECT field, text FROM field_help")
    db.commit()
    stats = {k: c.execute(f"SELECT count(*) FROM {k}").fetchone()[0] for k in
             ["tables", "table_keys", "table_fields", "links", "datatypes", "menus", "menu_values", "functions",
              "function_tables", "page_table_refs", "field_help", "objects", "version_diffs", "misc_tables", "inferred_links"]}
    db.execute("VACUUM")
    db.close()

    # ---------------- full text DB ----------------
    ft = sqlite3.connect(ft_path)
    ft.executescript("""
    CREATE TABLE pages(id INTEGER PRIMARY KEY, section TEXT, file TEXT, code TEXT, title TEXT, crumb TEXT,
                       keywords TEXT, description TEXT, body TEXT);
    """)
    ft.executemany("INSERT INTO pages(section,file,code,title,crumb,keywords,description,body) VALUES(?,?,?,?,?,?,?,?)",
                   [(p["section"], p["file"], p["code"], p["title"], p["crumb"], p["keywords"], p["description"], p["body"])
                    for p in pages if p["section"] != "FLD"])
    ft.executescript("""
    CREATE VIRTUAL TABLE pages_fts USING fts5(title, crumb, keywords, description, body,
        content='pages', content_rowid='id', tokenize='porter unicode61');
    INSERT INTO pages_fts(rowid,title,crumb,keywords,description,body)
        SELECT id,title,crumb,keywords,description,body FROM pages;
    """)
    ft.commit()
    ft.execute("VACUUM")
    ft.close()
    cov = {"pages_parsed": len(pages), "errors": [e["file"] for e in errs], "by_section": dict(by_sec), "rows": stats}
    json.dump(cov, open(os.path.join(out, "coverage.json"), "w"), indent=1)
    print(json.dumps(cov, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
