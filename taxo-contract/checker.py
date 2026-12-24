#!/usr/bin/env python3
"""checker.py — G4 Taxo FK Contract checker.

2026-07-31 revision (per Fable review of the rules-to-gates audit):
  * Rule 2.3's MANDATE ARM is removed. It previously RED-walled every file that
    queried taxo.master without a `// TAXO_CONTRACT:` annotation. Zero files in the
    org carry that annotation, so it enforced nothing but an org-wide red wall, and
    rule 2.2 (the actual wrong-level check) reads the CONTRACT, never the annotation
    — so the mandate bought zero level protection. The residual type-consistency
    check is kept only as a YELLOW advisory, and only when an annotation is
    voluntarily present.
  * Rule 2.2 is block-scoped. It used to take the FIRST hierarchy_level literal in a
    ±300 window (positionally earliest, often from the PREVIOUS query) and resolve
    the column from a SEPARATE ±400 window — the two windows had no shared boundary,
    so it could pair a column from query A with a level from query B and RED a
    correct file (or stay silent on a wrong one). Now both the column and the level
    are resolved within the SAME SQL block (the enclosing backtick template literal)
    and by CLOSEST match to the `type=` literal, not first-in-window.
  * --advisory makes the gate report reds but exit 0, so it can be wired non-blocking
    on a repo before its pre-existing state is known (mirrors reusable-taxo-lint.yml).

2026-08-13 addition (G3, SPEC_Taxo_IdSpace_And_Tenant_Scope_Gates.md):
  * Rule 2.6 -- a taxo.master read that filters both type and hierarchy_level but
    omits is_active = 1 is RED. Scoped to the same JOIN clause as 2.2 (this rule was
    composed on top of the 2.2 clause-bounds fix below, from the start, after an
    adversarial test showed the block-wide version had the identical bleed bug 2.2
    had before the fix -- a neighbouring join's is_active = 1 covering a different
    join with none). Admin read paths that deliberately include inactive rows go on
    a named allowlist in the contract (is_active_exempt), never a bare exception in
    code. Starts empty. IS_ACTIVE_RE also matches `is_active = TRUE` (confirmed live
    house style in service_orbit_orgs/src/api-admin/department/department.sql.ts).

2026-08-13 fix (external critic follow-up on PR #32): _closest() resolved the
  level within the whole SQL block, so a NEIGHBOURING join's hierarchy_level
  literal could be misattributed to a different column with no level literal of
  its own. Added _clause_bounds() to narrow resolution to the single JOIN...ON
  clause containing the type literal.
2026-12-24 addition (N2, specs ci-git/spec-taxo-idspace-and-tenant-scope-gates.md rev 2):
  * Rule 2.7 -- tenant scope. A SELECT, UPDATE or DELETE inside a template literal
    whose FROM or UPDATE target is `${<var>}.<table>` or `org_n.<table>`, and which
    never uses organization_idfr as a predicate (`= ...`, `IN (...)`, `<=>`, or on
    the right of `=`), is RED: on a shared tenant schema it can show one
    organisation's rows to another. Default-deny: a table is exempt only by name
    on the contract's tenant_scope_exempt list, with a one-line reason. A join
    constrained by a parent that filtered organization_idfr in the same statement
    passes (the predicate is anywhere in the statement). INSERT is not judged.
    A deliberate read of a table that does hold the column is exempt per file and
    counted: `<path>#<table>#<n>` covers exactly up to n statements there. One more
    and every one of them is RED, so a new unscoped read can't hide behind it.
    Rolled out advisory first; blocking only once its hit list is empty or every
    row carries a reason.
"""
import argparse
import fnmatch
import glob
import json
import os
import re
import sys

try:
    import jsonschema
except ImportError:
    jsonschema = None

ANNOT_RE     = re.compile(r"//\s*TAXO_CONTRACT:\s*([a-z0-9_]+@[a-z0-9_,\-]+)")
TAXO_REF_RE  = re.compile(r"taxo\.master\b", re.IGNORECASE)
TYPE_LIT_RE  = re.compile(r"type\s*=\s*'([^']+)'", re.IGNORECASE)
LEVEL_LIT_RE = re.compile(r"hierarchy_level\s*=\s*'([^']+)'", re.IGNORECASE)
IDFR_RE      = re.compile(r"\b([a-z][a-z0-9_]*_idfr)\b")
JOIN_RE      = re.compile(r"\bJOIN\b", re.IGNORECASE)
DIM_LIT_RE   = re.compile(r"dimension\s*=\s*'([^']+)'", re.IGNORECASE)
# also matches the SQL-boolean spelling (`is_active = TRUE`) -- confirmed live in
# service_orbit_orgs/src/api-admin/department/department.sql.ts, a compliant read
# this rule would otherwise have false-RED'd the day G1 wires this gate.
IS_ACTIVE_RE = re.compile(r"is_active\s*=\s*(?:1\b|TRUE\b)", re.IGNORECASE)

RED, YELLOW = "RED", "YELLOW"

# Rule 2.7 (N2, tenant scope).
TENANT_TGT_RE = re.compile(
    r"\b(?:DELETE\s+FROM|FROM|UPDATE)\s+(\$\{\s*[A-Za-z_$][\w$.]*\s*\}|org_n)\.`?([A-Za-z_][\w]*)",
    re.IGNORECASE)
TENANT_STMT_RE = re.compile(r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*(SELECT|UPDATE|DELETE|WITH)\b",
                            re.IGNORECASE | re.DOTALL)
ORG_PRED_RE = re.compile(
    r"\borganization_idfr`?\s*(?:=|<=>|IN\b)|(?:=|<=>)\s*(?:[\w`]+\.)?`?organization_idfr\b",
    re.IGNORECASE)


def load_and_validate_contract(contract_path, schema_path):
    errors = []
    try:
        with open(contract_path, encoding="utf-8") as f:
            contract = json.load(f)
    except Exception as e:
        return None, [f"contract JSON parse failed: {e}"]
    try:
        with open(schema_path, encoding="utf-8") as f:
            schema = json.load(f)
    except Exception as e:
        return None, [f"schema JSON parse failed: {e}"]
    if jsonschema is None:
        errors.append("jsonschema module not installed — cannot validate contract")
        return contract, errors
    try:
        jsonschema.validate(instance=contract, schema=schema)
    except jsonschema.ValidationError as e:
        errors.append(f"contract fails schema at {list(e.absolute_path)}: {e.message}")
        return contract, errors
    for block in ("columns", "endpoint_types", "not_in_taxo_master"):
        if block not in contract:
            errors.append(f"contract missing required block '{block}'")
    return contract, errors


def _line_of(text, idx):
    return text.count("\n", 0, idx) + 1


def _block_bounds(text, pos, fallback=250):
    """The SQL block containing `pos` — the enclosing backtick template literal.
    Falls back to a symmetric window when the type literal isn't inside backticks.
    This is the shared boundary the old two-window design lacked."""
    lo = text.rfind("`", 0, pos)
    hi = text.find("`", pos)
    if lo != -1 and hi != -1 and lo < pos < hi:
        return lo + 1, hi
    return max(0, pos - fallback), min(len(text), pos + fallback)


def _closest(regex, text, lo, hi, pos):
    """The regex match nearest to `pos` within [lo, hi) — not the first."""
    best, best_d = None, None
    for m in regex.finditer(text, lo, hi):
        d = abs(m.start() - pos)
        if best_d is None or d < best_d:
            best, best_d = m, d
    return best


def _closest_annot(text, pos, typ, window=600):
    """Nearest // TAXO_CONTRACT: <type>@<level> annotation to pos whose declared
    type matches typ. Comments live OUTSIDE the SQL backtick block (can't reuse
    _block_bounds/_clause_bounds), so this searches a plain character window
    around pos instead. Opt-in, voluntary mechanism -- a file with several
    same-type annotations close together could still pick the wrong one; that's
    an accepted tradeoff for a mechanism nobody is forced to use.
    ponytail: window-based, not scope-based -- upgrade to a real scope if this
    ever produces a wrong match in practice.
    """
    lo, hi = max(0, pos - window), min(len(text), pos + window)
    best, best_d = None, None
    for m in ANNOT_RE.finditer(text, lo, hi):
        a_type, _, a_level = m.group(1).partition("@")
        if a_type != typ:
            continue
        d = abs(m.start() - pos)
        if best_d is None or d < best_d:
            best, best_d = a_level, d
    return best


def _clause_bounds(text, lo, hi, pos):
    """Narrow [lo, hi) (the whole SQL block) to the single JOIN ... ON clause
    containing `pos`. Without this, _closest() can pick up a hierarchy_level
    literal that belongs to a NEIGHBOURING join on an adjacent line of the same
    backtick block — e.g. a size/type join's `hierarchy_level = 'leaf'` read as
    the level for a category join two lines below that carries no level
    predicate at all. Falls back to the full block when no JOIN keyword is
    found (a plain SELECT ... WHERE with no join to scope to)."""
    starts = [m.start() for m in JOIN_RE.finditer(text, lo, hi) if m.start() <= pos]
    ends = [m.start() for m in JOIN_RE.finditer(text, lo, hi) if m.start() > pos]
    return (starts[-1] if starts else lo), (ends[0] if ends else hi)


def _is_active_exempt(rel, is_active_exempt):
    """True if rel matches an is_active_exempt key -- exact path or fnmatch glob
    (e.g. 'src/api-admin/**'). fnmatch's '*' matches '/' too, so a single '**' or
    '*' both cover an arbitrary sub-path -- confirmed empirically, not assumed."""
    return any(fnmatch.fnmatch(rel, pattern) for pattern in is_active_exempt)


def scan_file(path, rel, text, contract, findings):
    columns = contract.get("columns", {})
    endpoint_types = contract.get("endpoint_types", {})
    not_in = {k.lower(): v for k, v in contract.get("not_in_taxo_master", {}).items()}
    junctions = contract.get("junctions", {})
    is_active_exempt = contract.get("is_active_exempt", {})

    touches_taxo = bool(TAXO_REF_RE.search(text))
    annots = ANNOT_RE.findall(text)
    annot_types = {a.split("@", 1)[0] for a in annots}

    known_endpoint_types = {e["taxo_type"] for e in endpoint_types.values()}
    known_column_types = {c["taxo_type"] for c in columns.values()}

    # 2.3 — ADVISORY ONLY, and only when an annotation is voluntarily present.
    # The mandate arm ("touches taxo.master but not annotated -> RED") is gone.
    for a in annots:
        atype = a.split("@", 1)[0]
        if atype not in known_column_types and atype not in known_endpoint_types:
            idx = text.find(a)
            findings.append((YELLOW, "2.3", rel, _line_of(text, idx if idx >= 0 else 0),
                             f"annotation type '{atype}' not in contract columns/endpoint_types"))

    for m in TYPE_LIT_RE.finditer(text):
        typ = m.group(1)
        line = _line_of(text, m.start())
        if not touches_taxo:
            continue

        # 2.4 — RED: this type must never be queried on taxo.master.
        if typ.lower() in not_in:
            findings.append((RED, "2.4", rel, line,
                             f"type='{typ}' must NOT be queried on taxo.master ({not_in[typ.lower()]})"))
            continue

        # 2.3 residual — YELLOW advisory: SQL type disagrees with the file's
        # voluntarily-declared annotation type(s). Only fires when annotated.
        if annot_types and typ not in annot_types:
            findings.append((YELLOW, "2.3", rel, line,
                             f"SQL type='{typ}' does not match file annotation type(s) {sorted(annot_types)}"))

        # 2.2 — RED: wrong concept / wrong level. Column AND level resolved within
        # the SAME SQL block, by closest match to this type literal.
        lo, hi = _block_bounds(text, m.start())
        clo, chi = _clause_bounds(text, lo, hi, m.start())
        lvl_m = _closest(LEVEL_LIT_RE, text, clo, chi, m.start())
        col_m = _closest(IDFR_RE, text, clo, chi, m.start())
        col = col_m.group(1) if col_m else None
        if col and col not in columns:
            # Abbreviated/unprefixed local identifier (e.g. a validator's
            # 'mission_category_idfr' param for the contract's
            # 'org_mission_category_idfr') -- suffix-match against the contract's
            # own column names, only when exactly one candidate exists.
            suffix_hits = [k for k in columns if k == col or k.endswith("_" + col)]
            if len(suffix_hits) == 1:
                col = suffix_hits[0]
        if col and col in columns:
            spec = columns[col]
            if spec["taxo_type"] != typ:
                findings.append((RED, "2.2", rel, line,
                                 f"column '{col}' -> contract type '{spec['taxo_type']}' but SQL uses type='{typ}' (WRONG CONCEPT)"))
            want_lvl = spec["hierarchy_level"]
            if want_lvl not in ("any", "multi") and lvl_m and lvl_m.group(1) != want_lvl:
                findings.append((RED, "2.2", rel, line,
                                 f"column '{col}' -> contract level '{want_lvl}' but SQL uses hierarchy_level='{lvl_m.group(1)}' (WRONG LEVEL)"))
            if want_lvl == "multi" and lvl_m and lvl_m.group(1) not in spec.get("levels", []):
                findings.append((RED, "2.2", rel, line,
                                 f"column '{col}' multi-level {spec.get('levels')} but SQL uses '{lvl_m.group(1)}'"))
        elif lvl_m:
            # No identifier-based column match at all (or an ambiguous/unknown one) --
            # fall back to a voluntary // TAXO_CONTRACT: <type>@<level> annotation as
            # the source of truth for the expected level. Silent no-op if the file
            # isn't annotated -- this does not retroactively catch every possible
            # naming mismatch, only the ones a developer chose to make checkable.
            ann_level = _closest_annot(text, m.start(), typ)
            if ann_level and ann_level != lvl_m.group(1):
                findings.append((RED, "2.2", rel, line,
                                 f"annotation declares '{typ}@{ann_level}' but SQL uses "
                                 f"hierarchy_level='{lvl_m.group(1)}' (WRONG LEVEL vs annotation)"))

        # 2.6 -- RED: filters type AND hierarchy_level but omits is_active = 1. Scoped to the
        # same JOIN...ON clause as 2.2 (clo, chi, not the whole block lo, hi) -- a neighbouring
        # join's is_active = 1 in the same backtick block must not cover a different join that
        # has none (same bleed class #34 fixed for hierarchy_level, applied here for is_active).
        # Admin paths that deliberately include inactive rows go on a named allowlist in the
        # contract (is_active_exempt, keyed by exact relative file path OR an fnmatch glob,
        # e.g. 'src/api-admin/**' -- never a bare code exception).
        if lvl_m and not _is_active_exempt(rel, is_active_exempt) and not _closest(IS_ACTIVE_RE, text, clo, chi, m.start()):
            col_desc = f"column '{col}'" if col else f"type='{typ}'"
            findings.append((RED, "2.6", rel, line,
                             f"{col_desc} taxo.master read (type='{typ}', hierarchy_level="
                             f"'{lvl_m.group(1)}') omits is_active = 1"))

    for tbl, jspec in junctions.items():
        short = tbl.split(".")[-1]
        if short in text:
            dmap = jspec.get("dimension_to_type_map", {})
            for dm in DIM_LIT_RE.finditer(text):
                dim = dm.group(1)
                if dim not in dmap:
                    findings.append((YELLOW, "2.5", rel, _line_of(text, dm.start()),
                                     f"junction '{tbl}' dimension='{dim}' not in dimension_to_type_map (v1 grep-advisory)"))


def _template_literals(text):
    """(start, end) of every JS template literal's body, nested ones included.
    A small lexer: it skips '..' and ".." strings and // and /* */ comments in
    code, and tracks ${ ... } depth so a nested template inside an expression
    doesn't end its parent."""
    out, i, n = [], 0, len(text)
    stack = []  # entries: ['tpl', start] or ['expr', brace_depth]
    while i < n:
        c = text[i]
        top = stack[-1] if stack else None
        if top is not None and top[0] == "tpl":
            if c == "\\":
                i += 2
                continue
            if c == "`":
                out.append((top[1], i))
                stack.pop()
                i += 1
                continue
            if c == "$" and text.startswith("${", i):
                stack.append(["expr", 0])
                i += 2
                continue
            i += 1
            continue
        # code (top level or inside ${ ... })
        if c in "'\"":
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            i = j + 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == "`":
            stack.append(["tpl", i + 1])
            i += 1
            continue
        if top is not None and top[0] == "expr":
            if c == "{":
                top[1] += 1
            elif c == "}":
                if top[1] == 0:
                    stack.pop()
                else:
                    top[1] -= 1
        i += 1
    return out


def scan_tenant_scope(rel, text, contract, findings):
    """Rule 2.7 (N2): a statement on a shared tenant table must filter organization_idfr."""
    exempt, sites = set(), {}
    for k in contract.get("tenant_scope_exempt", {}):
        if "#" in k:
            path, table, n = k.split("#")
            if path == rel.replace(os.sep, "/"):
                sites[table.lower()] = int(n)
        else:
            exempt.add(k.lower())
    seen, hits = set(), []
    for lo, hi in _template_literals(text):
        body = text[lo:hi]
        pos = 0
        for stmt in body.split(";"):
            start = lo + pos
            pos += len(stmt) + 1
            if not TENANT_STMT_RE.match(stmt):
                continue
            if ORG_PRED_RE.search(stmt):
                continue
            for m in TENANT_TGT_RE.finditer(stmt):
                table = m.group(2)
                if table.lower() in exempt:
                    continue
                line = _line_of(text, start + m.start())
                key = (line, table)
                if key in seen:
                    continue
                seen.add(key)
                hits.append((line, m.group(1), table))
    for line, schema, table in hits:
        allowed = sites.get(table.lower(), 0)
        found = sum(1 for h in hits if h[2].lower() == table.lower())
        if found <= allowed:
            continue
        over = f"; this file's exemption covers {allowed}, found {found}" if allowed else ""
        findings.append((RED, "2.7", rel, line,
                         f"{schema}.{table} read or written with no organization_idfr predicate "
                         f"(TENANT SCOPE); filter it, or add the table to tenant_scope_exempt with a reason{over}"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--contract", required=True)
    ap.add_argument("--schema", required=True)
    ap.add_argument("--repo-root", default=".")
    ap.add_argument("--scan-globs", nargs="*", default=[
        "src/api/**/*.sql.ts", "src/api-admin/**/*.sql.ts", "src/**/*.validator.ts"])
    ap.add_argument("--validate-contract-only", action="store_true")
    ap.add_argument("--advisory", action="store_true",
                    help="report reds but exit 0 (non-blocking rollout)")
    args = ap.parse_args()

    contract, cerrs = load_and_validate_contract(args.contract, args.schema)
    if cerrs:
        for e in cerrs:
            print(f"RED 2.1 {args.contract}: {e}", file=sys.stderr)
        if any("not installed" not in e for e in cerrs):
            print("Contract validation FAILED.")
            sys.exit(1)
    if args.validate_contract_only:
        print("Contract validates against schema. OK")
        sys.exit(0)

    findings = []
    scanned = 0
    for pattern in args.scan_globs:
        for path in glob.glob(os.path.join(args.repo_root, pattern), recursive=True):
            if not os.path.isfile(path):
                continue
            scanned += 1
            rel = os.path.relpath(path, args.repo_root)
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception as e:
                findings.append((RED, "io", rel, 0, f"cannot read: {e}"))
                continue
            scan_file(path, rel, text, contract, findings)
            scan_tenant_scope(rel, text, contract, findings)

    reds = [f for f in findings if f[0] == RED]
    yellows = [f for f in findings if f[0] == YELLOW]
    for sev, rule, rel, line, detail in findings:
        print(f"{sev} {rule} {rel}:{line} {detail}", file=sys.stderr)
    print(f"Scanned {scanned} files. RED={len(reds)} YELLOW={len(yellows)}")
    if args.advisory:
        if reds:
            print("advisory mode: reds present but exiting 0 (non-blocking).")
        sys.exit(0)
    sys.exit(1 if reds else 0)


if __name__ == "__main__":
    main()
