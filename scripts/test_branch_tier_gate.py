#!/usr/bin/env python3
"""Self-test for scripts/branch_tier_gate.py (BRANCH-TIER-1 gate, CLOSE-A2-IAC-00 #172). Fixture API, no network.

Each case runs the real gate as a subprocess against a JSON file of canned GitHub API answers
(scripts/branch-tier-fixtures/) and asserts the exit code and, for RED cases, the diagnostics, so a gate that
never reds (or reds for the wrong reason, like a traceback) is caught. `drifted-test-repo.json` is the
"red on a test repo" proof: a repo whose default and tier branches drift every way the rule names.
"""
import json, os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
GATE = os.path.join(HERE, "branch_tier_gate.py")
FX = os.path.join(HERE, "branch-tier-fixtures")

# (name, fixture, extra args, want exit, substrings every one of which must be in stdout, substrings that must NOT be)
CASES = [
    ("Flutter repo on cwb/dev/master, a feature branch beside them", "flutter-clean.json", [], 0,
     ["branch-tier: ok"], ["::error"]),
    ("service repo on sandbox/dev/master", "service-clean.json", [], 0, ["branch-tier: ok"], ["::error"]),
    ("the drifted test repo is RED, naming every drift", "drifted-test-repo.json", ["--working-branch", "sandbox"], 1,
     ["::error title=branch-tier::default branch is `main`, BRANCH-TIER-1 says `sandbox`",
      "no `dev` branch (the QA tier)", "no `master` branch (the production tier)",
      "`cwb` is the Flutter working branch", "`main` is legacy", "`prod` is a second production name"], []),
    ("the drifted test repo without an override is still judged (service_ prefix)", "drifted-test-repo.json", [], 1,
     ["default branch is `main`"], []),
    ("report mode prints the same drift as warnings and exits 0", "drifted-test-repo.json", ["--mode", "report"], 0,
     ["::warning title=branch-tier::default branch is `main`"], ["::error"]),
    ("D3: a Flutter repo that still has a `sandbox` branch", "flutter-with-sandbox.json", [], 1,
     ["`sandbox` is the service working branch; Flutter repos use `cwb`"], ["default branch is"]),
    ("D1: master renamed away and made default, no dev", "service-master-renamed.json", [], 1,
     ["default branch is `claude/loving-darwin-fq4y8t`", "no `master` branch", "no `dev` branch"], []),
    ("a doc repo is not under BRANCH-TIER-1 and passes with a notice", "doc-repo.json", [], 0,
     ["not a Flutter (pkg_*, main_org_orbit) or service (service_*, bc_*) repo"], ["::error"]),
    ("an unreadable repo fails closed with exit 2", "unreadable.json", [], 2, ["HTTP 403", "failing closed"], []),
    ("PR into master whose head already holds master", "pr-master-parity.json", [], 0,
     ["master-only changes: none"], ["::error"]),
    ("PR into master that would drop master-only changes is RED", "pr-master-drops.json", [], 1,
     ["would drop what only `master` has", "ios/Runner/Info.plist", ".github/workflows/canary.yml",
      "old/removed.txt", "hotfix: iOS purpose strings", "PROMOTE-PARITY-1"], ["lib/main.dart", "body"]),
    ("PR into master whose head already carries the master-only changes", "pr-master-cherry-picked.json", [], 0,
     ["branch-tier: ok"], ["::error"]),
    ("PR into master, master-only merge commits with no file difference", "pr-master-merge-history.json", [], 0,
     ["branch-tier: ok"], ["::error"]),
    ("PR into master that would bring back a file master renamed", "pr-master-renamed-back.json", [], 1,
     ["lib/old_name.dart (master renamed it"], ["lib/new_name.dart (renamed"]),
    ("a PR into the working branch is not parity-checked", "pr-master-parity.json", ["--base-ref", "sandbox"], 0,
     ["branch-tier: ok"], ["master-only"]),
]


def load(name):
    with open(os.path.join(FX, name)) as fh:
        return json.load(fh)


def run(fixture_path, repo, args):
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GITHUB_STEP_SUMMARY")}
    return subprocess.run([sys.executable, "-I", GATE, "--repo", repo, "--fixture", fixture_path, *args],
                          capture_output=True, text=True, env=env)


def case(name, fixture, extra, want, must, must_not):
    fx = load(fixture)
    args = []
    if fx.get("base_ref"):
        args += ["--base-ref", fx["base_ref"], "--head-sha", fx["head_sha"]]
    r = run(os.path.join(FX, fixture), fx["repo"], args + extra)
    out = r.stdout + r.stderr
    missing = [s for s in must if s not in r.stdout]
    present = [s for s in must_not if s in r.stdout]
    ok = r.returncode == want and not missing and not present and "Traceback" not in out
    print(("  ✓ " if ok else "  ✗ ") + f"{name}: exit {r.returncode} (want {want})")
    if not ok:
        for s in missing:
            print(f"      missing: {s!r}")
        for s in present:
            print(f"      should not print: {s!r}")
        print("      " + out.replace("\n", "\n      "))
    return ok


def run_generated(fx, args):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(fx, fh)
    try:
        return run(fh.name, fx["repo"], args)
    finally:
        os.unlink(fh.name)


def cap_case():
    """A compare at GitHub's 300-file cap may be cut short, so it cannot be judged: fail closed (exit 2)."""
    fx = load("pr-master-parity.json")
    key = [k for k in fx["responses"] if "/compare/" in k][0]
    fx["responses"][key] = [200, {"ahead_by": 1, "commits": [{"sha": "f" * 40, "commit": {"message": "big"}}],
                                  "files": [{"filename": "f%d" % i, "status": "added", "sha": "1" * 40} for i in range(300)]}]
    res = run_generated(fx, ["--base-ref", "master", "--head-sha", fx["head_sha"]])
    ok = res.returncode == 2 and "300-file" in res.stdout and "failing closed" in res.stdout
    print(("  ✓ " if ok else "  ✗ ") + f"a compare at GitHub's 300-file cap fails closed: exit {res.returncode}")
    if not ok:
        print("      " + (res.stdout + res.stderr).replace("\n", "\n      "))
    return ok


def paging_case():
    """A repo with more than 100 branches: `master` only on page 2. A gate that reads one page reds here."""
    r = "/repos/purpusgit/pkg_orbit_paged"
    page1 = [{"name": "feature/%03d" % i} for i in range(97)] + [{"name": n} for n in ("cwb", "dev", "zz-1")]
    fx = {"repo": "purpusgit/pkg_orbit_paged", "responses": {
        r: [200, {"default_branch": "cwb"}],
        r + "/branches?per_page=100&page=1": [200, page1],
        r + "/branches?per_page=100&page=2": [200, [{"name": "master"}]]}}
    res = run_generated(fx, [])
    ok = res.returncode == 0 and "branch-tier: ok" in res.stdout
    print(("  ✓ " if ok else "  ✗ ") + f"branches read past the first page: exit {res.returncode}")
    if not ok:
        print("      " + (res.stdout + res.stderr).replace("\n", "\n      "))
    return ok


if __name__ == "__main__":
    results = [case(*c) for c in CASES] + [cap_case(), paging_case()]
    if not all(results):
        print("branch-tier gate self-test: RED")
        sys.exit(1)
    print(f"branch-tier gate self-test: {len(results)} cases GREEN")
