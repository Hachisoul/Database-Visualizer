#!/usr/bin/env python3
"""
sql_parser.py - Find SQL inside any code or text file and extract
tables, columns and the relationships between them.

Works with plain .sql/.txt files and with SQL embedded in source code
(Python, Java, C#, PHP, JavaScript, VB, ...), including SQL split over
several concatenated string literals.

Relationships found:
  * foreign_key - from CREATE TABLE ... REFERENCES / FOREIGN KEY and
                  ALTER TABLE ... ADD FOREIGN KEY
  * join        - from JOIN ... ON a.x = b.y (and USING (col))
  * where       - implicit joins: FROM a, b WHERE a.x = b.y

Pure standard library, so it can later be packaged as a single .exe.

Usage:
  python sql_parser.py FILE [FILE ...]          # readable report
  python sql_parser.py FILE --json              # JSON (for the diagram step)
  python sql_parser.py FILE --json -o out.json  # JSON written to a file
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field, asdict

# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class Table:
    name: str
    columns: dict = field(default_factory=dict)   # lower name -> display name
    column_types: dict = field(default_factory=dict)  # lower name -> type
    primary_keys: set = field(default_factory=set)  # lower names
    defined: bool = False          # seen in a CREATE TABLE
    sources: set = field(default_factory=set)      # "file:line"

    def add_column(self, col: str, ctype: str | None = None):
        key = col.lower()
        self.columns.setdefault(key, col)
        if ctype and key not in self.column_types:
            self.column_types[key] = ctype


@dataclass
class Relationship:
    from_table: str
    from_columns: list
    to_table: str
    to_columns: list
    kind: str            # foreign_key | join | where
    join_type: str = ""  # INNER / LEFT / ... for joins
    source: str = ""     # "file:line"

    def key(self):
        a = (self.from_table.lower(), tuple(c.lower() for c in self.from_columns))
        b = (self.to_table.lower(), tuple(c.lower() for c in self.to_columns))
        if self.kind != "foreign_key":      # joins have no direction
            a, b = sorted([a, b])
        return (a, b, self.kind)


class Schema:
    def __init__(self):
        self.tables: dict[str, Table] = {}
        self.relationships: list[Relationship] = []
        self._rel_keys: set = set()
        self.statements = 0

    def table(self, name: str) -> Table:
        key = name.lower()
        if key not in self.tables:
            self.tables[key] = Table(name)
        return self.tables[key]

    def add_relationship(self, rel: Relationship):
        k = rel.key()
        if k in self._rel_keys:
            return
        self._rel_keys.add(k)
        self.relationships.append(rel)

    def to_dict(self):
        tables = []
        for t in sorted(self.tables.values(), key=lambda t: t.name.lower()):
            tables.append({
                "name": t.name,
                "defined": t.defined,
                "columns": [
                    {
                        "name": disp,
                        "type": t.column_types.get(k),
                        "primary_key": k in t.primary_keys,
                    }
                    for k, disp in t.columns.items()
                ],
                "sources": sorted(t.sources),
            })
        return {
            "statements_parsed": self.statements,
            "tables": tables,
            "relationships": [asdict(r) for r in self.relationships],
        }


# --------------------------------------------------------------------------
# Step A: find SQL text inside a file
# --------------------------------------------------------------------------

SQL_START = re.compile(
    r"\b(SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM|CREATE\s+(?:OR\s+REPLACE\s+)?"
    r"(?:TEMP(?:ORARY)?\s+)?(?:TABLE|VIEW)|ALTER\s+TABLE|WITH)\b",
    re.IGNORECASE,
)
SQL_HINT = re.compile(
    r"\b(SELECT\b.*\bFROM|INSERT\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM|"
    r"CREATE\s+(?:\w+\s+)?TABLE|ALTER\s+TABLE|JOIN\b.*\bON)\b",
    re.IGNORECASE | re.DOTALL,
)

# String literals in common languages. Order matters: long forms first.
STRING_LITERAL = re.compile(
    r'(?P<tdq>[rRbBuUfF]{0,2}""".*?""")'           # Python/Java/Kotlin """..."""
    r"|(?P<tsq>[rRbBuUfF]{0,2}'''.*?''')"           # Python '''...'''
    r'|(?P<verb>@"(?:[^"]|"")*")'                   # C# verbatim @"..."
    r'|(?P<bt>`(?:\\.|[^`\\])*`)'                   # JS template / Go raw
    r'|(?P<dq>[rRbBuUfFL]{0,2}"(?:\\.|[^"\\\n])*")'  # "..."
    r"|(?P<sq>[rRbBuUfF]{0,2}'(?:\\.|[^'\\\n])*')",  # '...'
    re.DOTALL,
)

# What may sit between two literals that are glued together into one query:
#   "SELECT ..." + "FROM ..."     (Java, C#, JS)
#   "SELECT ..." . "FROM ..."     (PHP)
#   "SELECT ..." & "FROM ..."     (VB)
#   "SELECT ..."  "FROM ..."      (Python/C implicit concatenation)
#   sql += "..." / sql = sql + "..." / .Append("...")  on following lines
GLUE = re.compile(
    r'''^(?:\s|[+&.(),\\_]|\bsql\w*\b|\bquery\w*\b|\bq\b|\bs\b|=|\+=|&=|\.=|
           \bAppend(?:Line)?\b|\bappend\b|\bconcat\b|\bsb\b|\bbuilder\b|;)*$''',
    re.IGNORECASE | re.VERBOSE,
)


def _literal_body(text: str) -> str:
    """Strip prefixes and quotes from a matched string literal."""
    t = text.lstrip("rRbBuUfFL@")
    for q in ('"""', "'''", '"', "'", "`"):
        if t.startswith(q) and t.endswith(q) and len(t) >= 2 * len(q):
            body = t[len(q):-len(q)]
            return body.replace("\\n", "\n").replace("\\t", " ")
    return t


@dataclass
class SqlChunk:
    text: str
    line: int   # line number in the file where the chunk starts


def find_sql_chunks(content: str, filename: str) -> list[SqlChunk]:
    ext = os.path.splitext(filename)[1].lower()
    chunks: list[SqlChunk] = []

    # 1) SQL inside string literals, gluing concatenated pieces together.
    groups: list[list[re.Match]] = []
    prev_end = None
    for m in STRING_LITERAL.finditer(content):
        between = content[prev_end:m.start()] if prev_end is not None else None
        if groups and between is not None and GLUE.match(between) and between.count("\n") <= 3:
            groups[-1].append(m)
        else:
            groups.append([m])
        prev_end = m.end()

    for g in groups:
        text = " ".join(_literal_body(m.group(0)) for m in g)
        if SQL_HINT.search(text):
            line = content.count("\n", 0, g[0].start()) + 1
            chunks.append(SqlChunk(text, line))

    # 2) Raw SQL files (or files where no SQL was found in strings):
    #    treat the whole file as SQL text.
    if ext in (".sql", ".txt", ".ddl", ".psql", ".hql") or not chunks:
        if SQL_HINT.search(content):
            chunks.append(SqlChunk(content, 1))

    return chunks


# --------------------------------------------------------------------------
# Step B: split SQL text into statements
# --------------------------------------------------------------------------

def strip_sql_comments(sql: str) -> str:
    """Remove -- and /* */ comments but keep newlines (for line numbers)."""
    sql = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), sql, flags=re.DOTALL)
    sql = re.sub(r"--[^\n]*", "", sql)
    sql = re.sub(r"(?m)^\s*#[^\n]*", "", sql)   # MySQL '#' comments / code comments
    return sql


def split_statements(chunk: SqlChunk) -> list[tuple[str, int]]:
    """Return (statement, line) pairs. Statements start at an SQL keyword."""
    sql = strip_sql_comments(chunk.text)
    out = []
    pos = 0
    for piece in re.split(r";", sql):
        start = SQL_START.search(piece)
        if start:
            stmt = piece[start.start():].strip()
            line = chunk.line + sql.count("\n", 0, pos + start.start())
            if stmt:
                out.append((stmt, line))
        pos += len(piece) + 1
    return out


# --------------------------------------------------------------------------
# Step C: parse statements
# --------------------------------------------------------------------------

IDENT = r'(?:\[[^\]]+\]|"[^"]+"|`[^`]+`|[A-Za-z_#@][\w$#@]*)'
QNAME = rf"{IDENT}(?:\s*\.\s*{IDENT}){{0,2}}"      # db.schema.table

SQL_KEYWORDS = {
    "select", "from", "where", "join", "inner", "left", "right", "full", "outer",
    "cross", "on", "using", "group", "order", "by", "having", "limit", "offset",
    "union", "all", "as", "and", "or", "not", "in", "exists", "set", "values",
    "into", "natural", "lateral", "with", "fetch", "for", "window", "qualify",
    "case", "when", "then", "else", "end", "is", "null", "like", "between",
    "returning", "top", "distinct", "apply", "pivot", "unpivot", "except",
    "intersect", "straight_join", "nolock", "dual",
}


def clean_ident(name: str) -> str:
    parts = [p.strip().strip('[]"`') for p in re.split(r"\s*\.\s*", name.strip())]
    return ".".join(p for p in parts if p)


def short_name(name: str) -> str:
    return name.split(".")[-1]


def split_top_level(s: str, sep: str = ",") -> list[str]:
    parts, depth, cur = [], 0, []
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur))
    return parts


def matching_paren(s: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(s)):
        if s[i] == "(":
            depth += 1
        elif s[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return len(s)


def col_list(s: str) -> list[str]:
    return [clean_ident(c) for c in s.split(",") if c.strip()]


class StatementParser:
    def __init__(self, schema: Schema, source: str):
        self.schema = schema
        self.source = source

    # ---- CREATE TABLE ---------------------------------------------------
    CREATE_RE = re.compile(
        rf"CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP(?:ORARY)?\s+)?"
        rf"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{QNAME})\s*\(",
        re.IGNORECASE,
    )
    REF_RE = re.compile(
        rf"REFERENCES\s+(?P<table>{QNAME})\s*(?:\((?P<cols>[^)]*)\))?", re.IGNORECASE)
    FK_RE = re.compile(
        rf"FOREIGN\s+KEY\s*(?:{IDENT}\s*)?\((?P<cols>[^)]*)\)\s*REFERENCES\s+"
        rf"(?P<table>{QNAME})\s*(?:\((?P<refcols>[^)]*)\))?",
        re.IGNORECASE,
    )

    def parse_create(self, stmt: str) -> bool:
        m = self.CREATE_RE.search(stmt)
        if not m:
            return False
        tname = clean_ident(m.group("name"))
        table = self.schema.table(tname)
        table.defined = True
        table.sources.add(self.source)
        open_idx = m.end() - 1
        body = stmt[open_idx + 1:matching_paren(stmt, open_idx)]

        for item in split_top_level(body):
            item = item.strip()
            if not item:
                continue
            low = item.lower()
            if low.startswith("constraint"):
                item = re.sub(rf"^CONSTRAINT\s+{IDENT}\s*", "", item, flags=re.IGNORECASE)
                low = item.lower()
            if low.startswith("primary key"):
                pm = re.search(r"\(([^)]*)\)", item)
                if pm:
                    for c in col_list(pm.group(1)):
                        table.primary_keys.add(c.lower())
                        table.add_column(c)
                continue
            if low.startswith("foreign key"):
                fm = self.FK_RE.search(item)
                if fm:
                    self._add_fk(tname, col_list(fm.group("cols")),
                                 fm.group("table"), fm.group("refcols"))
                continue
            if re.match(r"(unique|index|key|check|fulltext|spatial|exclude|period)\b", low):
                continue
            # Ordinary column definition: name type [constraints...]
            cm = re.match(rf"({IDENT})\s*(.*)", item, re.DOTALL)
            if not cm:
                continue
            col = clean_ident(cm.group(1))
            rest = cm.group(2)
            tm = re.match(r"([A-Za-z_][\w ]*?(?:\([^)]*\))?)(?=\s+(?:NOT|NULL|PRIMARY|"
                          r"REFERENCES|DEFAULT|UNIQUE|CHECK|AUTO_INCREMENT|IDENTITY|"
                          r"GENERATED|COLLATE|CONSTRAINT)\b|\s*$)", rest, re.IGNORECASE)
            ctype = tm.group(1).strip() if tm else rest.split()[0] if rest.split() else None
            table.add_column(col, ctype)
            if re.search(r"\bPRIMARY\s+KEY\b", rest, re.IGNORECASE):
                table.primary_keys.add(col.lower())
            rm = self.REF_RE.search(rest)
            if rm:
                self._add_fk(tname, [col], rm.group("table"), rm.group("cols"))
        return True

    def _add_fk(self, from_table, from_cols, to_table_raw, to_cols_raw):
        to_table = clean_ident(to_table_raw)
        to_cols = col_list(to_cols_raw) if to_cols_raw else []
        ft = self.schema.table(from_table)
        tt = self.schema.table(to_table)
        tt.sources.add(self.source)
        for c in from_cols:
            ft.add_column(c)
        for c in to_cols:
            tt.add_column(c)
        self.schema.add_relationship(Relationship(
            ft.name, from_cols, tt.name, to_cols or ["?"], "foreign_key", "", self.source))

    # ---- ALTER TABLE ... ADD FOREIGN KEY --------------------------------
    ALTER_RE = re.compile(rf"ALTER\s+TABLE\s+(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?(?P<name>{QNAME})",
                          re.IGNORECASE)

    def parse_alter(self, stmt: str) -> bool:
        m = self.ALTER_RE.match(stmt)
        if not m:
            return False
        tname = clean_ident(m.group("name"))
        self.schema.table(tname).sources.add(self.source)
        for fm in self.FK_RE.finditer(stmt):
            self._add_fk(tname, col_list(fm.group("cols")), fm.group("table"), fm.group("refcols"))
        for am in re.finditer(rf"ADD\s+(?:COLUMN\s+)?(?!CONSTRAINT|FOREIGN|PRIMARY|UNIQUE|INDEX|KEY|CHECK)"
                              rf"({IDENT})\s+([A-Za-z]\w*(?:\([^)]*\))?)", stmt, re.IGNORECASE):
            self.schema.table(tname).add_column(clean_ident(am.group(1)), am.group(2))
        return True

    # ---- SELECT / INSERT / UPDATE / DELETE ------------------------------
    TABLE_REF_RE = re.compile(
        rf"""
        (?P<kw>\bFROM|\bJOIN|\bUPDATE|\bINTO|\bAPPLY)\s+
        (?P<name>{QNAME})
        (?:\s+(?:AS\s+)?(?P<alias>{IDENT}))?
        """,
        re.IGNORECASE | re.VERBOSE,
    )
    JOIN_RE = re.compile(
        rf"""
        (?P<type>(?:NATURAL\s+)?(?:(?:INNER|CROSS|(?:LEFT|RIGHT|FULL)(?:\s+OUTER)?)\s+)?)JOIN\s+
        (?P<name>\(|{QNAME})
        """,
        re.IGNORECASE | re.VERBOSE,
    )
    EQ_RE = re.compile(
        rf"(?P<l>{IDENT}(?:\s*\.\s*{IDENT}){{1,3}})\s*(?:=|\*=|=\*)\s*"
        rf"(?P<r>{IDENT}(?:\s*\.\s*{IDENT}){{1,3}})(?:\s*\(\+\))?")
    COLREF_RE = re.compile(rf"(?P<q>{IDENT})\s*\.\s*(?P<c>{IDENT})")

    def parse_query(self, stmt: str):
        # CTE names are not real tables.
        ctes = {m.group(1).lower() for m in re.finditer(
            rf"(?:\bWITH\s+(?:RECURSIVE\s+)?|,\s*)({IDENT})\s*(?:\([^)]*\)\s*)?AS\s*\(",
            stmt, re.IGNORECASE)}

        aliases: dict[str, str] = {}    # lower alias/name -> table display name
        tables_in_stmt: list[str] = []

        def register(name_raw, alias_raw):
            name = clean_ident(name_raw)
            if name.lower() in SQL_KEYWORDS or name.lower() in ctes:
                return
            if name.startswith(("@", "#")) or name.isdigit():
                return
            t = self.schema.table(name)
            t.sources.add(self.source)
            tables_in_stmt.append(t.name)
            aliases[name.lower()] = t.name
            aliases[short_name(name).lower()] = t.name
            if alias_raw:
                a = clean_ident(alias_raw)
                if a.lower() not in SQL_KEYWORDS:
                    aliases[a.lower()] = t.name

        for m in self.TABLE_REF_RE.finditer(stmt):
            register(m.group("name"), m.group("alias"))
            # comma separated table lists: FROM a x, b y, c
            if m.group("kw").upper() == "FROM":
                rest = stmt[m.end():]
                stop = re.search(r"\b(WHERE|JOIN|INNER|LEFT|RIGHT|FULL|CROSS|GROUP|ORDER|"
                                 r"HAVING|LIMIT|UNION|ON|SET|VALUES|SELECT)\b|\(|\)", rest,
                                 re.IGNORECASE)
                tail = rest[:stop.start()] if stop else rest
                for extra in tail.split(",")[1:]:
                    em = re.match(rf"\s*({QNAME})(?:\s+(?:AS\s+)?({IDENT}))?\s*$", extra,
                                  re.IGNORECASE)
                    if em:
                        register(em.group(1), em.group(2))

        # Subquery aliases: ( ... ) AS x  -> unknown table, ignore.
        def resolve(qualified: str):
            parts = [clean_ident(p) for p in re.split(r"\s*\.\s*", qualified)]
            col = parts[-1]
            qual = ".".join(parts[:-1])
            tname = aliases.get(qual.lower()) or aliases.get(short_name(qual).lower())
            return tname, col

        # Columns used as alias.column anywhere in the statement.
        for m in self.COLREF_RE.finditer(stmt):
            tname = aliases.get(clean_ident(m.group("q")).lower())
            col = clean_ident(m.group("c"))
            if tname and col != "*" and not col.isdigit():
                self.schema.table(tname).add_column(col)

        # INSERT INTO t (a, b, c)
        for m in re.finditer(rf"INSERT\s+INTO\s+({QNAME})\s*\(([^)]*)\)", stmt, re.IGNORECASE):
            t = self.schema.table(clean_ident(m.group(1)))
            for c in col_list(m.group(2)):
                if re.fullmatch(r"[\w$]+", c):
                    t.add_column(c)

        # JOIN ... ON <conditions>  /  JOIN ... USING (cols)
        on_spans = []
        joins = list(self.JOIN_RE.finditer(stmt))
        for i, jm in enumerate(joins):
            jtype = " ".join(jm.group("type").upper().split()) or "INNER"
            seg_end = joins[i + 1].start() if i + 1 < len(joins) else len(stmt)
            seg = stmt[jm.end():seg_end]
            stop = re.search(r"\b(WHERE|GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|UNION|SET)\b", seg,
                             re.IGNORECASE)
            if stop:
                seg = seg[:stop.start()]
            on = re.search(r"\bON\b(.*)", seg, re.IGNORECASE | re.DOTALL)
            if on:
                on_spans.append((jm.end() + on.start(), jm.end() + len(seg)))
                for em in self.EQ_RE.finditer(on.group(1)):
                    self._add_join(resolve(em.group("l")), resolve(em.group("r")), "join", jtype)
            using = re.search(r"\bUSING\s*\(([^)]*)\)", seg, re.IGNORECASE)
            if using and jm.group("name") != "(":
                right = aliases.get(clean_ident(jm.group("name")).lower())
                # left side = previous table in the statement
                idx = tables_in_stmt.index(right) if right in tables_in_stmt else -1
                left = tables_in_stmt[idx - 1] if idx > 0 else None
                if left and right:
                    for c in col_list(using.group(1)):
                        self._add_join((left, c), (right, c), "join", jtype)

        # Implicit joins in WHERE: a.x = b.y between two different tables.
        for em in self.EQ_RE.finditer(stmt):
            if any(s <= em.start() < e for s, e in on_spans):
                continue
            l, r = resolve(em.group("l")), resolve(em.group("r"))
            self._add_join(l, r, "where", "")

    def _add_join(self, left, right, kind, jtype):
        (lt, lc), (rt, rc) = left, right
        if not lt or not rt or lt.lower() == rt.lower():
            return
        self.schema.table(lt).add_column(lc)
        self.schema.table(rt).add_column(rc)
        self.schema.add_relationship(Relationship(lt, [lc], rt, [rc], kind, jtype, self.source))

    # ---- dispatcher -----------------------------------------------------
    def parse(self, stmt: str):
        stmt = " ".join(stmt.split())   # normalise whitespace
        head = stmt[:40].upper()
        if re.match(r"CREATE\s+(OR\s+REPLACE\s+)?((GLOBAL|LOCAL)\s+)?(TEMP(ORARY)?\s+)?TABLE", head):
            self.parse_create(stmt)
            # CREATE TABLE ... AS SELECT
            sm = re.search(r"\bAS\s+(SELECT\b.*)", stmt, re.IGNORECASE)
            if sm and not self.CREATE_RE.search(stmt):
                self.parse_query(sm.group(1))
        elif head.startswith("ALTER"):
            self.parse_alter(stmt)
        else:
            self.parse_query(stmt)


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

def read_text(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            if enc == "utf-16" and "\x00" in text:
                continue
            return text
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_files(paths: list[str], schema: Schema | None = None) -> Schema:
    schema = schema or Schema()
    for path in paths:
        content = read_text(path)
        fname = os.path.basename(path)
        for chunk in find_sql_chunks(content, path):
            for stmt, line in split_statements(chunk):
                schema.statements += 1
                StatementParser(schema, f"{fname}:{line}").parse(stmt)
    return schema


def parse_text(text: str, filename: str = "input.sql") -> Schema:
    schema = Schema()
    for chunk in find_sql_chunks(text, filename):
        for stmt, line in split_statements(chunk):
            schema.statements += 1
            StatementParser(schema, f"{filename}:{line}").parse(stmt)
    return schema


def format_report(schema: Schema) -> str:
    out = []
    d = schema.to_dict()
    out.append(f"Statements parsed: {d['statements_parsed']}")
    out.append(f"Tables found: {len(d['tables'])}   Relationships found: {len(d['relationships'])}")
    out.append("")
    out.append("TABLES")
    out.append("=" * 60)
    for t in d["tables"]:
        tag = "defined" if t["defined"] else "used in queries"
        out.append(f"{t['name']}  ({tag})")
        for c in t["columns"]:
            pk = "  [PK]" if c["primary_key"] else ""
            ty = f"  {c['type']}" if c["type"] else ""
            out.append(f"    - {c['name']}{ty}{pk}")
        if not t["columns"]:
            out.append("    (no columns visible)")
    out.append("")
    out.append("RELATIONSHIPS")
    out.append("=" * 60)
    labels = {"foreign_key": "FOREIGN KEY", "join": "JOIN", "where": "WHERE (implicit join)"}
    for r in schema.relationships:
        lab = labels[r.kind] + (f" {r.join_type}" if r.join_type and r.join_type != "INNER" else "")
        arrow = "->" if r.kind == "foreign_key" else "<->"
        out.append(f"{r.from_table}.{','.join(r.from_columns)} {arrow} "
                   f"{r.to_table}.{','.join(r.to_columns)}   [{lab}]  ({r.source})")
    if not schema.relationships:
        out.append("(none found)")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Find SQL in code/text files and list tables and relationships.")
    ap.add_argument("files", nargs="+", help="code or text files to scan")
    ap.add_argument("--json", action="store_true", help="output JSON instead of a report")
    ap.add_argument("-o", "--output", help="write output to this file")
    args = ap.parse_args(argv)

    missing = [p for p in args.files if not os.path.isfile(p)]
    if missing:
        ap.error("file not found: " + ", ".join(missing))

    schema = parse_files(args.files)
    result = json.dumps(schema.to_dict(), indent=2) if args.json else format_report(schema)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(result + "\n")
        print(f"Wrote {args.output}")
    else:
        print(result)


if __name__ == "__main__":
    main()
