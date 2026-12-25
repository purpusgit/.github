"""Tests for the nightly security scanners (tools/security_scan/scan.py). No network, no real secret."""
import io
import json
import os
import sys
import tarfile

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import scan  # noqa: E402

FAKE = "not-a-real-" + "value-1234567890"


def leak(file, rule="generic-api-key", line=3, commit="abcdef0123456789"):
    return {"RuleID": rule, "File": file, "StartLine": line, "Commit": commit, "Secret": FAKE, "Match": "key=" + FAKE,
            "Author": "A Person", "Email": "person@example.com", "Message": FAKE}


def test_gitleaks_keeps_only_rule_file_and_line():
    out = json.dumps(scan.gitleaks_rows([leak("src/a.ts")], [leak("old.env")]))
    assert FAKE not in out and "Person" not in out and "example.com" not in out
    assert "src/a.ts" in out and "old.env (only in the history, commit abcdef012)" in out


def test_gitleaks_levels():
    today = [leak("src/a.ts"), leak("src/a.test.ts"), leak("docs/x.md"), leak("lib/firebase_options.dart"),
             leak("android/app/src/dev/google-services.json")]
    rows = scan.gitleaks_rows(today, [leak("gone.env"), leak("src/a.ts", line=99)])
    assert [r["severity"] for r in rows] == ["HIGH", "LOW", "LOW", "INFO", "INFO", "MEDIUM"]


def test_semgrep_drops_the_code_line():
    r = {"results": [{"check_id": "x.jwt", "path": "/repo/src/a.ts", "start": {"line": 7},
                      "extra": {"severity": "ERROR", "lines": FAKE, "message": FAKE, "metavars": {"$X": FAKE}}}]}
    rows = scan.semgrep_rows(r, "/repo")
    assert rows == [{"severity": "HIGH", "rule": "x.jwt", "file": "src/a.ts", "line": 7}]


def test_trivy_rows():
    r = {"Results": [{"Target": "package-lock.json", "Vulnerabilities": [
        {"VulnerabilityID": "CVE-1", "PkgName": "p", "InstalledVersion": "1.0", "FixedVersion": "1.1", "Severity": "CRITICAL"}] * 2,
        "Misconfigurations": [{"ID": "DS1", "Title": "root user", "Severity": "HIGH", "CauseMetadata":
                               {"StartLine": 2, "Code": {"Lines": [{"Content": FAKE}]}}}]}]}
    rows = scan.trivy_rows(r)
    assert [r["rule"] for r in rows] == ["CVE-1 p 1.0 (fixed in: 1.1)", "DS1 root user"]
    assert FAKE not in json.dumps(rows)
    assert scan.trivy_rows({}) == []


def test_base_images(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM --platform=linux/amd64 node:24 AS builder\nFROM builder AS two\nFROM ${BASE}\n"
                                         "FROM scratch\nFROM nginx:1\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "Dockerfile").write_text("FROM evil:1\n")
    assert scan.base_images(tmp_path) == ["nginx:1", "node:24"]


@pytest.mark.parametrize("url", ["http://dev.example.com", "https://app.example.com", "https://example.com",
                                 "https://notdev.example.com", "https://dev.example.com@evil.example", "https://qa.example.com:8443",
                                 "https://localhost", "https://10.0.0.1", ""])
def test_zap_refuses_anything_but_dev_and_qa(url):
    with pytest.raises(scan.Broken):
        scan.zap_target(url)


def test_zap_takes_dev_and_qa():
    assert scan.zap_target("https://dev.example.com/a?b=1") == "https://dev.example.com/"
    assert scan.zap_target("https://api.qa.example.com") == "https://api.qa.example.com/"


def test_zap_rows_hold_paths_only():
    r = {"site": [{"alerts": [{"pluginid": "1", "alert": "No header", "riskcode": "2", "instances": [
        {"uri": "https://dev.example.com/a?token=" + FAKE, "evidence": FAKE}, {"uri": "https://dev.example.com/b"}]}]}]}
    assert scan.zap_rows(r) == [{"severity": "MEDIUM", "rule": "1 No header", "file": "/a and 1 more", "line": ""}]


def test_a_changed_download_is_not_run(tmp_path, monkeypatch):
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode="w:gz"):
        pass
    monkeypatch.setattr(scan.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(blob.getvalue()))
    with pytest.raises(scan.Broken, match="checksum"):
        scan.fetch("trivy", str(tmp_path))


def call(monkeypatch, tmp_path, scanner):
    monkeypatch.setitem(scan.SCANNERS, "gitleaks", scanner)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "purpusgit/example")
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    return scan.main(["gitleaks", str(tmp_path), str(tmp_path / "out")])


def test_findings_never_fail_the_run(monkeypatch, tmp_path):
    assert call(monkeypatch, tmp_path, lambda *a: scan.gitleaks_rows([leak("src/a|b.ts")], [])) == 0
    md = (tmp_path / "summary.md").read_text()
    assert "1 high" in md and "a\\|b.ts" in md and FAKE not in md
    assert json.loads((tmp_path / "out" / "gitleaks.json").read_text())["findings"][0]["severity"] == "HIGH"


def test_a_scanner_that_did_not_run_is_never_green(monkeypatch, tmp_path, capsys):
    def broken(*a):
        raise scan.Broken("gitleaks stopped with exit code 2")
    assert call(monkeypatch, tmp_path, broken) == 1
    assert "did not run" in (tmp_path / "summary.md").read_text()
    assert not (tmp_path / "out" / "gitleaks.json").exists()


def test_run_keeps_the_scanners_output_off_the_log(capfd):
    scan.run([sys.executable, "-c", f"import sys; print('{FAKE}'); print('{FAKE}', file=sys.stderr)"], {0}, "x")
    with pytest.raises(scan.Broken) as e:
        scan.run([sys.executable, "-c", f"import sys; print('{FAKE}'); sys.exit(3)"], {0}, "x")
    out = capfd.readouterr()
    assert FAKE not in out.out + out.err + str(e.value)
