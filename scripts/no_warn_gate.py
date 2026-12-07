#!/usr/bin/env python3
"""No-warn gate: fail a PR that makes CI tolerate its own failures.

Added lines only. For every added line in `.github/workflows/*.y*ml` and
`.github/actions/**/action.y*ml` that carries one of these, print
`file:line: reason` and exit 1:

  (a) `continue-on-error: true` (any case/spacing, or `${{ true }}`);
  (b) `|| true` or `|| :` inside a `run:` step;
  (c) a `mode` / `*_mode` key (an input `default:` or a `with:` value) set to
      warn, report or advisory, but only in a `# gate-kind: block` file or a
      `with:` that targets a reusable workflow carrying `# gate-kind: block`.
      In a `# gate-kind: warn` file it is allowed. `::warning` annotations are
      allowed: the warn-ack check reads them.

A reusable workflow under `.github/workflows/reusable-*.yml` that the diff
adds or changes must carry a `# gate-kind: block|warn` line, or it fails with
"gate without gate-kind".

A workflow whose `on:` has none of pull_request, pull_request_target or
merge_group is a monitor and is exempt, but only when the file carries a
`# digest-owner: <SEAT>` line. A monitor without one fails.

Files are parsed at HEAD with PyYAML to decide the exemption and whether a hit
sits inside a `run:` step. If a file does not parse, line regexes take over
and hits still fail the gate.

Usage: no_warn_gate.py BASE_SHA HEAD_SHA
"""
import re
import subprocess
import sys

try:
    import yaml
except ImportError:  # the gate must not fail open when PyYAML is absent
    yaml = None

PR_EVENTS = {"pull_request", "pull_request_target", "merge_group"}
MODE_VALUES = {"warn", "report", "advisory"}
MODE_KEY = re.compile(r"^(?:mode|[A-Za-z0-9_.-]+_mode)$", re.IGNORECASE)
# (a) whole value must be true, so `continue-on-error: false` never matches.
COE_TRUE = re.compile(
    r"""^\s*(?:-\s+)?continue-on-error\s*:\s*
        (?:true | \$\{\{\s*true\s*\}\} | ['"](?:true|\$\{\{\s*true\s*\}\})['"])
        \s*(?:\#.*)?$""",
    re.IGNORECASE | re.VERBOSE,
)
# (b) shell failure swallowing, applied to lines inside a run step. The capture
# group keeps the spelling so the diagnostic names the one that was written --
# asserting on a shared message would not tell `|| :` from `|| true`.
SWALLOW = re.compile(r"\|\|\s*(true\b|:(?=\s|;|$))")
DIGEST_OWNER = re.compile(r"(?m)^[ \t]*#[^\n]*\bdigest-owner:\s*\S+")
GATE_KIND = re.compile(r"(?m)^[ \t]*#[^\n]*\bgate-kind:\s*([A-Za-z0-9_-]+)")
REUSABLE = re.compile(r"^\.github/workflows/reusable-[^/]+\.ya?ml$")
# `uses:` may name a local workflow or one in another repo; the capture keeps
# the repo-relative path so a block gate can be found in this checkout.
USES_WORKFLOW = re.compile(r"(?:^|/)(\.github/workflows/[^@\s]+\.ya?ml)(?:@\S*)?$")
ON_KEY = re.compile(r"(?m)^\s*on\s*:")
RUN_LINE = re.compile(r"^(\s*(?:-\s+)?)run\s*:\s*(.*)$")


def git(*args):
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


def is_target(path):
    """True for the workflow and composite-action YAML the gate governs."""
    if not (path.endswith(".yml") or path.endswith(".yaml")):
        return False
    parts = path.split("/")
    if parts[:2] == [".github", "workflows"] and len(parts) == 3:
        return True
    name = parts[-1]
    return (
        len(parts) >= 3
        and parts[0] == ".github"
        and parts[1] == "actions"
        and name.startswith("action.")
    )


def added_lines(diff):
    """{path: {new line number: text}} for lines added by the diff."""
    added, path, new_line = {}, None, None
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:]
            if target.startswith("b/"):
                target = target[2:]
            path = None if target == "/dev/null" else target
            if path is not None:
                added.setdefault(path, {})
            new_line = None
        elif raw.startswith("diff --git "):
            path, new_line = None, None
        elif raw.startswith("@@") and path is not None:
            m = re.search(r"\+(\d+)(?:,(\d+))?", raw)
            new_line = int(m.group(1)) if m else None
        elif path is not None and new_line is not None:
            if raw.startswith("+"):
                added[path][new_line] = raw[1:]
                new_line += 1
            elif raw.startswith("-") or raw.startswith("\\"):
                continue
            elif raw.startswith(" "):
                new_line += 1
    return added


def _key(node):
    return node.value if isinstance(node, yaml.ScalarNode) else None


def on_events(root):
    """Event names under `on:`, or None when the document has no `on:` key."""
    for key, value in root.value if isinstance(root, yaml.MappingNode) else []:
        if _key(key) != "on":
            continue
        if isinstance(value, yaml.ScalarNode):
            return {value.value}
        if isinstance(value, yaml.SequenceNode):
            return {n.value for n in value.value if isinstance(n, yaml.ScalarNode)}
        if isinstance(value, yaml.MappingNode):
            return {_key(k) for k, _ in value.value if _key(k) is not None}
        return set()
    return None


def run_ranges(node, out):
    """0-based [start, end] line spans of every `run:` scalar in the tree."""
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if _key(key) == "run" and isinstance(value, (yaml.ScalarNode, yaml.SequenceNode)):
                start = value.start_mark.line
                end = value.end_mark.line
                # A block scalar's end mark sits at column 0 of the following
                # line; that line is not part of the scalar.
                if end > start and value.end_mark.column == 0:
                    end -= 1
                out.append((start, end))
            run_ranges(value, out)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            run_ranges(item, out)


def collect_modes(node, defaults, withs):
    """Collect warn/report/advisory mode values.

    `defaults` gets 0-based lines of input defaults; `withs` gets
    `(key_line, value_line, uses)` for every `with:` value, where `uses` is the
    sibling `uses:` of the same mapping (the reusable workflow it targets).
    """
    if isinstance(node, yaml.MappingNode):
        uses, with_node = None, None
        for key, value in node.value:
            if _key(key) == "uses" and isinstance(value, yaml.ScalarNode):
                uses = value.value
            elif _key(key) == "with" and isinstance(value, yaml.MappingNode):
                with_node = value
        if with_node is not None:
            for with_key, with_value in with_node.value:
                if (
                    MODE_KEY.match(_key(with_key) or "")
                    and isinstance(with_value, yaml.ScalarNode)
                    and with_value.value.strip().lower() in MODE_VALUES
                ):
                    withs.append(
                        (with_key.start_mark.line, with_value.start_mark.line, uses)
                    )
        for key, value in node.value:
            if _key(key) == "inputs" and isinstance(value, yaml.MappingNode):
                for input_key, input_value in value.value:
                    if not (
                        MODE_KEY.match(_key(input_key) or "")
                        and isinstance(input_value, yaml.MappingNode)
                    ):
                        continue
                    for default_key, default_value in input_value.value:
                        if (
                            _key(default_key) == "default"
                            and isinstance(default_value, yaml.ScalarNode)
                            and default_value.value.strip().lower() in MODE_VALUES
                        ):
                            defaults.add(input_key.start_mark.line)
                            defaults.add(default_value.start_mark.line)
            collect_modes(value, defaults, withs)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            collect_modes(item, defaults, withs)


def _workflow_path(uses):
    """Repo-relative `.github/workflows/...` path named by a `uses:`, else None."""
    if not uses:
        return None
    m = USES_WORKFLOW.search(uses.strip())
    return m.group(1) if m else None


def gate_kind(text):
    """The file's `# gate-kind:` value lowercased, or None when absent."""
    m = GATE_KIND.search(text)
    return m.group(1).lower() if m else None


MODE_KEY_LINE = re.compile(
    r"^(\s*)((?:mode|[A-Za-z0-9_.-]+_mode))\s*:\s*(.*)$", re.IGNORECASE
)


def _value(raw):
    return re.sub(r"\s+#.*$", "", raw).strip().strip("'\"").lower()


def fallback_run_lines(lines):
    """1-based lines belonging to a `run:` step when the YAML will not parse."""
    inside = set()
    i = 0
    while i < len(lines):
        m = RUN_LINE.match(lines[i])
        if not m:
            i += 1
            continue
        inside.add(i + 1)
        if m.group(2).strip() in {"|", ">", "|-", ">-", "|+", ">+"}:
            indent = len(m.group(1))
            j = i + 1
            while j < len(lines):
                if not lines[j].strip():
                    inside.add(j + 1)
                    j += 1
                    continue
                if len(lines[j]) - len(lines[j].lstrip()) <= indent:
                    break
                inside.add(j + 1)
                j += 1
            i = j
        else:
            i += 1
    return inside


def fallback_mode_lines(lines):
    """1-based lines of warn/report/advisory mode values when YAML will not parse."""
    bad, pending = set(), []
    for lineno, line in enumerate(lines, 1):
        m = MODE_KEY_LINE.match(line)
        if m:
            indent, rest = len(m.group(1)), _value(m.group(3))
            pending = [p for p in pending if p[0] < indent]
            if rest in MODE_VALUES:
                bad.add(lineno)
            elif not rest:
                pending.append((indent, lineno))
            continue
        d = re.match(r"^(\s*)default\s*:\s*(.*)$", line)
        if (
            d
            and pending
            and len(d.group(1)) > pending[-1][0]
            and _value(d.group(2)) in MODE_VALUES
        ):
            bad.add(pending[-1][1])
            bad.add(lineno)
    return bad


def check_file(path, text, added, resolve=None):
    """Return `(line, reason)` hits for one file's added lines."""
    lines = text.splitlines()
    kind = gate_kind(text)

    monitor = None
    if path.startswith(".github/workflows/") and yaml is not None:
        try:
            root = yaml.compose(text, Loader=yaml.SafeLoader)
        except (yaml.YAMLError, RecursionError):
            root = None
        if root is not None:
            events = on_events(root)
            if events is not None and not (events & PR_EVENTS):
                if DIGEST_OWNER.search(text):
                    return []  # a monitor with an owner is fully exempt
                # A monitor without an owner fails even when its lines are clean.
                m = ON_KEY.search(text)
                line = text[: m.start()].count("\n") + 1 if m else 1
                monitor = (line, "monitor without digest-owner")

    parsed = None
    if yaml is not None:
        try:
            parsed = yaml.compose(text, Loader=yaml.SafeLoader)
        except (yaml.YAMLError, RecursionError):
            parsed = None

    if parsed is not None:
        ranges = []
        run_ranges(parsed, ranges)
        run_lines = set()
        for start, end in ranges:
            run_lines.update(range(start + 1, end + 2))
        in_run = run_lines.__contains__
        defaults, withs = set(), []
        collect_modes(parsed, defaults, withs)
        # An input default is governed by this file's own gate kind. A `with:`
        # value is also dangerous when it drives a reusable gate that is block.
        mode = ({n + 1 for n in defaults} if kind == "block" else set())
        if kind == "block":
            mode |= {key + 1 for key, _, _ in withs}
        for key_line, value_line, uses in withs:
            target = _workflow_path(uses)
            if target is None:
                continue
            target_text = text if target == path else (resolve(target) if resolve else None)
            if target_text is not None and gate_kind(target_text) == "block":
                # Both the key line and its value are valid diagnostics.
                mode.add(key_line + 1)
                mode.add(value_line + 1)
    else:
        in_run = fallback_run_lines(lines).__contains__
        mode = fallback_mode_lines(lines) if kind == "block" else set()

    found = []
    if REUSABLE.match(path) and added and kind is None:
        found.append((min(added), "gate without gate-kind"))
    for lineno in sorted(added):
        line = added[lineno]
        if COE_TRUE.match(line):
            found.append((lineno, "continue-on-error: true"))
        swallow = SWALLOW.search(line)
        if swallow and in_run(lineno):
            spelled = "|| true" if swallow.group(1) == "true" else "|| :"
            found.append((lineno, f"run step swallows a failure with '{spelled}'"))
        if lineno in mode:
            found.append((lineno, "mode set to warn/report/advisory"))
    return ([monitor] if monitor else []) + found


def main(argv):
    if len(argv) != 2:
        print("usage: no_warn_gate.py BASE_SHA HEAD_SHA", file=sys.stderr)
        return 2
    base, head = argv
    try:
        diff = git("diff", "-U0", "--no-color", f"{base}..{head}", "--", ".github/workflows", ".github/actions")
    except subprocess.CalledProcessError as exc:
        print(exc.stderr.strip() or "git diff failed", file=sys.stderr)
        return 2

    cache = {}

    def resolve(path):
        """Head content of a file named by a `uses:`, or None if absent."""
        if path not in cache:
            try:
                cache[path] = git("show", f"{head}:{path}")
            except subprocess.CalledProcessError:
                cache[path] = None
        return cache[path]

    bad = []
    for path, lines in added_lines(diff).items():
        if not is_target(path) or not lines:
            continue
        try:
            text = git("show", f"{head}:{path}")
        except subprocess.CalledProcessError:
            continue
        for lineno, reason in check_file(path, text, lines, resolve=resolve):
            bad.append(f"{path}:{lineno}: {reason}")

    if bad:
        for hit in bad:
            print(hit)
        return 1
    print("no-warn gate: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
