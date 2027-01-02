#!/usr/bin/env python3
"""BRANCH-TIER-1 branch-tier gate (CLOSE-A2-IAC-00 #172). Run as `python3 -I scripts/branch_tier_gate.py`.

The rule (coding-rules rules/branch-tier-1-cwb-and-sandbox-are-one-tier.md and ci-git/git-workflow-guidelines.md,
as the 25 Dec branch audit, specs current-infra/specs/git/branch-audit-25dec.md, lays it out):

  tier                          Flutter repos (pkg_*, main_org_orbit)   service repos (service_*, bc_*)
  working branch = DEFAULT      cwb                                     sandbox
  QA                            dev                                     dev
  production                    master                                  master
  nothing else long-lived       `main` is legacy; no `prod`/`production`; no second working-branch name

Two checks, read from the GitHub API (no checkout of the repo):
  1. drift: the default branch is the family's working branch, `dev` and `master` exist, and none of `main`,
     `prod`, `production` or the other family's working-branch name exists as a branch (archive them as tags).
  2. parity (only for a PR whose base is `master`): promotes here are tree-preserving (PROMOTE-PARITY-1,
     PROMOTE-LOCK-1), so the promote makes master's tree equal to the PR head's. Every file that master changed
     since the merge base must therefore already be the same in the head; one that is not would be dropped.

Args: --repo owner/name (required), --working-branch NAME (override the family; use it for a repo whose name
has no family prefix), --base-ref BRANCH and --head-sha SHA (the PR's; parity runs when base is master),
--mode block (default; findings exit 1) | report (findings are warnings, exit 0), --fixture FILE (canned API
answers: {"responses": {"/repos/...": [status, body]}}, for the self-test). Env: GITHUB_TOKEN, GITHUB_STEP_SUMMARY.
Exit 0 clean (or report mode), 1 findings in block mode, 2 anything unreadable (fails closed in both modes).
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

TITLE = "branch-tier"
QA, PROD = "dev", "master"
FLUTTER, SERVICE = "cwb", "sandbox"
LEGACY = {"main": "`main` is legacy (\"do not target\"): archive it as a tag",
          "prod": "`prod` is a second production name (production is `master`): archive it as a tag",
          "production": "`production` is a second production name (production is `master`): archive it as a tag"}
COMPARE_CAP = 300  # GitHub's compare lists at most 300 files; at the cap the list may be cut, so it cannot be judged


class Unreadable(Exception):
    """An API answer the gate needs could not be read: fail closed (exit 2)."""


class Api:
    def __init__(self, token=""):
        self.token = token

    def get(self, path):
        req = urllib.request.Request("https://api.github.com" + path,
                                     headers={"Accept": "application/vnd.github+json", "User-Agent": "branch-tier-gate"})
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, None
        except (urllib.error.URLError, OSError, ValueError):
            return 0, None


class FixtureApi:
    def __init__(self, path):
        with open(path) as fh:
            self.responses = json.load(fh)["responses"]

    def get(self, path):
        st, body = self.responses.get(path, [404, None])
        return st, body


def need(api, path, what, kind=dict):
    st, data = api.get(path)
    if st != 200 or not isinstance(data, kind):
        raise Unreadable("cannot read %s (HTTP %s)" % (what, st))
    return data


def family(repo_name):
    """-> the working-branch name BRANCH-TIER-1 gives this repo, or None when the repo is outside the rule."""
    if repo_name.startswith("pkg_") or repo_name == "main_org_orbit":
        return FLUTTER
    if repo_name.startswith(("service_", "bc_")):
        return SERVICE
    return None


def branches(api, repo):
    out = []
    for page in range(1, 51):
        data = need(api, "/repos/%s/branches?per_page=100&page=%d" % (repo, page), "the branch list", list)
        out += [b["name"] for b in data]
        if len(data) < 100:
            return out
    raise Unreadable("more than 5000 branches")


def drift(default, names, working):
    other = SERVICE if working == FLUTTER else FLUTTER
    have = set(names)
    found = []
    if default != working:
        found.append("default branch is `%s`, BRANCH-TIER-1 says `%s` (the working branch is the default)" % (default, working))
    if working not in have:
        found.append("no `%s` branch (the working tier)" % working)
    if QA not in have:
        found.append("no `dev` branch (the QA tier)")
    if PROD not in have:
        found.append("no `master` branch (the production tier)")
    if other in have:
        found.append("`%s` is the %s working branch; %s repos use `%s`: archive it as a tag"
                     % (other, "service" if other == SERVICE else "Flutter", "Flutter" if working == FLUTTER else "service", working))
    for name in sorted(have & set(LEGACY)):
        found.append(LEGACY[name])
    return found


def parity(api, repo, head_sha):
    """-> (findings, note). Files master changed since the merge base whose content the PR head does not carry."""
    cmp = need(api, "/repos/%s/compare/%s...%s" % (repo, head_sha, PROD), "master against the PR head")
    if not cmp.get("ahead_by"):
        return [], "master-only changes: none"
    files = cmp.get("files") or []
    if len(files) >= COMPARE_CAP:
        raise Unreadable("master's changes since the merge base hit GitHub's 300-file compare cap")
    if not files:
        return [], "master-only commits: %d, with no file difference (merge history only)" % cmp["ahead_by"]
    tree = need(api, "/repos/%s/git/trees/%s?recursive=1" % (repo, head_sha), "the PR head's tree")
    if tree.get("truncated"):
        raise Unreadable("the PR head's tree is truncated by the API")
    head = {e["path"]: e.get("sha") for e in tree.get("tree", []) if e.get("type") == "blob"}
    dropped = []
    for f in files:
        path, status = f.get("filename", ""), f.get("status", "")
        if status == "removed":
            if path in head:
                dropped.append("%s (master deleted it; the promote would bring it back)" % path)
            continue
        if status == "renamed" and f.get("previous_filename") in head:
            dropped.append("%s (master renamed it to %s; the promote would bring the old name back)" % (f["previous_filename"], path))
        if head.get(path) != f.get("sha"):
            dropped.append("%s (%s on master; %s in the PR head)" % (path, status or "changed", "different" if path in head else "missing"))
    if not dropped:
        return [], "master-only commits: %d, every change already in the PR head" % cmp["ahead_by"]
    subjects = ["%s %s" % (c.get("sha", "")[:7], ((c.get("commit") or {}).get("message") or "").splitlines()[0] if (c.get("commit") or {}).get("message") else "")
                for c in (cmp.get("commits") or [])[:10]]
    msg = ("this PR into `master` would drop what only `master` has (promotes are tree-preserving, PROMOTE-PARITY-1): "
           "back-merge master into the working branch first. Files: %s. Master-only commits: %s"
           % ("; ".join(dropped[:20]) + (" and %d more" % (len(dropped) - 20) if len(dropped) > 20 else ""),
              "; ".join(subjects) or "(not listed)"))
    return [msg], ""


def main(argv=None, env=None):
    env = os.environ if env is None else env
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo", required=True)
    p.add_argument("--working-branch", default="")
    p.add_argument("--base-ref", default="")
    p.add_argument("--head-sha", default="")
    p.add_argument("--mode", choices=("block", "report"), default="block")
    p.add_argument("--fixture", default="")
    a = p.parse_args(argv)
    api = FixtureApi(a.fixture) if a.fixture else Api(env.get("GITHUB_TOKEN", ""))
    name = a.repo.split("/")[-1]
    working = a.working_branch or family(name)
    notes, findings = [], []
    try:
        if a.working_branch and a.working_branch not in (FLUTTER, SERVICE):
            raise Unreadable("--working-branch must be `cwb` or `sandbox`, not `%s`" % a.working_branch)
        if working is None:
            print("::notice title=%s::%s is not a Flutter (pkg_*, main_org_orbit) or service (service_*, bc_*) repo, so "
                  "BRANCH-TIER-1 does not cover it; nothing to check (pass --working-branch to judge it anyway)" % (TITLE, a.repo))
            print("branch-tier: ok (not covered)")
            return 0
        info = need(api, "/repos/%s" % a.repo, "the repository")
        findings += drift(info.get("default_branch", ""), branches(api, a.repo), working)
        if a.base_ref == PROD:
            if not a.head_sha:
                raise Unreadable("a PR into master needs --head-sha for the parity check")
            f, note = parity(api, a.repo, a.head_sha)
            findings += f
            if note:
                notes.append(note)
    except Unreadable as e:
        print("::error title=%s::%s: failing closed" % (TITLE, e))
        return 2
    level = "error" if a.mode == "block" else "warning"
    for f in findings:
        print("::%s title=%s::%s" % (level, TITLE, f))
    for n in notes:
        print("::notice title=%s::%s" % (TITLE, n))
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write("### branch-tier (BRANCH-TIER-1, %s, working branch `%s`)\n%s\n"
                     % (a.mode, working, "\n".join("- " + x for x in findings + notes) or "- no drift"))
    if findings:
        print("branch-tier: %d finding(s) against BRANCH-TIER-1 (%s mode)" % (len(findings), a.mode))
        return 1 if a.mode == "block" else 0
    print("branch-tier: ok (%s, working branch `%s`)" % (a.repo, working))
    return 0


if __name__ == "__main__":
    sys.exit(main())
