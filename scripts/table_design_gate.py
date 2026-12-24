#!/usr/bin/env python3
"""TABLE-DESIGN-1 in CI (specs database/spec-table-design-gate.md, rev 4): a new table is built by the platform's rules.

Reads the PR's changed migration files and checks every CREATE TABLE and ALTER TABLE in them against L1 to L12 of the
rule (coding-rules database/table-design-1-how-a-table-is-built.md §12). Everything already on the PR's base branch, and
everything in the committed schema snapshot, counts as existing: a finding on an existing table or column is a note,
never a failure (TD-12). A deliberate break passes only with a line in table-design-exceptions.md **on the base branch**.

It reads committed files only: no database, no key, and no repo code is run.

    python3 -I scripts/table_design_gate.py --repo . --base-ref origin/sandbox [--mode report|block]
        [--body-file body.txt] [--head-ref <branch>] [--base-branch <branch>] [--config declarations/table-design.json]
        [--snapshot declarations/schema-snapshot]

Exit: 0 pass (report mode always), 1 a fail-level finding (block mode), 2 the gate couldn't run (block mode).
Owner of the rules, config, snapshot and exceptions format: A5-DB-A01. Owner of the gate's wiring: A5-GIT-A01.
"""
import argparse
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "..", "declarations", "table-design.json")
DEFAULT_SNAPSHOT = os.path.join(HERE, "..", "declarations", "schema-snapshot")
EXCEPTIONS = "table-design-exceptions.md"
TD = {"L1": "TD-1", "L2": "TD-2", "L3": "TD-3", "L4": "TD-3", "L5": "TD-4", "L6": "TD-5", "L7": "TD-7", "L8": "TD-8",
      "L9": "TD-9", "L10": "TD-11", "L11": "TD-12", "L12": "TD-3"}
INT = re.compile(r"^\s*(tiny|small|medium|big)?int(eger)?\b", re.I)
SOURCE_EXT = (".sql", ".ts", ".js", ".mjs", ".cjs", ".yaml", ".yml", ".xml")
LITERAL = re.compile(r"^`?(org_n|mkt_n|bkg_n)`?\.", re.I)
ORG_NAMES = re.compile(r"^(\w+_)?(organization_idfr|meta_organization_idfr|org_identifier)$")
ORG_DENY = {"org_idfr", "org_id", "owner_org_idfr", "meta_org_id", "meta_organization_id", "tenant_org_id"}
NOT_COLUMNS = ("primary", "constraint", "foreign", "unique", "key", "index", "fulltext", "spatial", "check", "partition",
               "period")


class GateError(Exception):
    pass


# ── reading git ─────────────────────────────────────────────────────────────────────────────────────────────────────
def git(repo, *args, ok=(0,)):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if r.returncode not in ok:
        raise GateError(f"git {args[0]} exited {r.returncode}: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout.decode("utf-8", "surrogateescape")


def show(repo, rev, path):
    return git(repo, "show", f"{rev}:{path}", ok=(0, 128))


# ── masking: comments become spaces, so offsets and line numbers stay true ─────────────────────────────────────────────
def mask(text):
    """Return text with SQL/JS comments blanked (newlines kept). Quoted strings are kept as they are."""
    out, i, n = list(text), 0, len(text)
    while i < n:
        c = text[i]
        if c in "'\"":
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == c:
                    if j + 1 < n and text[j + 1] == c:   # '' inside a SQL string
                        j += 2
                        continue
                    break
                if text[j] == "\n" and c == '"':        # an unclosed JS double quote: stop at the line
                    break
                j += 1
            i = j + 1
            continue
        if text.startswith("--", i) or text.startswith("//", i) or (c == "#" and (i == 0 or text[i - 1] in "\n \t")):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
            continue
        i += 1
    return "".join(out)


def blank_templates(code):
    """`${...}` (with any nesting, e.g. ${escapeId(schema)}) becomes `${x}` padded with spaces: names stay parseable."""
    out, i = [], 0
    while i < len(code):
        if code.startswith("${", i):
            d, j = 0, i + 1
            while j < len(code):
                if code[j] == "{":
                    d += 1
                elif code[j] == "}":
                    d -= 1
                    if d == 0:
                        break
                j += 1
            span = code[i:j + 1]
            out.append("${x}" + "".join("\n" if ch == "\n" else " " for ch in span[4:]) if len(span) >= 4 else span)
            i = j + 1
            continue
        out.append(code[i])
        i += 1
    return "".join(out)


def closing(code, i):
    """Index of the ')' matching the '(' at i, skipping quoted strings; -1 when unclosed."""
    d, n = 0, len(code)
    while i < n:
        c = code[i]
        if c in "'\"`":
            j = i + 1
            while j < n and code[j] != c:
                j += 2 if code[j] == "\\" else 1
            i = j + 1
            continue
        if c == "(":
            d += 1
        elif c == ")":
            d -= 1
            if d == 0:
                return i
        i += 1
    return -1


def split_top(code, start, end):
    """Top-level comma-separated parts of code[start:end], as (offset, text), quote-aware."""
    parts, d, cur, i = [], 0, start, start
    while i < end:
        c = code[i]
        if c in "'\"`":
            j = i + 1
            while j < end and code[j] != c:
                j += 2 if code[j] == "\\" else 1
            i = j + 1
            continue
        if c == "(":
            d += 1
        elif c == ")":
            d -= 1
        elif c == "," and d == 0:
            parts.append((cur, code[cur:i]))
            cur = i + 1
        i += 1
    parts.append((cur, code[cur:end]))
    return [(o + len(t) - len(t.lstrip()), t.strip()) for o, t in parts if t.strip()]


def unq(name):
    return name.replace("`", "").replace('"', "").strip()


def cols_in(s):
    """Column names of a key list; an expression part (a functional index) yields its first word, or nothing."""
    out = []
    for c in s.split(","):
        words = unq(c.split("(")[0]).strip().split()
        if words:
            out.append(words[0])
    return out


# ── statements ─────────────────────────────────────────────────────────────────────────────────────────────────────
NAME = r"((?:`[^`]+`|\"[^\"]+\"|[\w$<>{}\[\]]+)(?:\s*\.\s*(?:`[^`]+`|\"[^\"]+\"|[\w$<>{}\[\]]+))?)"
CREATE = re.compile(r"(?<![\w.])create\s+(?:temporary\s+)?table\s+(?:if\s+not\s+exists\s+)?" + NAME, re.I)
ALTER = re.compile(r"(?<![\w.])alter\s+table\s+(?:if\s+exists\s+)?" + NAME, re.I)
UIDX = re.compile(r"(?<![\w.])create\s+unique\s+index\s+[`\"\w]+\s+on\s+" + NAME + r"\s*\(([^)]*)\)", re.I)


class Column:
    def __init__(self, name, defn, line):
        self.name, self.defn, self.line = name, defn, line
        self.dl = defn.lower()

    @property
    def is_int(self):
        return bool(INT.match(self.defn))

    def type_key(self):
        m = re.match(r"\s*(\w+)", self.dl)
        base = m.group(1) if m else ""
        base = {"integer": "int"}.get(base, base)
        return base, "unsigned" in self.dl.split("comment")[0]


class Stmt:
    def __init__(self, kind, raw_name, line, path):
        self.kind, self.raw_name, self.line, self.path = kind, raw_name, line, path
        self.cols, self.pk, self.uniques, self.fks = {}, False, [], []   # fks: (col, target_table, target_col, line)
        self.comment, self.if_not_exists_cols, self.table_kind = False, [], "entity"
        self.partitioned, self.anchor = False, False


def parse(text, path):
    """Every CREATE/ALTER TABLE in one file, plus the file's directives."""
    code = blank_templates(mask(text))
    lines = text.split("\n")
    line_of = lambda pos: code.count("\n", 0, pos) + 1  # noqa: E731
    marker = bool(re.search(r"^\s*(--|#|//)\s*tenant-migration:\s*per-schema", text, re.M | re.I))
    fk_in_code = set(m.group(1) for m in re.finditer(r"fk-in-code:\s*`?(\w+)`?\s*->", text, re.I))
    kinds = [(m.start(), m.group(1).lower()) for m in
             re.finditer(r"^\s*(?:--|#|//)\s*table-kind:\s*(\w+)", text, re.M | re.I)]
    stmts = []
    events = sorted([(m.start(), "create", m) for m in CREATE.finditer(code)] +
                    [(m.start(), "alter", m) for m in ALTER.finditer(code)])
    prev_end = 0
    for pos, kind, m in events:
        raw = m.group(1)
        if unq(raw).lower() in ("as", "like", "select"):
            continue
        st = Stmt(kind, raw, line_of(pos), path)
        line_text = lines[st.line - 1] if st.line - 1 < len(lines) else ""
        st.anchor = "tenant-schema-anchor" in line_text
        if kind == "create":
            for kp, kv in kinds:
                if prev_end <= kp < pos:
                    st.table_kind = kv
            p = code.find("(", m.end())
            between = code[m.end():p] if p >= 0 else ""
            if p < 0 or between.strip() or re.match(r"\s*like\b", code[m.end():m.end() + 30], re.I):
                continue                                    # CREATE TABLE ... LIKE / AS SELECT: no columns to read
            e = closing(code, p)
            if e < 0:
                continue
            for off, part in split_top(code, p + 1, e):
                read_part(st, part, line_of(off))
            semi = code.find(";", e)
            tail = code[e + 1: semi if semi >= 0 else min(len(code), e + 2000)]
            st.comment = bool(re.search(r"\bcomment\s*=?\s*['\"]", tail, re.I))
            st.partitioned = bool(re.search(r"\bpartition\s+by\b", tail, re.I))
            prev_end = e
        else:
            semi = code.find(";", m.end())
            end = semi if semi >= 0 else len(code)
            for off, part in split_top(code, m.end(), end):
                pl = part.lower()
                if pl.startswith("add "):
                    rest = part[4:].strip()
                    if re.match(r"(constraint|foreign|primary|unique|index|key|fulltext|spatial|check|partition)\b",
                                rest, re.I):
                        read_part(st, rest, line_of(off))
                        continue
                    ine = re.match(r"(column\s+)?if\s+not\s+exists\s+", rest, re.I)
                    rest = re.sub(r"^(column\s+)?(if\s+not\s+exists\s+)?", "", rest, flags=re.I)
                    if rest.startswith("("):                # ADD (a INT, b INT)
                        e = closing(code, code.find("(", off))
                        for o2, p2 in split_top(code, code.find("(", off) + 1, e):
                            read_part(st, p2, line_of(o2), ine=bool(ine))
                    else:
                        read_part(st, rest, line_of(off), ine=bool(ine))
            prev_end = end
        stmts.append(st)
    for m in UIDX.finditer(code):
        st = Stmt("index", m.group(1), line_of(m.start()), path)
        st.uniques.append(cols_in(m.group(2)))
        stmts.append(st)
    return stmts, marker, fk_in_code


def read_part(st, part, line, ine=False):
    p = part.strip()
    low = p.lower()
    if low.startswith("constraint"):
        p = re.sub(r"^constraint\s+(`[^`]*`|\"[^\"]*\"|\w+)?\s*", "", p, flags=re.I)
        low = p.lower()
    if low.startswith("primary key"):
        st.pk = True
        return
    if low.startswith("unique"):
        m = re.search(r"\(([^)]*)\)", p)
        if m:
            st.uniques.append(cols_in(m.group(1)))
        return
    if low.startswith("foreign key"):
        m = re.match(r"foreign\s+key\s*(?:[`\"\w]+\s*)?\(([^)]*)\)\s*references\s+" + NAME + r"\s*\(([^)]*)\)", p, re.I)
        if m:
            src, tgt_cols = cols_in(m.group(1)), cols_in(m.group(3))
            for i, c in enumerate(src):
                st.fks.append((c, m.group(2), tgt_cols[i] if i < len(tgt_cols) else "id", line))
        return
    if low.split(" ")[0] in NOT_COLUMNS:
        return
    m = re.match(r"(`[^`]+`|\"[^\"]+\"|\w+)\s+(.+)", p, re.S)
    if not m:
        return
    name, defn = unq(m.group(1)), m.group(2)
    if name.lower() in NOT_COLUMNS:
        return
    st.cols[name] = Column(name, defn, line)
    if ine:
        st.if_not_exists_cols.append(name)
    if re.search(r"\bprimary\s+key\b", defn, re.I):
        st.pk = True
    if re.search(r"\bunique\b", defn, re.I):
        st.uniques.append([name])
    r = re.search(r"\breferences\s+" + NAME + r"\s*\(([^)]*)\)", defn, re.I)
    if r:
        st.fks.append((name, r.group(1), cols_in(r.group(2))[0], line))


# ── where a table lives ───────────────────────────────────────────────────────────────────────────────────────────────
def table_key(raw, marker, cfg, tenant_file):
    """(schema key, table): the schema key is '<tenant>' for a tenant table, else the named schema or '' (unqualified)."""
    name = re.sub(r"\s*\.\s*", ".", raw)
    parts = [unq(x) for x in re.split(r"\.(?=(?:[^`]*`[^`]*`)*[^`]*$)", name)]
    schema, table = (parts[0], parts[1]) if len(parts) == 2 else ("", parts[0])
    s = schema.lower()
    if s in [p.lower() for p in cfg["tenant_placeholders"]] or s in ("org_n", "mkt_n", "bkg_n"):
        return "<tenant>", table.lower()
    if s.startswith("${") and marker:
        return "<tenant>", table.lower()
    if not schema and tenant_file:
        return "<tenant>", table.lower()
    return s, table.lower()


# ── config, existing names, exceptions ───────────────────────────────────────────────────────────────────────────────
def load_config(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def migration_paths(cfg, repo_name):
    return cfg["migration_paths"].get(repo_name) or cfg["migration_paths"]["default"]


def in_scope(path, cfg, repo_name):
    if not path.endswith(SOURCE_EXT):
        return False
    if any(re.search(rx, path) for rx in cfg["never_read"]):
        return False
    return any(path.startswith(p) or ("/" + p) in ("/" + path) for p in migration_paths(cfg, repo_name))


def is_tenant_file(path, cfg, repo_name):
    return any(path.startswith(p) for p in cfg.get("tenant_changelogs", {}).get(repo_name, []))


def gather(statements, marker, cfg, tenant_file, into):
    """Fold parsed statements into {(schema, table): {col: Column}} (an index statement adds nothing)."""
    for st in statements:
        if st.kind == "index":
            continue
        k = table_key(st.raw_name, marker, cfg, tenant_file)
        into.setdefault(k, {}).update(st.cols)


def existing_names(repo, rev, cfg, repo_name, snapshot):
    known = {}
    for path in git(repo, "ls-tree", "-r", "-z", "--name-only", rev).split("\0"):
        if path and in_scope(path, cfg, repo_name):
            text = show(repo, rev, path)
            if re.search(r"create\s+table|alter\s+table", text, re.I):
                sts, marker, _ = parse(text, path)
                gather(sts, marker, cfg, is_tenant_file(path, cfg, repo_name), known)
    snap_tables = 0
    if snapshot and os.path.isdir(snapshot):
        for fn in sorted(os.listdir(snapshot)):
            if not fn.endswith(".sql"):
                continue
            schema = fn[:-4]
            with open(os.path.join(snapshot, fn), encoding="utf-8") as fh:
                sts, _, _ = parse(fh.read(), fn)
            for st in sts:
                if st.kind == "create":
                    t = unq(st.raw_name).split(".")[-1].lower()
                    k = ("<tenant>", t) if schema in ("org_n", "mkt_n", "bkg_n") else (schema.lower(), t)
                    known.setdefault(k, {}).update(st.cols)
                    snap_tables += 1
    return known, snap_tables


def read_exceptions(text):
    """Rows of the base branch's table-design-exceptions.md: | table | column | check | reason | approval |."""
    rows = []
    for line in text.splitlines():
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if len(cells) < 5 or not re.fullmatch(r"L\d+", cells[2]):
            continue
        table, column, check, reason, approval = cells[:5]
        if not reason or not re.search(r"https?://", approval):
            continue
        rows.append((table.lower(), "" if column in ("", "-", "—") else column, check, reason))
    return rows


# ── the checks ─────────────────────────────────────────────────────────────────────────────────────────────────────
class Finding:
    def __init__(self, path, line, check, what, level, table, column=""):
        self.path, self.line, self.check, self.what = path, line, check, what
        self.level, self.table, self.column = level, table, column

    def text(self):
        return f"{self.path}:{self.line}  {self.check}  {self.what}  (rule {TD[self.check]})"


def check_file(path, text, cfg, repo_name, known, findings):
    sts, marker, fk_in_code = parse(text, path)
    tenant_file = is_tenant_file(path, cfg, repo_name)
    known_links = set(cfg.get("known_tenant_links", []))
    here = {}                                   # tables defined in this file, for L12 and the per-table folds
    gather(sts, marker, cfg, tenant_file, here)
    per_table = {}
    for st in sts:
        per_table.setdefault(table_key(st.raw_name, marker, cfg, tenant_file), []).append(st)
    if re.search(r"DEFAULT\s+'uuid\(\)'|defaultValue:\s*['\"]?uuid\(\)", text, re.I):
        for i, ln in enumerate(text.split("\n"), 1):
            if re.search(r"DEFAULT\s+'uuid\(\)'|defaultValue:\s*['\"]?uuid\(\)", ln, re.I):
                findings.append(Finding(path, i, "L9", "uuid() default stores the literal text; write DEFAULT (uuid())",
                                        "fail", "", ""))

    for st in sts:
        if st.kind == "index":
            continue
        key = table_key(st.raw_name, marker, cfg, tenant_file)
        if key[0] in cfg.get("skip_schemas", []):
            continue                            # generated relations (nlq: NLQ-REGRANT-1), not hand-built tables
        tname = (key[0] + "." if key[0] else "") + key[1]
        existing_table = key in known
        old_cols = known.get(key, {})
        tenant = key[0] == "<tenant>"
        fold = per_table.get(key, [st])
        fk_cols = {c for s in fold for (c, _, _, _) in s.fks} | fk_in_code
        uniques = [u for s in fold for u in s.uniques]

        def add(check, what, level="fail", column="", line=None, existing=False):
            lvl = "note" if existing else level
            findings.append(Finding(path, line or st.line, check, what, lvl, tname, column))

        # L6: a literal shared-copy schema as the target (statement level: an ALTER on org_n.x leaves dedicated schemas behind)
        if LITERAL.match(unq(st.raw_name)) and not st.anchor and unq(st.raw_name).lower() != "org_n.organization":
            add("L6", f"literal `{unq(st.raw_name).split('.')[0]}.` as the target; use the tenant placeholder")
        for c in st.if_not_exists_cols:
            add("L9", "ADD COLUMN IF NOT EXISTS is not MySQL 8; guard through information_schema", column=c,
                line=st.cols[c].line)

        if st.kind == "create":
            if not st.pk and not any(s.pk for s in fold):
                add("L1", "no primary key", existing=existing_table)
            if st.table_kind == "entity" and not any(u and u[-1].lower() == "identifier" for u in uniques):
                add("L2", "entity table without `identifier CHAR(36)` in a UNIQUE key ending with it "
                    "(or mark another kind with `-- table-kind:`)", existing=existing_table)
            elif st.table_kind == "entity":
                ident = st.cols.get("identifier")
                if ident and not re.match(r"\s*char\s*\(\s*36\s*\)", ident.dl):
                    add("L2", "`identifier` is not CHAR(36)", column="identifier", line=ident.line,
                        existing=existing_table)
            if tenant:
                org = st.cols.get("organization_idfr")
                if not org or "not null" not in org.dl:
                    level = "warning" if st.table_kind == "child" else "fail"
                    add("L5", "tenant table without `organization_idfr ... NOT NULL`", level=level,
                        existing=existing_table)
            if st.table_kind in ("entity", "child", "junction"):
                missing = [c for c in ("is_deleted", "created_at", "updated_at") if c not in st.cols]
                if missing:
                    add("L8", f"{st.table_kind} table without {', '.join(missing)}", existing=existing_table)
            if not st.comment:
                add("L10", "no table COMMENT", level="warning", existing=existing_table)

        for c, col in st.cols.items():
            old = c in old_cols
            lc = c.lower()

            def cadd(check, what, level="fail"):
                add(check, what, level=level, column=c, line=col.line, existing=old)

            if lc.endswith("_id") and lc != "id" and col.is_int:
                cadd("L3", f"`{c}` is an integer link named `_id`; name it `_idfr`")
            if lc.endswith("_idfr") and not col.is_int:
                cadd("L3", f"`{c}` is `_idfr` but not an integer type")
            if lc.endswith("_identifier"):
                if lc == "org_identifier" or lc.endswith("_org_identifier"):
                    if not re.match(r"\s*varchar\s*\(\s*64\s*\)", col.dl):
                        cadd("L3", f"`{c}` is not VARCHAR(64)")
                elif not re.match(r"\s*char\s*\(\s*36\s*\)", col.dl):
                    cadd("L3", f"`{c}` is `_identifier` but not CHAR(36)")
            if col.is_int and (re.search(r"user_idfr$", lc) or lc in ("person_idfr", "user_id")) \
                    and lc != "local_user_idfr" and key[0] != "purpus_user" \
                    and not (lc == "japa_user_idfr" and key[0] == "orbit_japa"):
                cadd("L4", f"integer user id `{c}` outside purpus_user; store `<role>_user_identifier CHAR(36)`")
            if lc in ORG_DENY or ((re.search(r"(org_idfr|org_id)$", lc) or re.match(r"^org_.*_idfr$", lc))
                                  and not ORG_NAMES.match(lc) and lc not in known_links):
                cadd("L5", f"`{c}` is not an organisation name TD-4 allows (organization_idfr, meta_organization_idfr, "
                     "org_identifier) nor a known tenant link")
            if lc.endswith("_idfr") and c not in fk_cols:
                cadd("L7", f"`{c}` has neither a FOREIGN KEY nor a `-- fk-in-code: {c} -> <target>` line")
            if (lc == "identifier" or lc.endswith("_identifier")) and re.match(r"\s*(var)?char\s*\(", col.dl) \
                    and "collate" not in col.dl:
                cadd("L9", f"`{c}` has no explicit COLLATE (utf8mb4_unicode_ci)")

        # L12: a foreign key's column type and signedness equal its target's
        for c, tgt_raw, tgt_col, line in st.fks:
            src = st.cols.get(c) or here.get(key, {}).get(c) or old_cols.get(c)
            tk = table_key(tgt_raw, marker, cfg, tenant_file)
            if not tk[0] and key[0]:
                tk = (key[0], tk[1])
            tgt = (here.get(tk) or known.get(tk) or {}).get(tgt_col)
            if src and tgt and src.type_key() != tgt.type_key():
                s, t = src.type_key(), tgt.type_key()
                add("L12", f"`{c}` is {' '.join(x for x in (s[0], 'unsigned' if s[1] else '') if x)} but "
                    f"{tk[1]}.{tgt_col} is {' '.join(x for x in (t[0], 'unsigned' if t[1] else '') if x)}",
                    column=c, line=line, existing=(c in old_cols))
    return len(sts)


def body_check(body, cfg):
    rev = int(cfg["rule_rev"])
    revs = [int(m.group(1)) for m in re.finditer(r"^Table-Design: TABLE-DESIGN-1 rev ([0-9]+)\s*$", body or "", re.M)]
    if any(r in (rev, rev - 1) for r in revs):
        return None
    got = f" (found rev {revs[0]}; the current one is rev {rev})" if revs else ""
    return (f'Name the table rule you followed: add "Table-Design: TABLE-DESIGN-1 rev {rev}" to the PR body{got}. '
            f"Rule: {cfg['rule_link']}")


def is_promotion(head, base, cfg):
    return head in cfg["long_lived_heads"] and base in cfg["promotion_bases"]


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def run(args):
    cfg = load_config(args.config)
    repo_name = args.repo_name or os.path.basename(os.path.abspath(args.repo))
    if args.head_ref and args.base_branch and is_promotion(args.head_ref, args.base_branch, cfg):
        return [], f"promotion PR ({args.head_ref} into {args.base_branch}): its migrations passed on the way in", 0, []
    mb = git(args.repo, "merge-base", args.base_ref, "HEAD").strip()
    changed = [p for p in git(args.repo, "diff", "--name-only", "-z", "--diff-filter=AMR", mb, "HEAD").split("\0") if p]
    ddl = []
    for p in changed:
        if in_scope(p, cfg, repo_name):
            text = show(args.repo, "HEAD", p)
            if re.search(r"create\s+table|alter\s+table", text, re.I):
                ddl.append((p, text))
    if not ddl:
        return [], "no CREATE TABLE or ALTER TABLE in a changed migration file", 0, []
    findings = []
    body = ""
    if args.body_file and os.path.exists(args.body_file):
        with open(args.body_file, encoding="utf-8") as fh:
            body = fh.read()
    msg = body_check(body, cfg)
    if msg:
        findings.append(Finding("(PR body)", 0, "L11", msg, "fail", ""))
    known, snap = existing_names(args.repo, mb, cfg, repo_name, args.snapshot)
    n = 0
    for p, text in ddl:
        if p.endswith((".yaml", ".yml", ".xml")) and not re.search(r"create\s+table\s+[`\"\w{$<]", text, re.I):
            findings.append(Finding(p, 1, "L1", "Liquibase YAML/XML changes are not parsed yet; checked by review",
                                    "note", ""))
            continue
        n += check_file(p, text, cfg, repo_name, known, findings)
    base_ex = read_exceptions(show(args.repo, mb, EXCEPTIONS))
    kept = []
    for f in findings:
        if f.level != "fail":
            continue
        for table, column, check, reason in base_ex:
            if check == f.check and table in (f.table.lower(), f.table.split(".")[-1].lower()) and column == f.column:
                f.level = "kept"
                kept.append(f"{f.text()}  kept: {reason}")
                break
    stale = [f"{t}.{c}" if c else t for t, c, _, _ in base_ex
             if not any(t in (k[1], f"{k[0]}.{k[1]}") for k in known)]
    head = f"{len(ddl)} migration file(s), {n} statement(s); existing names: base branch + {snap} snapshot table(s)"
    return findings, head, n, kept + [f"note: exception names {s}, which no longer exists" for s in stale]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--repo-name", default="")
    ap.add_argument("--base-ref", required=True)
    ap.add_argument("--mode", choices=("report", "block"), default="report")
    ap.add_argument("--body-file", default="")
    ap.add_argument("--head-ref", default="")
    ap.add_argument("--base-branch", default="")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--snapshot", default=DEFAULT_SNAPSHOT)
    args = ap.parse_args(argv)
    try:
        findings, head, _, kept = run(args)
    except (GateError, OSError, ValueError, KeyError) as e:
        print(f"::error title=table-design::the gate could not run: {e}")
        return 2 if args.mode == "block" else 0
    print(f"table-design ({args.mode}): {head}")
    order = {"fail": 0, "warning": 1, "note": 2}
    shown = sorted((f for f in findings if f.level in order), key=lambda f: (order[f.level], f.path, f.line))
    for f in shown:
        print(f"{f.level.upper():8} {f.text()}")
        if f.level in ("fail", "warning") and f.path != "(PR body)":
            kind = "error" if (f.level == "fail" and args.mode == "block") else "warning"
            print(f"::{kind} file={f.path},line={f.line},title=table-design {f.check}::{f.what} (rule {TD[f.check]})")
        elif f.path == "(PR body)":
            kind = "error" if args.mode == "block" else "warning"
            print(f"::{kind} title=table-design L11::{f.what}")
    for k in kept:
        print(f"KEPT     {k}")
    fails = sum(1 for f in findings if f.level == "fail")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as s:
            s.write(f"### table-design ({args.mode})\n\n{head}\n\n")
            if shown or kept:
                s.write("```\n" + "\n".join([f"{f.level.upper():8} {f.text()}" for f in shown] +
                                          [f"KEPT     {k}" for k in kept]) + "\n```\n")
            s.write(f"\n{fails} failing finding(s).\n")
    print(f"table-design: {fails} failing finding(s)" + (" (report mode: not blocking)" if args.mode == "report" else ""))
    return 1 if (fails and args.mode == "block") else 0


if __name__ == "__main__":
    sys.exit(main())
