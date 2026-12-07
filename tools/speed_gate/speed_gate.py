#!/usr/bin/env python3
"""SPEED-1 UI speed gate (specs architecture/speed/spec-ui-speed-gates.md §4).

Founder, 7 Dec 2026: block from day one, no warning mode.

Only lines a PR ADDS under lib/**/*.dart are inspected. Findings block the PR
(exit 1) — there is deliberately no report-only switch.

  SPEED-1 G1  no spinners. Paint from local data (LocalFirstController); for a
              first-ever load use FirstRunSkeleton, for payment/OTP/sign-in
              buttons ButtonProgress (client_core).
  SPEED-1 G4  autosave instead of a Save button; a real business event uses
              OrbitSubmitButton(businessEvent: …).

The closed exception list lives in `speed-gate-exceptions.txt` at the caller
repo root: one glob per line, and every glob must carry a `# reason` on the
same line. A line with no reason is itself a failure — the list is meant to stay
small (sign-in, payment, OTP) and every entry must say why.

Usage: speed_gate.py <base-ref>      (run from the repo root; diffs <base>...HEAD)
Exit: 0 clean, 1 findings, 2 the diff could not be produced.
"""
import dataclasses
import fnmatch
import os
import re
import subprocess
import sys

EXCEPTIONS_FILE = "speed-gate-exceptions.txt"
CORE_REPO = "pkg_orbit_client_core"

G1_MESSAGE = (
    "SPEED-1 G1: no spinners. Paint from local data (LocalFirstController); "
    "for a first-ever load use FirstRunSkeleton, for payment/OTP/sign-in "
    "buttons ButtonProgress (client_core)."
)
G4_MESSAGE = (
    "SPEED-1 G4: autosave instead of a Save button; a real business event uses "
    "OrbitSubmitButton(businessEvent: …)."
)
EXCEPTION_NO_REASON = (
    "SPEED-1 EXC: exception glob has no reason. Every line in "
    "speed-gate-exceptions.txt needs a `# reason` on the same line; the list is "
    "a closed list (sign-in, payment, OTP)."
)

# G1: a spinner class used as a widget — called with or without a named
# constructor (Shimmer.fromColors is the usual Shimmer form).
_PROGRESS = r"(?:CircularProgressIndicator|LinearProgressIndicator|CupertinoActivityIndicator|RefreshProgressIndicator)"
G1_RX = re.compile(r"\b" + _PROGRESS + r"\b\s*(?:<[^>]*>)?\s*\(")
SHIMMER_RX = re.compile(r"\bShimmer\b\s*(?:<[^>]*>)?\s*(?:\.\w+)?\s*\(")

# G4: button labels. A literal label must be the whole literal (so
# Text('Save time') is not a Save button); a translation key may be a tr key or
# an AppStrings identifier ending in save/submit.
G4_TEXT_RX = re.compile(
    r"""\bText\s*\(\s*(['"])\s*(save|submit|update|save\s+changes)\s*\1""",
    re.IGNORECASE,
)
G4_TR_RX = re.compile(
    r"""(['"])\s*(save|submit|update|save[ _]?changes)\s*\1\s*\.tr\b""",
    re.IGNORECASE,
)
G4_APPSTRINGS_RX = re.compile(r"\bAppStrings\.\w*(?:save|submit)\b", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class Finding:
    file: str
    line: int
    message: str


def is_comment(text):
    """True for a whole-line comment. Inline trailing comments are not needed
    here: a spinner or Save label inside one is still on an added line and would
    be dead code."""
    stripped = text.lstrip()
    return (
        stripped.startswith("//")
        or stripped.startswith("*")
        or stripped.startswith("/*")
    )


def skip_path(path, repository=""):
    """Files this gate never scans."""
    if repository and repository.strip().split("/")[-1] == CORE_REPO:
        return True
    if CORE_REPO + "/" in path:
        return True
    if path.endswith(".g.dart") or path.endswith(".freezed.dart"):
        return True
    return False


def parse_added_lines(diff_text):
    """Yield (path, new_line_number, text) for each added line in a
    `git diff --unified=0` stream.

    Removed lines (`-`) do not advance the new-file counter; context lines
    (which -U0 omits, but may still appear in a hand-built fixture) do.
    """
    out = []
    path = None
    new_line = None
    in_header = False
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            path = None
            new_line = None
            in_header = True
            continue
        if in_header:
            if raw.startswith("+++ "):
                candidate = raw[4:].strip()
                if candidate.startswith("b/"):
                    candidate = candidate[2:]
                path = None if candidate == "/dev/null" else candidate
                in_header = False
            # `---`, `index` and `new file mode` lines are skipped too.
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
        elif raw.startswith("-"):
            # Removed lines do not exist in the new file.
            continue
        elif raw.startswith("\\"):
            # "\ No newline at end of file"
            continue
        else:
            new_line += 1
    return out


def scan_line(text):
    """Return the SPEED-1 codes a single added source line violates."""
    codes = []
    if G1_RX.search(text) or SHIMMER_RX.search(text):
        codes.append("G1")
    if (
        G4_TEXT_RX.search(text)
        or G4_TR_RX.search(text)
        or G4_APPSTRINGS_RX.search(text)
    ):
        codes.append("G4")
    return codes


def load_exceptions(text):
    """Parse the caller's exception file.

    Returns (globs, errors); errors are (line_number, message) for lines that
    carry an exception without a same-line reason.
    """
    globs = []
    errors = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "#" not in line:
            errors.append((number, EXCEPTION_NO_REASON))
            continue
        glob, reason = line.split("#", 1)
        glob, reason = glob.strip(), reason.strip()
        if not glob:
            errors.append(
                (
                    number,
                    "SPEED-1 EXC: exception line has no glob before the `#`; "
                    "the format is `<glob> # <reason>`.",
                )
            )
        elif not reason:
            errors.append((number, EXCEPTION_NO_REASON))
        else:
            if glob.startswith("./"):
                glob = glob[2:]
            globs.append(glob)
    return globs, errors


def find(diff_text, exceptions_text="", repository=""):
    """All findings for a diff, in diff order (exception-file errors first)."""
    if repository and repository.strip().split("/")[-1] == CORE_REPO:
        return []

    globs, errors = load_exceptions(exceptions_text)
    findings = [Finding(EXCEPTIONS_FILE, number, message) for number, message in errors]

    for path, line, text in parse_added_lines(diff_text):
        if not path.startswith("lib/") or not path.endswith(".dart"):
            continue
        if skip_path(path, repository):
            continue
        if is_comment(text):
            continue
        if any(fnmatch.fnmatchcase(path, glob) for glob in globs):
            continue
        for code in scan_line(text):
            message = G1_MESSAGE if code == "G1" else G4_MESSAGE
            findings.append(Finding(path, line, message))
    return findings


def report(findings, stream=None):
    stream = sys.stdout if stream is None else stream
    for finding in findings:
        print(f"{finding.file}:{finding.line}: {finding.message}", file=stream)
        print(
            f"::error file={finding.file},line={finding.line}::{finding.message}",
            file=stream,
        )


def main(argv):
    if len(argv) < 2 or not argv[1].strip():
        print("usage: speed_gate.py <base-ref>   (diffs <base-ref>...HEAD)", file=sys.stderr)
        return 2

    base = argv[1].strip()
    proc = subprocess.run(
        ["git", "diff", "--no-color", "--no-ext-diff", "--unified=0", f"{base}...HEAD"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(f"speed_gate: git diff {base}...HEAD failed: {proc.stderr.strip()}", file=sys.stderr)
        return 2

    try:
        with open(EXCEPTIONS_FILE, encoding="utf-8", errors="replace") as fh:
            exceptions_text = fh.read()
    except FileNotFoundError:
        exceptions_text = ""

    findings = find(proc.stdout, exceptions_text, os.environ.get("GITHUB_REPOSITORY", ""))
    report(findings)
    if findings:
        print(f"SPEED-1: {len(findings)} finding(s) — this gate blocks.", file=sys.stderr)
        return 1
    print("SPEED-1 UI speed gate passed — no findings on added lib/**/*.dart lines.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
