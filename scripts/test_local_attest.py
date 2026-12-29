#!/usr/bin/env python3
"""scripts/test_local_attest.py -- local_attest.lock_drift (spec-git-gate-audit §1.5, A5-GIT-A01, 24 Dec 2026) and
LOCK-SIBLINGS-1 (A2-PLATFORM-00, 29 Dec 2026).

A session whose `flutter pub get` rewrote the committed pubspec.lock must stop at once with "commit the lock pub
wrote", not run the whole suite and then fail on lock_sha256. An unchanged lock, or one that isn't committed, passes.
Temp git repos, no network, no Flutter."""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import local_attest as L  # noqa: E402


def repo(lock=None):
    d = tempfile.mkdtemp()
    g = ["git", "-C", d, "-c", "user.email=t@example.com", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", d], check=True)
    open(os.path.join(d, "pubspec.yaml"), "w").write("name: x\n")
    if lock is not None:
        open(os.path.join(d, "pubspec.lock"), "w").write(lock)
    subprocess.run(g + ["add", "-A"], check=True)
    subprocess.run(g + ["commit", "-qm", "init"], check=True)
    return d


class LockDrift(unittest.TestCase):
    def test_a_rewritten_committed_lock_stops_the_session(self):
        d = repo("packages:\n  a: 1.0.0\n")
        open(os.path.join(d, "pubspec.lock"), "w").write("packages:\n  a: 1.0.1\n")
        with self.assertRaises(SystemExit) as e:
            L.lock_drift(d)
        self.assertIn("commit the pubspec.lock it wrote", str(e.exception))

    def test_an_unchanged_committed_lock_passes(self):
        L.lock_drift(repo("packages:\n  a: 1.0.0\n"))

    def test_a_lock_that_is_not_committed_passes(self):
        d = repo()
        open(os.path.join(d, "pubspec.lock"), "w").write("packages:\n  a: 1.0.0\n")
        L.lock_drift(d)


LOCK = """packages:
  http:
    dependency: transitive
    description:
      name: http
      sha256: "%s"
      url: "https://pub.dev"
    source: hosted
    version: "%s"
  orbit_client_core:
    dependency: "direct main"
    description:
      path: "."
      ref: cwb
      resolved-ref: "%s"
      url: "git@github.com:purpusgit/pkg_orbit_client_core.git"
    source: git
    version: "%s"
  other_git:
    dependency: "direct main"
    description:
      path: "."
      ref: main
      resolved-ref: "%s"
      url: "https://github.com/someone/other_git.git"
    source: git
    version: "1.0.0"
sdks:
  dart: ">=3.8.0 <4.0.0"
"""


def lock(http="1.6.0", core="a" * 40, core_v="0.0.1", other="b" * 40):
    return LOCK % ("c" * 64, http, core, core_v, other)


class LockSiblings(unittest.TestCase):
    """A sibling package that merged between the session's run and CI's doesn't void the run; anything else does."""
    NOW = 1_800_000_000

    def check(self, ci_lock, age=1200, commit=False, **over):
        d = repo(lock() if commit else None)
        L.sdk, keep = (lambda root: {"framework": "f", "engine": "e", "dart": "3"}), L.sdk
        try:
            path = os.path.join(d, "pubspec.lock")
            open(path, "w").write(lock())
            tree = L.sh(["git", "rev-parse", "HEAD^{tree}"], cwd=d)
            a = L.fields(d, tree)
            a["lock_siblings_sha256"], a["siblings"] = L.sibling_lock(d)
            a["resolved_at"] = self.NOW - age
            a["key"] = L.key_of(a)
            a.update(over)
            open(path, "w").write(ci_lock)
            return L.mismatch(a, L.fields(d, tree), d, now=self.NOW)
        finally:
            L.sdk = keep

    def test_the_same_lock_is_accepted_at_any_age(self):
        self.assertIsNone(self.check(lock(), age=90000))

    def test_only_a_sibling_commit_moved(self):
        self.assertIsNone(self.check(lock(core="d" * 40)))

    def test_a_sibling_commit_that_lost_its_quotes(self):
        # pub quotes a commit that starts with a digit and leaves one that starts with a letter bare (pkg_orbit_japa#1500,
        # 29 Dec: "5a9c..." in the session, b8fc... in CI).
        ci = lock(core="b" + "d" * 39).replace('"b' + "d" * 39 + '"', "b" + "d" * 39)
        self.assertNotIn('"b' + "d" * 39, ci)
        self.assertIsNone(self.check(ci))

    def test_not_after_three_hours(self):
        self.assertEqual(self.check(lock(core="d" * 40), age=3 * 3600 + 1), "lock_sha256")

    def test_a_published_package_moved(self):
        self.assertEqual(self.check(lock(core="d" * 40, http="1.6.1")), "lock_sha256")

    def test_a_sibling_with_a_new_version_line(self):
        self.assertEqual(self.check(lock(core="d" * 40, core_v="0.0.2")), "lock_sha256")

    def test_someone_elses_git_package_moved(self):
        self.assertEqual(self.check(lock(other="d" * 40)), "lock_sha256")

    def test_a_committed_lock_must_match_exactly(self):
        self.assertEqual(self.check(lock(core="d" * 40), commit=True), "lock_sha256")

    def test_an_attestation_from_the_old_script(self):
        self.assertEqual(self.check(lock(core="d" * 40), lock_siblings_sha256=None), "lock_sha256")

    def test_other_fields_still_count(self):
        self.assertEqual(self.check(lock(core="d" * 40), suite_sha256="0" * 64), "suite_sha256")
        self.assertEqual(self.check(lock(core="d" * 40), key="0" * 64), "key")


if __name__ == "__main__":
    unittest.main()
