#!/usr/bin/env python3
"""Tests for tools/speed_gate/speed_gate.py (SPEED-1).

Run: python3 -m pytest tools/speed_gate -q
"""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import speed_gate as G  # noqa: E402


def diff_for(path, lines):
    """A --unified=0 diff that adds `lines` at the top of `path`."""
    body = "".join("+" + line + "\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        f"{body}"
    )


class ParseAddedLines(unittest.TestCase):
    def test_only_added_lines_are_returned_with_new_line_numbers(self):
        diff = (
            "diff --git a/lib/a.dart b/lib/a.dart\n"
            "index 111..222 100644\n"
            "--- a/lib/a.dart\n"
            "+++ b/lib/a.dart\n"
            "@@ -1,3 +1,4 @@\n"
            " context one\n"
            "-removed\n"
            "+added one\n"
            " context two\n"
            "+added two\n"
        )
        self.assertEqual(
            G.parse_added_lines(diff),
            [("lib/a.dart", 2, "added one"), ("lib/a.dart", 4, "added two")],
        )

    def test_removed_lines_do_not_advance_the_new_counter(self):
        diff = (
            "diff --git a/lib/a.dart b/lib/a.dart\n"
            "--- a/lib/a.dart\n"
            "+++ b/lib/a.dart\n"
            "@@ -5,2 +5,1 @@\n"
            "-gone\n"
            "+kept\n"
        )
        self.assertEqual(G.parse_added_lines(diff), [("lib/a.dart", 5, "kept")])

    def test_header_lines_are_not_added_lines(self):
        diff = diff_for("lib/a.dart", ["+++ not a header", "plain"])
        self.assertEqual(
            G.parse_added_lines(diff),
            [("lib/a.dart", 1, "+++ not a header"), ("lib/a.dart", 2, "plain")],
        )


class G1(unittest.TestCase):
    def test_each_spinner_is_a_finding(self):
        for widget in (
            "CircularProgressIndicator",
            "LinearProgressIndicator",
            "CupertinoActivityIndicator",
            "RefreshProgressIndicator",
            "Shimmer",
        ):
            with self.subTest(widget=widget):
                diff = diff_for("lib/home.dart", [f"  child: {widget}()," if widget != "Shimmer" else "  child: Shimmer.fromColors(baseColor: c),"])
                findings = G.find(diff)
                self.assertEqual(len(findings), 1, findings)
                self.assertIn("SPEED-1 G1:", findings[0].message)

    def test_typed_const_and_named_constructor_forms(self):
        for line in (
            "const CircularProgressIndicator(),",
            "CircularProgressIndicator(strokeWidth: 2),",
            "LinearProgressIndicator<int>(),",
            "Shimmer.fromColors(baseColor: Colors.white, child: x),",
        ):
            with self.subTest(line=line):
                self.assertEqual(G.scan_line(line), ["G1"])

    def test_unrelated_widgets_are_clean(self):
        self.assertEqual(G.scan_line("FirstRunSkeleton(),"), [])
        self.assertEqual(G.scan_line("ButtonProgress(),"), [])


class G4(unittest.TestCase):
    def test_each_save_label_is_a_finding(self):
        for line in (
            "child: Text('Save'),",
            'child: Text("Submit"),',
            "child: Text('Update'),",
            'child: Text("Save changes"),',
            "label: 'save'.tr,",
            'label: "submit".tr,',
            "label: 'update'.tr,",
            "label: 'save_changes'.tr,",
            "label: AppStrings.save,",
            "label: AppStrings.submit,",
        ):
            with self.subTest(line=line):
                self.assertEqual(G.scan_line(line), ["G4"])

    def test_other_labels_are_clean(self):
        for line in (
            "child: Text('Save time'),",
            "child: Text('Saved'),",
            "label: 'submitter'.tr,",
            "label: AppStrings.savedAt,",
            "child: Text('Cancel'),",
        ):
            with self.subTest(line=line):
                self.assertEqual(G.scan_line(line), [])


class Skips(unittest.TestCase):
    def test_comment_lines_are_skipped(self):
        diff = diff_for(
            "lib/notes.dart",
            [
                "// CircularProgressIndicator(),",
                "/// Text('Save'),",
                " * Shimmer.fromColors(),",
                "/* Text('Submit'), */",
                "code: 1,",
            ],
        )
        self.assertEqual(G.find(diff), [])

    def test_non_lib_generated_and_non_dart_are_skipped(self):
        files = {
            "test/home_test.dart": "CircularProgressIndicator(),",
            "lib/model.g.dart": "CircularProgressIndicator(),",
            "lib/model.freezed.dart": "Text('Save'),",
            "lib/readme.md": "CircularProgressIndicator(),",
        }
        for path, line in files.items():
            with self.subTest(path=path):
                self.assertEqual(G.find(diff_for(path, [line])), [])

    def test_client_core_path_is_skipped(self):
        diff = diff_for(
            "lib/pkg_orbit_client_core/buttons.dart",
            ["CircularProgressIndicator(),", "Text('Save'),"],
        )
        self.assertEqual(G.find(diff), [])

    def test_client_core_repository_is_skipped(self):
        diff = diff_for("lib/buttons.dart", ["CircularProgressIndicator(),"])
        self.assertEqual(G.find(diff, repository="purpusgit/pkg_orbit_client_core"), [])

    def test_other_repository_is_scanned(self):
        diff = diff_for("lib/buttons.dart", ["CircularProgressIndicator(),"])
        self.assertEqual(len(G.find(diff, repository="purpusgit/pkg_goals")), 1)


class Exceptions(unittest.TestCase):
    def test_glob_with_reason_suppresses_the_file(self):
        diff = diff_for("lib/auth/sign_in.dart", ["CircularProgressIndicator(),"])
        exc = "lib/auth/sign_in.dart # sign-in needs a spinner while the OTP request is in flight\n"
        self.assertEqual(G.find(diff, exc), [])

    def test_glob_without_reason_is_itself_a_failure(self):
        diff = diff_for("lib/auth/sign_in.dart", ["CircularProgressIndicator(),"])
        exc = "lib/auth/sign_in.dart\n"
        findings = G.find(diff, exc)
        self.assertEqual(len(findings), 2, findings)
        self.assertEqual(findings[0].file, G.EXCEPTIONS_FILE)
        self.assertEqual(findings[0].line, 1)
        self.assertIn("no reason", findings[0].message)
        # The un-reasoned entry does not exempt anything.
        self.assertEqual(findings[1].file, "lib/auth/sign_in.dart")

    def test_empty_reason_is_a_failure(self):
        exc = "lib/auth/sign_in.dart #\n"
        findings = G.find("", exc)
        self.assertEqual(len(findings), 1)
        self.assertIn("no reason", findings[0].message)

    def test_blank_and_comment_lines_are_allowed(self):
        exc = "\n# closed list below\nlib/auth/sign_in.dart # sign-in\n"
        self.assertEqual(G.load_exceptions(exc), (["lib/auth/sign_in.dart"], []))

    def test_glob_does_not_match_a_different_file(self):
        diff = diff_for("lib/home.dart", ["CircularProgressIndicator(),"])
        exc = "lib/auth/*.dart # sign-in\n"
        findings = G.find(diff, exc)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].file, "lib/home.dart")

    def test_wildcard_glob_with_reason(self):
        diff = diff_for("lib/auth/otp_screen.dart", ["Text('Submit'),"])
        exc = "lib/auth/* # payment/OTP closed list\n"
        self.assertEqual(G.find(diff, exc), [])


class Main(unittest.TestCase):
    """End-to-end: a real git repo, a real base...HEAD diff, exit code 1."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.git("init", "-q", "-b", "main")
        self.write("lib/base.dart", "class Base {}\n")
        self.commit("base")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )

    def write(self, path, text):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def run_gate(self):
        old = os.getcwd()
        os.chdir(self.root)
        try:
            return G.main(["speed_gate.py", "main"])
        finally:
            os.chdir(old)

    def test_added_spinner_fails_with_annotation_and_line(self):
        self.write("lib/home.dart", "class Home {}\n")
        self.commit("clean")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.write(
            "lib/home.dart",
            "class Home {\n  Widget build() => CircularProgressIndicator();\n}\n",
        )
        self.commit("spinner")

        # main diffs main...HEAD, so point the branch name at the pre-spinner commit.
        self.git("branch", "-f", "base", base)
        old = os.getcwd()
        os.chdir(self.root)
        try:
            import contextlib
            import io

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = G.main(["speed_gate.py", "base"])
        finally:
            os.chdir(old)

        self.assertEqual(rc, 1)
        printed = out.getvalue()
        self.assertIn("lib/home.dart:2: SPEED-1 G1:", printed)
        self.assertIn("::error file=lib/home.dart,line=2::SPEED-1 G1:", printed)

    def test_clean_change_passes(self):
        self.write("lib/home.dart", "class Home {}\n")
        self.commit("clean")
        self.git("branch", "-f", "base", "HEAD~1")
        self.assertEqual(self.run_gate(), 0)


if __name__ == "__main__":
    unittest.main()
