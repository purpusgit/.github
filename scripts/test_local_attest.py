#!/usr/bin/env python3
"""scripts/test_local_attest.py -- local_attest.lock_drift (spec-git-gate-audit §1.5, A5-GIT-A01, 24 Dec 2026).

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


if __name__ == "__main__":
    unittest.main()
