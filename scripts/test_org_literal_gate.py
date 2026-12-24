#!/usr/bin/env python3
"""Self-test for scripts/org_literal_gate.py: temp git repos, no network. Run: python3 scripts/test_org_literal_gate.py"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import org_literal_gate as G  # noqa: E402

LIT = "SELECT 1 FROM org_n.org_member\n"
CLEAN = "SELECT 1 FROM ${schema}.org_member\n"
A = "src/a.sql.ts"


def pins(files, exempt=None):
    return json.dumps({"files": files, "exempt": exempt or {}})


class Gate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        self.sh("init", "-q", "-b", "main")
        self.sh("config", "user.email", "t@example.com")
        self.sh("config", "user.name", "t")

    def sh(self, *args):
        subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)

    def commit(self, files):
        for path, text in files.items():
            full = os.path.join(self.repo, path)
            if text is None:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(text)
        self.sh("add", "-A")
        self.sh("commit", "-q", "--allow-empty", "-m", "x")

    def run_gate(self, base, head, mode="block"):
        self.commit(base)
        self.sh("checkout", "-q", "-b", "pr")
        self.commit(head)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = G.main(["--repo", self.repo, "--base-ref", "main", "--mode", mode])
        return rc, out.getvalue()

    BASE = {A: LIT * 2, "src/b.ts": CLEAN, G.BASELINE: pins({A: 2})}

    def check(self, head, rc, text="", base=None):
        got, out = self.run_gate(base or self.BASE, head)
        self.assertEqual(got, rc, out)
        self.assertIn(text, out)

    def test_clean_change_passes(self):
        self.check({"src/b.ts": CLEAN * 2}, 0)

    def test_new_file_with_a_literal_fails(self):
        self.check({"src/c.ts": LIT}, 1, "src/c.ts: 1 line(s)")

    def test_one_more_line_in_a_listed_file_fails(self):
        self.check({A: LIT * 3}, 1, "3 line(s) name `org_n.` directly, 2 allowed")

    def test_moving_a_line_to_another_file_fails(self):
        self.check({A: LIT, "src/b.ts": LIT, G.BASELINE: pins({A: 1})}, 1, "src/b.ts")

    def test_quoted_and_comment_forms_count(self):
        self.check({"src/c.ts": "// see `org_n`.kyc\n"}, 1, "src/c.ts")

    def test_lowering_with_the_baseline_passes(self):
        self.check({A: LIT, G.BASELINE: pins({A: 1})}, 0)

    def test_emptying_a_file_and_dropping_its_entry_passes(self):
        self.check({A: CLEAN, G.BASELINE: pins({})}, 0)

    def test_lowering_without_the_baseline_fails(self):
        self.check({A: LIT}, 1, "lower it in this PR")

    def test_raising_the_baseline_fails(self):
        self.check({A: LIT * 3, G.BASELINE: pins({A: 3})}, 1, "baseline raised from 2 to 3")

    def test_listing_a_new_file_fails(self):
        self.check({"src/c.ts": LIT, G.BASELINE: pins({A: 2, "src/c.ts": 1})}, 1, "baseline raised from 0 to 1")

    def test_lowering_only_the_baseline_fails(self):
        self.check({G.BASELINE: pins({A: 1})}, 1, "2 line(s) name")

    def test_removing_the_baseline_fails(self):
        self.check({G.BASELINE: None}, 1, "was removed")

    def test_a_rename_keeps_its_count(self):
        body = LIT * 2 + CLEAN * 20
        self.check({A: None, "src/z.ts": body, G.BASELINE: pins({"src/z.ts": 2})}, 0,
                   base={A: body, G.BASELINE: pins({A: 2})})

    def test_a_new_exemption_fails(self):
        self.check({"src/c.ts": LIT, G.BASELINE: pins({A: 2}, {"src/c.ts": "because"})}, 1, "a new exemption")

    def test_an_exempt_file_may_grow(self):
        self.check({"db/grants.sql": LIT * 9}, 0,
                   base={"db/grants.sql": LIT, G.BASELINE: pins({}, {"db/grants.sql": "generated"})})

    def test_tests_and_fixtures_are_not_scanned(self):
        self.check({p: LIT for p in ("test/a.ts", "src/a.test.ts", "src/x.check.ts", "ci/seed.sql", "src/fixtures/a.sql", "README.md")}, 0)

    def test_an_old_migration_is_history_and_a_new_one_is_scanned(self):
        base = {**self.BASE, "src/migrations/1.sql": LIT}
        self.check({"src/migrations/1.sql": LIT * 2}, 0, base=base)

    def test_a_new_migration_with_a_literal_fails(self):
        self.check({"src/migrations/2.sql": LIT}, 1, "src/migrations/2.sql")

    def test_an_old_mismatch_only_warns_an_unrelated_pr(self):
        self.check({"src/b.ts": CLEAN * 2}, 0, "not from this PR", base={**self.BASE, "src/old.ts": LIT})

    def test_an_ungated_repo_passes(self):
        self.check({A: LIT * 5}, 0, "isn't gated", base={A: LIT})

    def test_seeding_needs_true_counts(self):
        self.check({G.BASELINE: pins({A: 1})}, 1, "2 line(s) name", base={A: LIT * 2})

    def test_seed_output_passes(self):
        self.commit({A: LIT * 2, "src/migrations/1.sql": LIT, "test/a.ts": LIT})
        text = G.seed(self.repo)
        self.assertEqual(json.loads(text), {"files": {A: 2}, "exempt": {}})
        rc, out = self.run_gate({}, {G.BASELINE: text})
        self.assertEqual(rc, 0, out)

    def test_an_empty_scope_and_bad_json_stop_the_gate(self):
        self.check({"README.md": "y"}, 2, "no file in scope", base={G.BASELINE: pins({})})

    def test_bad_json_stops_the_gate(self):
        self.check({G.BASELINE: "{"}, 2, "isn't valid JSON")

    def test_a_missing_base_stops_the_gate(self):
        self.commit(self.BASE)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(G.main(["--repo", self.repo, "--base-ref", "origin/none"]), 2)

    def test_report_mode_never_fails(self):
        rc, out = self.run_gate(self.BASE, {"src/c.ts": LIT}, mode="report")
        self.assertEqual(rc, 0)
        self.assertIn("::warning", out)


if __name__ == "__main__":
    unittest.main()
