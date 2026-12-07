#!/usr/bin/env python3
"""Self-test for scripts/no_warn_gate.py.

Each case builds a throwaway git repo with a base and a head commit, runs the
real gate against them, and asserts the exit code and diagnostic. No network.
Run: python3 -m pytest scripts/test_no_warn_gate.py -q
"""
import os
import subprocess
import sys
import tempfile

GATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "no_warn_gate.py")
WF = ".github/workflows/ci.yml"

BASE = """name: ci
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: test
        run: |
          set -e
          echo hi
"""


def _git(d, *args):
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=d,
        check=True,
        capture_output=True,
    )


def _write(d, path, text):
    full = os.path.join(d, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as fh:
        fh.write(text)


def run_gate(base_text, head_text, path=WF, extra=None):
    """Run the gate over a base commit and a head commit; return (rc, stdout).

    `extra` writes unchanged support files (for example a reusable workflow a
    `with:` points at) into both commits.
    """
    extra = extra or {}
    with tempfile.TemporaryDirectory() as d:
        _git(d, "init", "-q")
        if base_text is not None:
            _write(d, path, base_text)
        for extra_path, extra_text in extra.items():
            _write(d, extra_path, extra_text)
        _git(d, "add", "-A")
        _git(d, "commit", "-qm", "base", "--allow-empty")
        base = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=d, check=True, capture_output=True, text=True
        ).stdout.strip()

        if head_text is not None:
            _write(d, path, head_text)
        _git(d, "add", "-A")
        _git(d, "commit", "-qm", "head", "--allow-empty")

        proc = subprocess.run(
            [sys.executable, "-I", GATE, base, "HEAD"],
            cwd=d,
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout


def assert_hit(head_text, reason, path=WF, base_text=BASE):
    rc, out = run_gate(base_text, head_text, path)
    assert rc == 1, out
    assert f"{path}:" in out and reason in out, out


def test_continue_on_error_true_fails():
    # (a), including the `${{ true }}` expression and case/spacing variants.
    for value in ("TRUE", "${{ true }}", '"${{true}}"\t'):
        head = BASE.replace(
            "      - name: test",
            f"      - name: tolerant\n        continue-on-error :  {value}\n      - name: test",
        )
        assert_hit(head, "continue-on-error: true")
    compact = BASE.replace("      - name: test", "      - continue-on-error: true\n        name: test")
    assert_hit(compact, "continue-on-error: true")


def test_swallowed_failure_in_run_fails():
    # (b), each spelling named by its OWN diagnostic -- asserting the shared
    # "|| true" text on a `|| :` fixture would pass on a gate that only knows
    # the first spelling.
    for swallow, reason in (("flaky || true", "|| true"), ("flaky || :", "|| :")):
        head = BASE.replace("          echo hi\n", f"          {swallow}\n")
        assert_hit(head, reason)


def test_advisory_mode_only_fails_in_block_gates():
    # (c) fails in a `# gate-kind: block` file, as a `with:` value and as an
    # input `default:`, and when the `with:` drives a block reusable workflow.
    call = """  call:
    uses: ./.github/workflows/reusable-x.yml
    with:
      fail_mode: advisory
"""
    assert_hit("# gate-kind: block\n" + BASE + call, "warn/report/advisory")

    input_head = """# gate-kind: block
name: ci
on:
  pull_request:
  workflow_call:
    inputs:
      report_mode:
        default: report
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: test
        run: echo hi
"""
    assert_hit(input_head, "warn/report/advisory")

    # A `with:` that targets a block reusable workflow fails even though this
    # file is not itself a block gate.
    rc, out = run_gate(
        BASE,
        BASE + call,
        extra={".github/workflows/reusable-x.yml": "# gate-kind: block\n" + BASE},
    )
    assert rc == 1 and "warn/report/advisory" in out, out

    # The same mode in a warn gate is allowed.
    rc, out = run_gate(BASE, "# gate-kind: warn\n" + BASE + call)
    assert rc == 0, out


def test_reusable_without_gate_kind_fails():
    path = ".github/workflows/reusable-x.yml"
    rc, out = run_gate(None, BASE, path=path)
    assert rc == 1, out
    assert "gate without gate-kind" in out, out
    # Adding the declaration clears it.
    rc, out = run_gate(None, "# gate-kind: warn\n" + BASE, path=path)
    assert rc == 0, out


def test_warning_annotation_in_run_passes():
    # ::warning is how the warn-ack check sees a warning; it is not a bypass.
    head = BASE.replace(
        "          echo hi\n", '          echo "::warning::this step is flaky"\n'
    )
    rc, out = run_gate(BASE, head)
    assert rc == 0, out


def test_removed_violation_passes():
    violator = BASE.replace(
        "      - name: test",
        "      - name: tolerant\n        continue-on-error: true\n      - name: test",
    ).replace("          echo hi\n", "          flaky || true\n")
    rc, out = run_gate(violator, BASE)
    assert rc == 0, out


def test_monitor_with_digest_owner_is_exempt():
    head = """# digest-owner: IAC-01
name: monitor
on:
  schedule:
    - cron: "0 6 * * *"
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: tolerant
        continue-on-error: true
        run: echo hi
"""
    rc, out = run_gate(None, head)
    assert rc == 0, out


def test_monitor_without_digest_owner_fails():
    head = """name: monitor
on:
  schedule:
    - cron: "0 6 * * *"
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: tolerant
        continue-on-error: true
        run: echo hi
"""
    rc, out = run_gate(None, head)
    assert rc == 1, out
    assert "monitor without digest-owner" in out, out


def test_invalid_yaml_still_catches_hits():
    head = """name: ci
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: tolerant
        run: |
          echo hi || true
        continue-on-error: true
broken: [
"""
    rc, out = run_gate(BASE, head)
    assert rc == 1, out
    assert f"{WF}:" in out and "|| true" in out, out
