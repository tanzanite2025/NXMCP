"""Local SQLite FTS5 API documentation indexer for Siemens NX managed XML docs.

Automatically indexes <UGII_BASE_DIR>/NXBIN/managed/NXOpen*.xml (zero heavy ML deps)
so any AI tool can query exact class, method, property, and enum signatures for the
exact NX version installed on this machine.
"""
import hashlib
import json
import os
import sqlite3
import xml.etree.ElementTree as ET


def find_nx_base_dir(explicit_dir=None):
    """Locate Siemens NX installation across explicit path, env vars, and common Windows drives."""
    candidates = []
    if explicit_dir:
        candidates.append(explicit_dir)
    env_dir = os.environ.get("UGII_BASE_DIR")
    if env_dir:
        candidates.append(env_dir)

    for drive in ("E:", "C:", "D:", "F:"):
        siemens_root = os.path.join(drive + os.sep, "Program Files", "Siemens")
        if os.path.isdir(siemens_root):
            try:
                subdirs = sorted(
                    (
                        os.path.join(siemens_root, name)
                        for name in os.listdir(siemens_root)
                        if name.upper().startswith("NX") and os.path.isdir(os.path.join(siemens_root, name))
                    ),
                    reverse=True,
                )
                candidates.extend(subdirs)
            except OSError:
                pass

    for cand in candidates:
        managed = os.path.join(cand, "NXBIN", "managed")
        if os.path.isdir(managed) and os.path.exists(os.path.join(managed, "NXOpen.dll")):
            return os.path.abspath(cand)

    raise FileNotFoundError(
        "[CRITICAL] Could not locate Siemens NX installation (expected <NX>/NXBIN/managed/NXOpen.dll). "
        "Set UGII_BASE_DIR or pass nx_base_dir explicitly."
    )


def _clean_text(node):
    if node is None:
        return ""
    return " ".join("".join(node.itertext()).split())


def _parse_member_name(raw_name):
    if ":" not in raw_name:
        return "", raw_name, raw_name, ""
    kind, rest = raw_name.split(":", 1)
    if "(" in rest:
        base, params = rest.split("(", 1)
        params = "(" + params
    else:
        base, params = rest, ""
    short_name = base.rsplit(".", 1)[-1] if "." in base else base
    return kind, base, short_name, params


def _db_path_for_nx(nx_base_dir, cache_dir):
    os.makedirs(cache_dir, exist_ok=True)
    managed = os.path.join(nx_base_dir, "NXBIN", "managed")
    xml_files = sorted(
        f for f in os.listdir(managed) if f.startswith("NXOpen") and f.lower().endswith(".xml")
    )
    if not xml_files:
        raise FileNotFoundError(f"[CRITICAL] No NXOpen*.xml docs found under {managed}")
    sig_src = nx_base_dir + "|" + "|".join(
        f"{f}:{int(os.path.getmtime(os.path.join(managed, f)))}:{os.path.getsize(os.path.join(managed, f))}"
        for f in xml_files
    )
    digest = hashlib.sha1(sig_src.encode("utf-8")).hexdigest()[:12]
    return os.path.join(cache_dir, f"nx_api_{digest}.db"), [os.path.join(managed, f) for f in xml_files]


def ensure_api_index(nx_base_dir=None, cache_dir=None):
    """Build (if needed) and return path to SQLite FTS5 API database for installed NX."""
    resolved_nx = find_nx_base_dir(nx_base_dir)
    if cache_dir is None:
        cache_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")
    db_path, xml_paths = _db_path_for_nx(resolved_nx, cache_dir)
    if os.path.exists(db_path):
        con = sqlite3.connect(db_path)
        try:
            row = con.execute("SELECT value FROM meta WHERE key='complete'").fetchone()
            if row and row[0] == "1":
                con.close()
                return db_path, resolved_nx
        except sqlite3.Error:
            pass
        con.close()
        os.remove(db_path)

    tmp_db = db_path + ".tmp"
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    con = sqlite3.connect(tmp_db)
    try:
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        con.execute(
            """
            CREATE TABLE members (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                full_name TEXT NOT NULL,
                short_name TEXT NOT NULL,
                signature TEXT NOT NULL,
                summary TEXT NOT NULL,
                remarks TEXT NOT NULL,
                params_json TEXT NOT NULL,
                returns_doc TEXT NOT NULL,
                source_xml TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE VIRTUAL TABLE members_fts USING fts5(
                short_name,
                full_name,
                signature,
                summary,
                remarks,
                content='members',
                content_rowid='id',
                tokenize='unicode61 tokenchars _'
            )
            """
        )

        rows = []
        for xml_path in xml_paths:
            src_name = os.path.basename(xml_path)
            tree = ET.parse(xml_path)
            for member in tree.findall(".//member"):
                raw_name = member.attrib.get("name", "")
                if not raw_name:
                    continue
                kind, full_name, short_name, params_sig = _parse_member_name(raw_name)
                signature = full_name + params_sig
                summary = _clean_text(member.find("summary"))
                remarks = _clean_text(member.find("remarks"))[:1200]
                returns_doc = _clean_text(member.find("returns"))
                params_list = [
                    {"name": p.attrib.get("name", ""), "desc": _clean_text(p)}
                    for p in member.findall("param")
                ]
                rows.append(
                    (
                        kind,
                        full_name,
                        short_name,
                        signature,
                        summary,
                        remarks,
                        json.dumps(params_list, ensure_ascii=False),
                        returns_doc,
                        src_name,
                    )
                )

        con.executemany(
            """
            INSERT INTO members (kind, full_name, short_name, signature, summary, remarks, params_json, returns_doc, source_xml)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        con.execute("INSERT INTO members_fts(members_fts) VALUES('rebuild')")
        con.execute("CREATE INDEX idx_members_short ON members(short_name)")
        con.execute("CREATE INDEX idx_members_full ON members(full_name)")
        con.execute("INSERT INTO meta(key, value) VALUES ('nx_base_dir', ?)", (resolved_nx,))
        con.execute("INSERT INTO meta(key, value) VALUES ('member_count', ?)", (str(len(rows)),))
        con.execute("INSERT INTO meta(key, value) VALUES ('complete', '1')")
        con.commit()
    finally:
        con.close()

    os.replace(tmp_db, db_path)
    return db_path, resolved_nx


def lookup_api(query, kind=None, limit=12, nx_base_dir=None, cache_dir=None):
    """Query exact NXOpen / NXOpen.UF / NXOpenUI signatures and summaries from local XML docs."""
    if not query or not query.strip():
        raise ValueError("[CRITICAL] lookup_api requires a non-empty query string")

    db_path, resolved_nx = ensure_api_index(nx_base_dir=nx_base_dir, cache_dir=cache_dir)
    q = query.strip()
    limit = max(1, min(int(limit), 50))
    kind_filter = kind.strip().upper() if kind else None

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        results = []
        seen_ids = set()

        # 1. Exact / suffix / prefix matches on full_name or short_name first
        like_pat = f"%{q}%"
        sql_exact = """
            SELECT * FROM members
            WHERE (short_name = ? OR full_name = ? OR full_name LIKE ? OR signature LIKE ?)
        """
        params_exact = [q, q, f"%{q}", like_pat]
        if kind_filter:
            sql_exact += " AND kind = ?"
            params_exact.append(kind_filter)
        sql_exact += " ORDER BY (short_name = ?) DESC, (full_name LIKE ?) DESC, LENGTH(full_name) ASC LIMIT ?"
        params_exact.extend([q, f"%{q}", limit])

        for r in con.execute(sql_exact, params_exact):
            seen_ids.add(r["id"])
            results.append(dict(r))

        # 2. FTS5 ranked fallback to fill remaining slots
        if len(results) < limit:
            tokens = [t.strip('"*()[].,:') for t in q.replace(".", " ").split() if t.strip('"*()[].,:')]
            if tokens:
                fts_q = " AND ".join(f'"{t}"*' for t in tokens)
                sql_fts = """
                    SELECT m.* FROM members_fts
                    JOIN members m ON m.id = members_fts.rowid
                    WHERE members_fts MATCH ?
                """
                params_fts = [fts_q]
                if kind_filter:
                    sql_fts += " AND m.kind = ?"
                    params_fts.append(kind_filter)
                sql_fts += " ORDER BY bm25(members_fts) LIMIT ?"
                params_fts.append(limit * 2)
                for r in con.execute(sql_fts, params_fts):
                    if r["id"] not in seen_ids:
                        seen_ids.add(r["id"])
                        results.append(dict(r))
                        if len(results) >= limit:
                            break

        formatted = []
        for row in results[:limit]:
            formatted.append(
                {
                    "kind": row["kind"],
                    "signature": row["signature"],
                    "summary": row["summary"],
                    "params": json.loads(row["params_json"]),
                    "returns": row["returns_doc"],
                    "remarks": row["remarks"][:500],
                    "source": row["source_xml"],
                }
            )
        return {"nx_base_dir": resolved_nx, "query": q, "count": len(formatted), "matches": formatted}
    finally:
        con.close()


if __name__ == "__main__":
    import sys
    q_arg = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else "UFModl.AskBoundingBoxExact"
    print(json.dumps(lookup_api(q_arg, limit=6), ensure_ascii=False, indent=2))
