#!/usr/bin/env python3
"""scan.py: the nightly security scanners (platform task #32-S7, specs platform/PLATFORM-V2.md row S7).

    scan.py gitleaks <checkout> <out dir>                secrets, whole history of the checked-out branch
    scan.py trivy    <checkout> <out dir>                known holes in dependencies, Dockerfiles and base images
    scan.py semgrep  <checkout> <out dir>                risky code
    scan.py zap      <https url>  <out dir>              a passive look at one dev or QA web app

REPORT ONLY. Findings never fail the run: exit 0 whatever is found. Exit 1 means the scanner itself did not run
(a download, a checksum, a crash), so a broken scanner never reads as "nothing found".

NEVER PRINTS A SECRET. A finding is written as rule, severity, file and line. The matched text, the code line, the
commit's author and the scanner's own output are never printed, summarised or uploaded: `rows` are built from named
fields only, and the raw report is written to a private temporary folder that is deleted at the end.

Tools are pinned by version and sha256. Trivy stays on 0.69.3 on purpose: 0.69.4 to 0.69.6 were published by an
attacker (CVE-2026-33634), and trivy-action's tags were moved. Don't raise it without a new checksum from a release
the advisory (GHSA-69fq-xp46-6x23) calls clean, and never use trivy-action or setup-trivy here.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from collections import Counter

TOOLS = {
    "trivy": ("https://github.com/aquasecurity/trivy/releases/download/v0.69.3/trivy_0.69.3_Linux-64bit.tar.gz",
              "1816b632dfe529869c740c0913e36bd1629cb7688bd5634f4a858c1d57c88b75"),
    "gitleaks": ("https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz",
                 "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"),
    "zap": ("https://github.com/zaproxy/zaproxy/releases/download/v2.17.0/ZAP_2.17.0_Linux.tar.gz",
            "efe799aaa3627db683b43f00c9c210aea0b75c00cc8f0a0f0434d12bb3ddde5a"),
}
SEMGREP = "1.190.0"
SEMGREP_RULES = ["p/javascript", "p/typescript", "p/nodejs", "p/dockerfile", "p/github-actions"]
# ZAP only ever looks at a dev or QA address. Anything else is refused before a request is made.
ZAP_HOST = re.compile(r"^(?:[a-z0-9-]+\.)*(?:dev|qa)\.[a-z0-9.-]+$")
ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}
SHOWN = 200


class Broken(Exception):
    """The scanner did not run. Its message holds no scanner output."""


def fetch(tool, tmp):
    url, want = TOOLS[tool]
    path = os.path.join(tmp, tool + ".tar.gz")
    try:
        with urllib.request.urlopen(url, timeout=300) as r, open(path, "wb") as f:
            shutil.copyfileobj(r, f)
    except OSError as e:
        raise Broken(f"{tool} could not be downloaded ({type(e).__name__})")
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    if h.hexdigest() != want:
        raise Broken(f"{tool}: the download does not match its pinned checksum; not run")
    dest = os.path.join(tmp, tool)
    with tarfile.open(path) as t:
        t.extractall(dest, filter="data")
    return dest


def run(cmd, ok, what, cwd=None, env=None, timeout=2400):
    """Runs a scanner with its output kept off the log. `ok` is the exit codes that mean it ran."""
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Broken(f"{what} ran out of time")
    if p.returncode not in ok:
        raise Broken(f"{what} stopped with exit code {p.returncode}")


def load(path, what):
    try:
        with open(path, encoding="utf8") as f:
            return json.load(f)
    except (OSError, ValueError):
        raise Broken(f"{what} left no readable report")


def row(severity, rule, file, line=""):
    s = str(severity or "INFO").upper()
    return {"severity": s if s in ORDER else "INFO", "rule": str(rule), "file": str(file), "line": line}


# Firebase's app files hold keys that ship inside every app and web page: public by design, listed as info.
PUBLIC_FILE = re.compile(r"(^|/)(firebase_options[^/]*\.dart|google-services\.json|GoogleService-Info[^/]*\.plist)$")
# Test data, docs, samples and lock files are usually made-up values or checksums: listed as low, never dropped.
SAMPLE_FILE = re.compile(r"(^|/)(tests?|__tests__|fixtures?|mocks?|docs?|documentations?)/|\.(test|spec|sample|example|lock|md)$"
                         r"|\.(test|spec)\.[a-z]+$|(^|/)package-lock\.json$", re.I)


def gitleaks_rows(today, history):
    """`today` is the scan of the files as they are, `history` that of every commit. A secret only in the history has
    been seen by everyone with the repo, so it still needs changing; one in today's files is the easier to abuse."""
    now = {(f.get("RuleID"), f.get("File")) for f in today or []}
    rows, seen = [], set()
    for f, live in [(f, True) for f in today or []] + [(f, False) for f in history or []]:
        rule, file, line = f.get("RuleID", "unknown"), f.get("File", ""), f.get("StartLine", "")
        if (not live and (rule, file) in now) or (rule, file, line) in seen:
            continue
        seen.add((rule, file, line))
        level = "INFO" if PUBLIC_FILE.search(file) else "LOW" if SAMPLE_FILE.search(file) else "HIGH" if live else "MEDIUM"
        rows.append(row(level, rule, file, line) if live else
                    row(level, rule, f"{file} (only in the history, commit {str(f.get('Commit', ''))[:9]})", line))
    return rows


def gitleaks(target, tmp):
    exe = os.path.join(fetch("gitleaks", tmp), "gitleaks")
    reports = []
    for kind, where in (("dir", "."), ("git", ".")):
        out = os.path.join(tmp, f"gitleaks-{kind}.json")
        # --redact is a second lock: even the private temporary report holds no value.
        run([exe, kind, "--redact=100", "--no-banner", "--exit-code=0", "--report-format=json", f"--report-path={out}", where],
            {0}, "gitleaks", cwd=target)
        reports.append(load(out, "gitleaks"))
    return gitleaks_rows(*reports)


def base_images(target):
    """The public base images a Dockerfile builds on (build stages of the same file are left out)."""
    images = set()
    for d, dirs, files in os.walk(target):
        dirs[:] = [x for x in dirs if x not in ("node_modules", ".git")]
        for n in files:
            if not re.match(r"^Dockerfile(\..+)?$|.*\.Dockerfile$", n):
                continue
            stages = set()
            with open(os.path.join(d, n), encoding="utf8", errors="replace") as f:
                for line in f:
                    m = re.match(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
                    if not m:
                        continue
                    if m.group(1).lower() not in stages and "$" not in m.group(1) and m.group(1).lower() != "scratch":
                        images.add(m.group(1))
                    if m.group(2):
                        stages.add(m.group(2).lower())
    return sorted(images)


def trivy_rows(report, prefix=""):
    rows, seen = [], set()
    for res in report.get("Results") or []:
        where = prefix or res.get("Target", "")
        for v in res.get("Vulnerabilities") or []:
            fixed = v.get("FixedVersion") or "no fix yet"
            key = (v.get("VulnerabilityID"), v.get("PkgName"), v.get("InstalledVersion"), where)
            if key not in seen:
                seen.add(key)
                rows.append(row(v.get("Severity"), f"{v.get('VulnerabilityID')} {v.get('PkgName')} "
                                                   f"{v.get('InstalledVersion')} (fixed in: {fixed})", where))
        for m in res.get("Misconfigurations") or []:
            line = (m.get("CauseMetadata") or {}).get("StartLine", "")
            rows.append(row(m.get("Severity"), f"{m.get('ID')} {m.get('Title')}", where, line))
    return rows


def trivy(target, tmp):
    exe = os.path.join(fetch("trivy", tmp), "trivy")
    # A config or ignore file inside the scanned repo must not steer the scan.
    base = ["--cache-dir", os.path.join(tmp, "cache"), "--config", os.devnull, "--ignorefile", os.devnull, "--quiet",
            "--format", "json", "--severity", "MEDIUM,HIGH,CRITICAL"]
    out = os.path.join(tmp, "fs.json")
    run([exe, "fs", *base, "--scanners", "vuln,misconfig", "--output", out, target], {0}, "trivy")
    rows = trivy_rows(load(out, "trivy"))
    for i, image in enumerate(base_images(target)):
        out = os.path.join(tmp, f"image{i}.json")
        run([exe, "image", *base, "--image-src", "remote", "--scanners", "vuln", "--output", out, image], {0},
            f"trivy on the base image {image}")
        rows += trivy_rows(load(out, "trivy"), prefix=f"base image {image}")
    return rows


SEMGREP_LEVEL = {"ERROR": "HIGH", "WARNING": "MEDIUM", "INFO": "LOW"}


def semgrep_rows(report, root):
    rows = []
    for r in report.get("results") or []:
        extra = r.get("extra") or {}
        path = r.get("path", "")
        rel = os.path.relpath(path, root) if os.path.isabs(path) else path
        sev = extra.get("severity", "")
        rows.append(row(SEMGREP_LEVEL.get(sev, sev), r.get("check_id", "unknown"), rel, (r.get("start") or {}).get("line", "")))
    return rows


def semgrep(target, tmp):
    venv = os.path.join(tmp, "semgrep")
    run([sys.executable, "-m", "venv", venv], {0}, "the semgrep environment")
    run([os.path.join(venv, "bin", "pip"), "install", "-q", "--disable-pip-version-check", f"semgrep=={SEMGREP}"], {0},
        "the semgrep install")
    out = os.path.join(tmp, "semgrep.json")
    env = {**os.environ, "SEMGREP_SEND_METRICS": "off", "SEMGREP_ENABLE_VERSION_CHECK": "0", "HOME": tmp,
           "PATH": os.path.join(venv, "bin") + os.pathsep + os.environ.get("PATH", "")}
    cmd = [os.path.join(venv, "bin", "semgrep"), "scan", "--json", "--output", out, "--metrics=off", "--quiet",
           "--disable-version-check", "--jobs", "2", "--timeout", "20"]
    for rule in SEMGREP_RULES:
        cmd += ["--config", rule]
    run([*cmd, target], {0}, "semgrep", env=env)
    return semgrep_rows(load(out, "semgrep"), target)


ZAP_RISK = {"3": "HIGH", "2": "MEDIUM", "1": "LOW", "0": "INFO"}


def zap_target(url):
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not ZAP_HOST.match(u.hostname or "") or u.username or u.port:
        raise Broken("the web address must be https and a dev or QA one (dev.<domain> or qa.<domain>)")
    return f"https://{u.hostname}/"


def zap_rows(report):
    rows = []
    for site in report.get("site") or []:
        for a in site.get("alerts") or []:
            urls = sorted({urllib.parse.urlsplit(i.get("uri", "")).path or "/" for i in a.get("instances") or []})
            where = (urls[0] if urls else "/") + (f" and {len(urls) - 1} more" if len(urls) > 1 else "")
            rows.append(row(ZAP_RISK.get(str(a.get("riskcode"))), f"{a.get('pluginid')} {a.get('alert') or a.get('name')}", where))
    return rows


def zap(target, tmp):
    url = zap_target(target)
    home = os.path.join(tmp, "zaphome")
    exe = os.path.join(fetch("zap", tmp), "ZAP_2.17.0", "zap.sh")
    os.chmod(exe, 0o755)
    # The baseline scan: a short crawl and passive rules only. No active scan job, so nothing is attacked or written.
    plan = {
        "env": {"contexts": [{"name": "site", "urls": [url], "includePaths": [re.escape(url) + ".*"]}],
                "parameters": {"failOnError": True, "progressToStdout": False}},
        "jobs": [
            {"type": "passiveScan-config", "parameters": {"maxAlertsPerRule": 10, "scanOnlyInScope": True}},
            {"type": "spider", "parameters": {"context": "site", "maxDuration": 2, "maxDepth": 5, "postForm": False,
                                               "processForm": False}},
            {"type": "passiveScan-wait", "parameters": {"maxDuration": 5}},
            {"type": "report", "parameters": {"template": "traditional-json", "reportDir": tmp, "reportFile": "zap.json"}},
        ],
    }
    path = os.path.join(tmp, "plan.yaml")
    with open(path, "w", encoding="utf8") as f:
        json.dump(plan, f)  # JSON is YAML
    # Exit 2 is "finished with warnings"; anything else but 0 did not finish.
    run([exe, "-cmd", "-silent", "-dir", home, "-autorun", path], {0, 2}, "zap", timeout=1200)
    report = load(os.path.join(tmp, "zap.json"), "zap")
    if not report.get("site"):
        raise Broken("zap reached no page of the site")
    return zap_rows(report)


def cell(v):
    return re.sub(r"[\r\n]+", " ", str(v)).replace("|", "\\|").replace("`", "'")[:220]


def markdown(tool, name, rows):
    count = Counter(r["severity"] for r in rows)
    counts = ", ".join(f"{count[s]} {s.lower()}" for s in ORDER if count[s]) or "nothing found"
    md = [f"### {tool}: {cell(name)}", "", f"**{counts}.** Report only: this never blocks a merge.", ""]
    if rows:
        md += ["| Severity | Rule | File | Line |", "|---|---|---|---|"]
        md += [f"| {r['severity'].lower()} | {cell(r['rule'])} | {cell(r['file'])} | {cell(r['line'])} |" for r in rows[:SHOWN]]
        if len(rows) > SHOWN:
            md += ["", f"The first {SHOWN} of {len(rows)}. All of them are in the run's `security-{tool}` file."]
    return "\n".join(md) + "\n"


SCANNERS = {"gitleaks": gitleaks, "trivy": trivy, "semgrep": semgrep, "zap": zap}


def main(argv):
    if len(argv) != 3 or argv[0] not in SCANNERS:
        print(__doc__)
        return 2
    tool, target, out = argv
    os.makedirs(out, exist_ok=True)
    if tool != "zap":
        target = os.path.realpath(target)
    name = os.environ.get("GITHUB_REPOSITORY", os.path.basename(target)) if tool != "zap" else target
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    with tempfile.TemporaryDirectory(prefix="scan-", dir=os.environ.get("RUNNER_TEMP")) as tmp:
        try:
            rows = SCANNERS[tool](target, tmp)
        except Broken as e:
            print(f"::error::{tool} did not run, so this says nothing about the code: {e}")
            if summary:
                with open(summary, "a", encoding="utf8") as f:
                    f.write(f"### {tool}: did not run\n\n{cell(e)}. This says nothing about the code.\n")
            return 1
    rows.sort(key=lambda r: (ORDER[r["severity"]], r["file"], r["rule"], str(r["line"])))
    with open(os.path.join(out, f"{tool}.json"), "w", encoding="utf8") as f:
        json.dump({"tool": tool, "target": name, "findings": rows}, f, indent=1)
    md = markdown(tool, name, rows)
    if summary:
        with open(summary, "a", encoding="utf8") as f:
            f.write(md)
    print(md.split("\n")[0].lstrip("# "), "-", md.split("\n")[2].replace("*", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
