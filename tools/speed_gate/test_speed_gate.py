"""Tests for SPEED-1 G1/G2 (tools/speed_gate/speed_gate.py). No network."""
import os
import pathlib
import subprocess
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import speed_gate as sg  # noqa: E402

LIST = """codes: [MONEY, IDENTITY, REALTIME, FIRST_COME, SERVER_ANSWER, SECRETS, OTHERS_PRIVATE, LARGE_GLOBAL]
paths:
  MONEY:
    - "*/lib/*payment*"
  IDENTITY:
    - "app_x/lib/*otp*"   # only in app_x
  REALTIME: []
"""


def diff(path, *lines, start=1):
    body = "\n".join("+" + l for l in lines)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +{start},{len(lines)} @@\n{body}\n"


def codes_for(line):
    return sg.scan_line(line)


@pytest.mark.parametrize("line", [
    "child: CircularProgressIndicator(),",
    "const LinearProgressIndicator(value: p)",
    "CupertinoActivityIndicator.partiallyRevealed(progress: 1)",
    "Shimmer.fromColors(baseColor: a, highlightColor: b, child: c)",
    "Shimmer<int>(child: x)",
])
def test_g1_spinners(line):
    assert "G1" in codes_for(line)


@pytest.mark.parametrize("line", [
    "FirstLoadSkeleton()",
    "// CircularProgressIndicator()",  # handled by is_comment in find()
    "final shimmerColor = Colors.grey;",
    "RefreshIndicator(onRefresh: r, child: c)",
])
def test_g1_clean(line):
    if line.startswith("//"):
        assert sg.find(diff("lib/a.dart", line), {}, "o/r") == []
    else:
        assert "G1" not in codes_for(line)


@pytest.mark.parametrize("line", [
    "await http.put(Uri.parse(u), body: b);",
    "await http.delete(uri);",
    "await _dio.put('/v1/profile', data: d);",
    "dio.delete<void>(path)",
    "await httpClient.put(url, b);",
    "final r = await put('/orbit/user/me', body);",
    "return delete('$base/items/$id');",
    "await api.delete(endpoint);",
    "await _client.put(Uri.https(h, p), body: b)",
    "await repo.put(itemUrl, body)",
])
def test_g2_writes(line):
    assert "G2" in codes_for(line)


@pytest.mark.parametrize("line", [
    "await box.put(key, value);",
    "await box.delete(id);",
    "await _cache.put('k', v);",       # a local key, not a URL
    "await http.post(uri, body: b);",  # POST isn't covered yet (spec 3.2)
    "await dio.patch('/v1/x', data: d);",
    "await outbox.enqueue(write);",
    "final output = compute(x);",
    "map.update(k, (v) => v);",
])
def test_g2_clean(line):
    assert "G2" not in codes_for(line)


def test_find_reports_line_numbers_and_skips():
    d = diff("lib/screens/home.dart", "a", "child: CircularProgressIndicator(),", start=10)
    d += diff("lib/x.g.dart", "CircularProgressIndicator()")
    d += diff("lib/sync/outbox_sender.dart", "await http.put(u);")
    d += diff("test/a_test.dart", "CircularProgressIndicator()")
    f = sg.find(d, {}, "purpusgit/app_y")
    assert [(x.file, x.line) for x in f] == [("lib/screens/home.dart", 11)]
    assert f[0].message.startswith("SPEED-1 G1")


def test_client_core_is_skipped():
    d = diff("lib/a.dart", "CircularProgressIndicator()")
    assert sg.find(d, {}, "purpusgit/pkg_orbit_client_core") == []


def test_closed_list_exempts_by_repo_and_path():
    closed = sg.parse_closed_list(LIST)
    pay = diff("lib/features/payment/pay_screen.dart", "CircularProgressIndicator()", "await http.put(u);")
    otp = diff("lib/auth/otp_screen.dart", "CircularProgressIndicator()")
    assert sg.find(pay, closed, "purpusgit/any_app") == []
    assert sg.find(otp, closed, "purpusgit/app_x") == []
    assert len(sg.find(otp, closed, "purpusgit/app_y")) == 1


@pytest.mark.parametrize("bad", [
    "paths:\n  MONEY: []\n",                                   # no codes line
    "codes: [MONEY]\npaths:\n",                               # not the founder's eight
    LIST + "  NEW_CODE:\n    - \"*/lib/x*\"\n",               # unknown code
    LIST.replace('"*/lib/*payment*"', '"payment"'),            # not <repo>/<path>
    LIST + "  MONEY: []\n",                                    # code twice
    "codes: MONEY\n",                                          # codes not a list
])
def test_closed_list_rejects(bad):
    with pytest.raises(sg.ClosedListError):
        sg.parse_closed_list(bad)


def test_shipped_closed_list_parses():
    """The file proposed for coding-rules parses, if it sits next to this test."""
    p = pathlib.Path(__file__).with_name("closed-list.example.yaml")
    closed = sg.parse_closed_list(p.read_text())
    assert closed["MONEY"] and closed["IDENTITY"]


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def _repo_with_change(content):
    d = tempfile.mkdtemp()
    _git(d, "init", "-q", "-b", "main")
    pathlib.Path(d, "lib").mkdir()
    pathlib.Path(d, "lib/a.dart").write_text("old\n")
    _git(d, "add", ".")
    _git(d, "commit", "-qm", "base")
    _git(d, "checkout", "-qb", "pr")
    pathlib.Path(d, "lib/a.dart").write_text("old\n" + content + "\n")
    _git(d, "commit", "-qam", "change")
    return d


def _run(cwd, *args):
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "speed_gate.py")
    return subprocess.run([sys.executable, "-I", script, "main", *args], cwd=cwd,
                          capture_output=True, text=True, env={**os.environ, "GITHUB_REPOSITORY": "o/app"})


def test_main_not_live_without_closed_list():
    d = _repo_with_change("CircularProgressIndicator()")
    r = _run(d, os.path.join(d, "missing.yaml"))
    assert r.returncode == 0 and "not live yet" in r.stdout


def test_main_blocks_and_passes():
    lst = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
    lst.write(LIST)
    lst.close()
    assert _run(_repo_with_change("CircularProgressIndicator()"), lst.name).returncode == 1
    assert _run(_repo_with_change("FirstLoadSkeleton()"), lst.name).returncode == 0


def test_main_bad_closed_list_is_an_error():
    lst = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
    lst.write("codes: [MONEY]\n")
    lst.close()
    assert _run(_repo_with_change("x"), lst.name).returncode == 2
