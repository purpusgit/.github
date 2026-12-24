#!/usr/bin/env python3
"""No new hard-coded `org_n.` (data door B2; specs platform/org-isolation/spec-one-data-door.md).

A per-file count ratchet. `declarations/org-literal-baseline.json` in a repo pins how many lines of each file name the
schema `org_n` directly. A pull request may only lower those counts, and it lowers the baseline in the same change:

  - a file's count above its baseline fails (so does a file that isn't listed and has any);
  - a file's count below its baseline fails too, so slack is never kept for a later addition;
  - the baseline itself may only fall, judged against the merge base. A renamed file keeps its count.

A repo with no baseline file on either side isn't gated: the first PR that adds the file seeds it, and every count in it
must be true. Comment lines count (the gate doesn't parse four languages). Not scanned: tests and fixtures, and
migrations that already exist on the base (history). A new migration is scanned: it takes its schema from the runner.
`exempt` ({path: reason}) is for generated files that must name each schema; it is fixed when the repo is seeded.

Only files the PR touches are judged, so an old mismatch never blocks an unrelated PR; it is printed as a warning.
Reads committed files only: no database, no key, and no repo code is run.

    python3 scripts/org_literal_gate.py --repo . --base-ref origin/sandbox [--mode block|report]
    python3 scripts/org_literal_gate.py --repo . --seed > declarations/org-literal-baseline.json

Exit: 0 pass, 1 a rule failed (block mode), 2 the gate couldn't run (block mode).
"""
import argparse
import json
import re
import subprocess
import sys

BASELINE = "declarations/org-literal-baseline.json"
PATTERN = r"""org_n[`"']?\."""  # the gate spec's own pattern (finding F8)
EXTENSIONS = ("ts", "js", "mjs", "cjs", "sql", "py")
TEST = re.compile(r"(^|/)(test|tests|__tests__|fixtures|evals)/|^ci/|\.(test|spec|check)\.[a-z]+$")
HISTORY = re.compile(r"(^|/)(migrations|changelogs)/")
FIX = "take the schema from resolveTenantSchema (or the runner's placeholder in a migration); in a comment write <schema>.table"


class GateError(Exception):
    pass


def git(repo, *args, ok=(0,)):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if r.returncode not in ok:
        raise GateError(f"git {args[0]} exited {r.returncode}: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout.decode("utf-8", "surrogateescape")


def in_scope(path):
    return path.rsplit(".", 1)[-1] in EXTENSIONS and "." in path and not TEST.search(path)


def tree(repo, rev):
    return set(git(repo, "ls-tree", "-r", "-z", "--name-only", rev).split("\0")) - {""}


def counts(repo, rev):
    """Matching lines per in-scope file at rev. `git grep` exit 1 means no match; anything else is an error."""
    out = git(repo, "grep", "-I", "-z", "-c", "-E", "-e", PATTERN, rev, "--", ok=(0, 1))
    found = {}
    for line in out.split("\n"):
        if line:
            name, n = line.rsplit("\0", 1)
            path = name.split(":", 1)[1]
            if in_scope(path):
                found[path] = int(n)
    return found


def load(repo, rev, files):
    if BASELINE not in files:
        return None
    try:
        data = json.loads(git(repo, "show", f"{rev}:{BASELINE}"))
    except ValueError as e:
        raise GateError(f"{BASELINE} isn't valid JSON: {e}")
    if not isinstance(data, dict) or set(data) - {"files", "exempt"}:
        raise GateError(f"{BASELINE} holds only `files` and `exempt`")
    pinned, exempt = data.get("files", {}), data.get("exempt", {})
    if not isinstance(pinned, dict) or not all(type(n) is int and n > 0 for n in pinned.values()):
        raise GateError(f"{BASELINE}: `files` maps a path to a count above 0")
    if not isinstance(exempt, dict) or not all(isinstance(w, str) and w.strip() for w in exempt.values()):
        raise GateError(f"{BASELINE}: every `exempt` path needs a reason")
    return pinned, exempt


def changes(repo, base):
    """(touched paths on both sides, {new path: old path} for renames)."""
    parts = git(repo, "diff", "--name-status", "-z", "-M", base, "HEAD").split("\0")
    touched, renamed, i = set(), {}, 0
    while i < len(parts) and parts[i]:
        if parts[i][0] in "RC":
            old, new = parts[i + 1], parts[i + 2]
            touched.update((old, new))
            if parts[i][0] == "R":
                renamed[new] = old
            i += 3
        else:
            touched.add(parts[i + 1])
            i += 2
    return touched, renamed


def judge(repo, base_ref):
    """(errors, warnings, note)."""
    base = git(repo, "merge-base", base_ref, "HEAD").strip()
    base_files, head_files = tree(repo, base), tree(repo, "HEAD")
    before, now = load(repo, base, base_files), load(repo, "HEAD", head_files)
    if before is None and now is None:
        return [], [], f"no {BASELINE}: this repo isn't gated"
    if now is None:
        return [f"{BASELINE} was removed; it may only shrink"], [], ""
    scanned = [p for p in head_files if in_scope(p)]
    if not scanned:
        raise GateError("no file in scope: the gate would pass on nothing")

    touched, renamed = changes(repo, base)
    pinned, exempt = now
    errors, warnings = [], []
    if before is not None:
        old_pins, old_exempt = before
        for path in sorted(set(exempt) - set(old_exempt)):
            errors.append(f"{path}: a new exemption; the list is fixed when the repo is seeded")
        for path, n in sorted(pinned.items()):
            source = path if path in old_pins else renamed.get(path, path)
            was = old_pins.get(source, 0)
            if n > was:
                errors.append(f"{path}: baseline raised from {was} to {n}; it may only fall")
        touched |= {p for p in set(pinned) | set(old_pins) if pinned.get(p) != old_pins.get(p)}
    else:
        touched = set(scanned) | set(pinned)  # seeding: every count must be true

    found = {}
    for path, n in counts(repo, "HEAD").items():
        history = HISTORY.search(path) and (path in base_files or renamed.get(path) in base_files)
        if path not in exempt and not history:
            found[path] = n
    for path in sorted(set(found) | set(pinned)):
        n, pin = found.get(path, 0), pinned.get(path, 0)
        if n == pin:
            continue
        if n > pin:
            text = f"{path}: {n} line(s) name `org_n.` directly, {pin} allowed; {FIX}"
        else:
            text = f"{path}: {n} line(s) left, the baseline says {pin}; lower it in this PR" + ("" if n else " (delete the entry)")
        (errors if path in touched else warnings).append(text)
    return errors, warnings, f"{len(scanned)} files scanned, {sum(found.values())} lines in {len(found)} files still name org_n"


def seed(repo):
    found = {p: n for p, n in counts(repo, "HEAD").items() if not HISTORY.search(p)}
    return json.dumps({"files": dict(sorted(found.items())), "exempt": {}}, indent=2) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="No new hard-coded org_n.")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--base-ref")
    ap.add_argument("--mode", choices=("report", "block"), default="block")
    ap.add_argument("--seed", action="store_true")
    a = ap.parse_args(argv)
    if a.seed:
        sys.stdout.write(seed(a.repo))
        return 0
    if not a.base_ref:
        ap.error("--base-ref is needed")
    level = "error" if a.mode == "block" else "warning"
    try:
        errors, warnings, note = judge(a.repo, a.base_ref)
    except GateError as e:
        print(f"::{level} title=org_n gate::the gate couldn't run: {e}")
        return 2 if a.mode == "block" else 0
    for w in warnings:
        print(f"::warning title=org_n gate::not from this PR: {w}")
    for e in errors:
        print(f"::{level} title=org_n gate::{e}")
    print(f"org_n gate: {len(errors)} problem(s). {note}")
    return 1 if errors and a.mode == "block" else 0


if __name__ == "__main__":
    sys.exit(main())
