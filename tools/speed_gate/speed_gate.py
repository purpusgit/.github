#!/usr/bin/env python3
"""SPEED-1 UI speed gates G1 and G2 (specs offline-first/spec-ui-speed-gates.md rev 6.1, section 4).

Founder, 7 Dec 2026: block from day one, no warning mode. Only lines a PR ADDS
under lib/**/*.dart are read, so old screens don't turn every build red.

  G1 raw spinner  a raw CircularProgressIndicator, LinearProgressIndicator,
                  CupertinoActivityIndicator or Shimmer outside client_core.
                  Use FirstLoadSkeleton (client_core), or the button progress
                  widget once it exists.
  G2 raw write    a PUT or DELETE call on the app's HTTP clients (GetConnect,
                  http, dio) outside client_core's Outbox. POST and PATCH are
                  not covered until the outbox takes them (spec 3.2).

The exemptions are coding-rules `offline-first/closed-list.yaml`: the closed
list of network-only codes (OFFLINE-DEFAULT-1) and, under each code, the file
paths that use it. Neither gate blocks before that file exists (spec section 4):
with no file the gate passes and says it is not live yet.

Usage: speed_gate.py <base-ref> [closed-list.yaml]
  Run from the caller repo root; diffs <base-ref>...HEAD. The closed list path
  may also come from SPEED_CLOSED_LIST. A path that doesn't exist means "not
  merged yet".
Exit: 0 clean (or not live), 1 findings, 2 the diff or the closed list could
not be read.
"""
import dataclasses
import fnmatch
import os
import re
import subprocess
import sys

CORE_REPO = "pkg_orbit_client_core"
CLOSED_LIST = "coding-rules offline-first/closed-list.yaml"

# OFFLINE-DEFAULT-1's closed list (founder F7, 2026-10-11). Only the founder
# adds a code; the YAML file must declare exactly these.
KNOWN_CODES = (
    "MONEY", "IDENTITY", "REALTIME", "FIRST_COME", "SERVER_ANSWER",
    "SECRETS", "OTHERS_PRIVATE", "LARGE_GLOBAL",
)

G1_MESSAGE = (
    "SPEED-1 G1 raw spinner: paint from local data; for a first-ever load use "
    "FirstLoadSkeleton (client_core). A network-only screen (payment, OTP, "
    "sign-in) is listed by path in " + CLOSED_LIST + "."
)
G2_MESSAGE = (
    "SPEED-1 G2 raw write: a PUT or DELETE goes through client_core's Outbox, "
    "not straight to the HTTP client. A network-only action (OFFLINE-DEFAULT-1, "
    "e.g. MONEY, IDENTITY) is listed by path in " + CLOSED_LIST + "."
)

_SPINNER = r"(?:CircularProgressIndicator|LinearProgressIndicator|CupertinoActivityIndicator)"
G1_RX = re.compile(r"\b" + _SPINNER + r"\b\s*(?:\.\w+)?\s*\(")
SHIMMER_RX = re.compile(r"\bShimmer\b\s*(?:<[^>]*>)?\s*(?:\.\w+)?\s*\(")

# G2. A static read can't see types, so it matches the shapes the app's HTTP
# clients are called with, and not local stores (Hive's box.put(key, v),
# box.delete(key)):
#   - http.put( / http.delete(  and  dio.put( / _dio.delete(  (any arguments);
#   - httpClient.put( / client.delete( / api.put(  (GetConnect and wrappers);
#   - a bare or dotted put( / delete( whose first argument is a URL: a string
#     starting with '/', 'http' or '$', a Uri, or a name ending in
#     url/uri/path/endpoint/route.
_VERB = r"(?:put|delete)"
_CLIENT = r"(?:http|_?dio|_?httpClient|_?client|_?apiClient|_?api)"
G2_CLIENT_RX = re.compile(r"\b" + _CLIENT + r"\s*\.\s*" + _VERB + r"\s*(?:<[^>]*>)?\s*\(")
G2_URL_RX = re.compile(
    r"(?<![\w$])" + _VERB + r"\s*(?:<[^>]*>)?\s*\(\s*"
    r"(?:Uri\b|r?['\"](?:/|https?:|\$)|\w*(?:url|uri|path|endpoint|route)\b)",
    re.IGNORECASE,
)


@dataclasses.dataclass(frozen=True)
class Finding:
    file: str
    line: int
    message: str


class ClosedListError(Exception):
    pass


def is_comment(text):
    s = text.lstrip()
    return s.startswith("//") or s.startswith("*") or s.startswith("/*")


def repo_name(repository):
    return (repository or "").strip().split("/")[-1]


def skip_path(path, repository=""):
    """Files these gates never read: client_core itself, generated code, and the Outbox."""
    if repo_name(repository) == CORE_REPO or CORE_REPO + "/" in path:
        return True
    if path.endswith(".g.dart") or path.endswith(".freezed.dart"):
        return True
    if "outbox" in os.path.basename(path).lower():
        return True
    return False


def parse_added_lines(diff_text):
    """(path, new_line_number, text) for each added line of a `git diff --unified=0`."""
    out = []
    path = None
    new_line = None
    in_header = False
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            path, new_line, in_header = None, None, True
            continue
        if in_header:
            if raw.startswith("+++ "):
                cand = raw[4:].strip()
                if cand.startswith("b/"):
                    cand = cand[2:]
                path = None if cand == "/dev/null" else cand
                in_header = False
            continue
        if raw.startswith("@@"):
            m = re.search(r"\+(\d+)(?:,\d+)?", raw)
            new_line = int(m.group(1)) if m else None
            continue
        if path is None or new_line is None:
            continue
        if raw.startswith("+"):
            out.append((path, new_line, raw[1:]))
            new_line += 1
        elif raw.startswith("-") or raw.startswith("\\"):
            continue
        else:
            new_line += 1
    return out


def scan_line(text):
    codes = []
    if G1_RX.search(text) or SHIMMER_RX.search(text):
        codes.append("G1")
    if G2_CLIENT_RX.search(text) or G2_URL_RX.search(text):
        codes.append("G2")
    return codes


def _unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    return v


def parse_closed_list(text):
    """Parse closed-list.yaml. Returns {code: [glob, ...]}.

    The file is a small, fixed shape, read without a YAML library (the gate runs
    under `python3 -I` on bare runners):

        codes: [MONEY, IDENTITY, ...]      # the founder's closed list, all eight
        paths:
          MONEY:
            - "*/lib/**/payment/**"        # <repo>/<path>, fnmatch; * may be any repo
          IDENTITY: []
    """
    codes = None
    paths = {}
    current = None
    section = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split(" #", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        if indent == 0:
            current = None
            if body.startswith("codes:"):
                section = "codes"
                val = body[len("codes:"):].strip()
                if not (val.startswith("[") and val.endswith("]")):
                    raise ClosedListError(f"line {number}: codes must be a [list] on one line")
                codes = [_unquote(c) for c in val[1:-1].split(",") if c.strip()]
            elif body == "paths:":
                section = "paths"
            else:
                raise ClosedListError(f"line {number}: unknown key {body!r}")
            continue
        if section != "paths":
            raise ClosedListError(f"line {number}: unexpected indented line")
        if body.startswith("- "):
            if current is None:
                raise ClosedListError(f"line {number}: a path before any code")
            glob = _unquote(body[2:])
            if "/" not in glob:
                raise ClosedListError(f"line {number}: {glob!r} must be <repo>/<path>")
            paths[current].append(glob)
            continue
        m = re.fullmatch(r"([A-Z_]+):\s*(\[\])?", body)
        if not m:
            raise ClosedListError(f"line {number}: expected CODE: or - \"<repo>/<path>\"")
        current = m.group(1)
        if current in paths:
            raise ClosedListError(f"line {number}: {current} listed twice")
        paths[current] = []
    if codes is None:
        raise ClosedListError("no codes: line")
    if sorted(codes) != sorted(KNOWN_CODES):
        raise ClosedListError(
            "codes must be exactly OFFLINE-DEFAULT-1's closed list "
            f"({', '.join(KNOWN_CODES)}); only the founder changes it"
        )
    for code in paths:
        if code not in KNOWN_CODES:
            raise ClosedListError(f"paths uses {code}, which is not on the closed list")
    return paths


def find(diff_text, closed, repository=""):
    """All findings for a diff. `closed` is parse_closed_list()'s result."""
    if repo_name(repository) == CORE_REPO:
        return []
    repo = repo_name(repository) or "."
    globs = [g for gs in closed.values() for g in gs]
    findings = []
    for path, line, text in parse_added_lines(diff_text):
        if not path.startswith("lib/") or not path.endswith(".dart"):
            continue
        if skip_path(path, repository) or is_comment(text):
            continue
        key = f"{repo}/{path}"
        if any(fnmatch.fnmatchcase(key, g) for g in globs):
            continue
        for code in scan_line(text):
            findings.append(Finding(path, line, G1_MESSAGE if code == "G1" else G2_MESSAGE))
    return findings


def report(findings, stream=None):
    stream = sys.stdout if stream is None else stream
    for f in findings:
        print(f"{f.file}:{f.line}: {f.message}", file=stream)
        print(f"::error file={f.file},line={f.line}::{f.message}", file=stream)


def main(argv):
    if len(argv) < 2 or not argv[1].strip():
        print("usage: speed_gate.py <base-ref> [closed-list.yaml]", file=sys.stderr)
        return 2
    base = argv[1].strip()
    list_path = argv[2] if len(argv) > 2 else os.environ.get("SPEED_CLOSED_LIST", "")
    if not list_path or not os.path.isfile(list_path):
        print(f"SPEED-1 G1/G2 not live yet: {CLOSED_LIST} isn't merged (spec section 4). Passing.")
        return 0
    try:
        with open(list_path, encoding="utf-8") as fh:
            closed = parse_closed_list(fh.read())
    except ClosedListError as e:
        print(f"::error::{CLOSED_LIST} can't be read: {e}", file=sys.stderr)
        return 2
    proc = subprocess.run(
        ["git", "diff", "--no-color", "--no-ext-diff", "--unified=0", f"{base}...HEAD"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        print(f"speed_gate: git diff {base}...HEAD failed: {proc.stderr.strip()}", file=sys.stderr)
        return 2
    findings = find(proc.stdout, closed, os.environ.get("GITHUB_REPOSITORY", ""))
    report(findings)
    if findings:
        print(f"SPEED-1: {len(findings)} finding(s). This gate blocks.", file=sys.stderr)
        return 1
    print("SPEED-1 G1/G2 passed: no raw spinner or raw write on added lib/**/*.dart lines.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
