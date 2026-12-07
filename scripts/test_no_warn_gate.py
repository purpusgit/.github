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


def run_gate(base_text, head_text, path=WF):
    """Run the gate over a base commit and a head commit; return (rc, stdout)."""
    with tempfile.TemporaryDirectory() as d:
        _git(d, "init", "-q")
        if base_text is not None:
            _write(d, path, base_text)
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


def test_advisory_mode_fails():
    # (c) as a `with:` value and as an input `default:`.
    with_head = BASE + """  call:
    uses: purpusgit/.github/.github/workflows/reusable-x.yml@main
    with:
      fail_mode: advisory
"""
    assert_hit(with_head, "warn/report/advisory")

    input_head = """name: ci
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


def test_warning_annotation_in_run_fails():
    head = BASE.replace(
        "          echo hi\n", '          echo "::warning::this step is flaky"\n'
    )
    assert_hit(head, "::warning")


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
