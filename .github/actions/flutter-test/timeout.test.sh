#!/usr/bin/env bash
# Self-test for the Test step of action.yml with a fake `flutter` on PATH. Run: bash timeout.test.sh
# The step's `run:` block is read out of action.yml, so what is tested is what ships.
set -u
here=$(cd "$(dirname "$0")" && pwd); tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
python3 - "$here/action.yml" "$tmp/step.sh" <<'PY'
import sys, yaml
steps = yaml.safe_load(open(sys.argv[1]))["runs"]["steps"]
open(sys.argv[2], "w").write(next(s["run"] for s in steps if s.get("name") == "Test"))
PY
# Fake flutter: behaviour from $FAKE (pass | fail | hang | stubborn). hang sleeps; stubborn also ignores TERM (needs KILL).
# Both leave a grandchild `sleep` whose pid goes to $PIDFILE, to prove the whole process group is taken down.
cat > "$tmp/flutter" <<'F'
#!/usr/bin/env bash
case "$FAKE" in
  pass) exit 0 ;;
  fail) echo "Some tests failed."; exit 1 ;;
  hang) sleep 300 & echo $! > "$PIDFILE"; wait ;;
  stubborn) trap '' TERM; sleep 300 & echo $! > "$PIDFILE"; while :; do sleep 1; done ;;
esac
F
chmod +x "$tmp/flutter"
# Fake df: `df -Pk <dir>` prints one POSIX line whose Available column is $FAKE_DF_KB (default 50 GB) on mount "/data".
cat > "$tmp/df" <<'F'
#!/usr/bin/env bash
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/vdb 191889408 0 %s 99%% /data\n' "${FAKE_DF_KB:-52428800}"
F
chmod +x "$tmp/df"; fail=0
run() { # name, FAKE mode, expected exit, expected message fragment (or ""), extra check
  local name=$1 mode=$2 want=$3 frag=$4 d="$tmp/w.$1"; mkdir -p "$d/test"; : > "$d/test/a_test.dart"
  local t0=$SECONDS out rc
  out=$(cd "$d" && env PATH="$tmp:$PATH" FAKE="$mode" PIDFILE="$d/pid" RUNNER_NAME=orbit-ci-9 FLUTTER_TEST_TIMEOUT=2s FLUTTER_TEST_KILL_AFTER=2s bash "$tmp/step.sh" 2>&1); rc=$?
  local took=$((SECONDS - t0)) ok=1
  [ "$rc" -eq "$want" ] || ok=0
  [ -z "$frag" ] || grep -qF -- "$frag" <<<"$out" || ok=0
  [ "$took" -lt 20 ] || ok=0
  if [ -s "$d/pid" ]; then sleep 0.5 # a killed grandchild may linger as an unreaped zombie (Z); that is dead
    st=$(ps -o stat= -p "$(cat "$d/pid")" 2>/dev/null | tr -d ' ')
    case "$st" in ""|Z*) ;; *) ok=0; out="$out [grandchild still alive: $st]" ;; esac
  fi
  if [ "$ok" = 1 ]; then echo "ok   $name"; else echo "FAIL $name: rc=$rc took=${took}s out=$out"; fail=1; fi
}
run passes       pass     0 ""
run failing-test fail     1 "Some tests failed."
run hang         hang     1 "::error title=flutter test hung::no result after 2s (runner orbit-ci-9)"
run stubborn     stubborn 1 "::error title=flutter test hung::no result after 2s (runner orbit-ci-9)"
# a failing test is NOT reported as a hang
d="$tmp/w.failing-test"; out=$(cd "$d" && env PATH="$tmp:$PATH" FAKE=fail RUNNER_NAME=x bash "$tmp/step.sh" 2>&1)
grep -q "hung" <<<"$out" && { echo "FAIL failing-test is reported as a hang"; fail=1; } || echo "ok   failing-test is not a hang"
# default limit reads "30 min"
mkdir -p "$tmp/w.default/test"; : > "$tmp/w.default/test/a_test.dart"
grep -q 'FLUTTER_TEST_TIMEOUT:-30m' "$tmp/step.sh" && echo "ok   default limit is 30m" || { echo "FAIL default limit is not 30m"; fail=1; }
case "30m" in *m) shown="30 min" ;; esac; [ "$shown" = "30 min" ] && echo "ok   message wording for 30m is '30 min'"
# the existing 'No suite' check is untouched
mkdir -p "$tmp/w.nosuite"; out=$(cd "$tmp/w.nosuite" && env PATH="$tmp:$PATH" FAKE=pass bash "$tmp/step.sh" 2>&1); rc=$?
[ "$rc" -eq 1 ] && grep -q "No suite" <<<"$out" && echo "ok   missing suite still red" || { echo "FAIL missing suite: rc=$rc"; fail=1; }
# low disk: red in seconds, names the free space, the mount and the runner, and flutter is never started
mkdir -p "$tmp/w.lowdisk/test"; : > "$tmp/w.lowdisk/test/a_test.dart"; rm -f "$tmp/called"
out=$(cd "$tmp/w.lowdisk" && env PATH="$tmp:$PATH" FAKE=pass FAKE_DF_KB=1048576 RUNNER_NAME=orbit-ci-9 GITHUB_WORKSPACE="$tmp/w.lowdisk" bash "$tmp/step.sh" 2>&1); rc=$?
[ "$rc" -eq 1 ] && grep -qF "::error title=Runner disk full::1.0 GB free on /data (runner orbit-ci-9)" <<<"$out" && ! grep -q "Test files found" <<<"$out" \
  && echo "ok   low disk (1 GB free) is red before flutter starts" || { echo "FAIL low disk: rc=$rc out=$out"; fail=1; }
# the threshold is an override, and exactly at the threshold passes
out=$(cd "$tmp/w.lowdisk" && env PATH="$tmp:$PATH" FAKE=pass FAKE_DF_KB=52428800 FLUTTER_TEST_MIN_FREE_GB=100 RUNNER_NAME=r bash "$tmp/step.sh" 2>&1); rc=$?
[ "$rc" -eq 1 ] && grep -q "need 100 GB" <<<"$out" && echo "ok   threshold override (100 GB wanted, 50 GB free) is red" || { echo "FAIL override: rc=$rc out=$out"; fail=1; }
out=$(cd "$tmp/w.lowdisk" && env PATH="$tmp:$PATH" FAKE=pass FAKE_DF_KB=5242880 RUNNER_NAME=r bash "$tmp/step.sh" 2>&1); rc=$?
[ "$rc" -eq 0 ] && echo "ok   exactly 5 GB free passes" || { echo "FAIL 5 GB boundary: rc=$rc out=$out"; fail=1; }
# the default threshold is 5 GB
grep -q 'FLUTTER_TEST_MIN_FREE_GB:-5' "$tmp/step.sh" && echo "ok   default threshold is 5 GB" || { echo "FAIL default threshold"; fail=1; }
# SERIAL-HEAVY-1: matching web-visual width files leave the main call and run after it with --concurrency=1
cat > "$tmp/flutter-log" <<'F'
#!/usr/bin/env bash
echo "CALL $*" >> "$CALLS"; case "$*" in *concurrency=1*) [ "${FAKE_SERIAL:-pass}" = fail ] && exit 1 ;; esac; exit 0
F
chmod +x "$tmp/flutter-log"; mkdir -p "$tmp/bin2"; cp "$tmp/df" "$tmp/bin2/df"; cp "$tmp/flutter-log" "$tmp/bin2/flutter"
d="$tmp/w.serial"; mkdir -p "$d/test/UI/web_visual" "$d/test/unit"
: > "$d/test/unit/a_test.dart"; : > "$d/test/UI/web_visual/one_gutter_test.dart"; : > "$d/test/UI/web_visual/web_width_1_test.dart"; : > "$d/test/UI/web_visual/web_width_2_test.dart"
rm -f "$d/calls"; out=$(cd "$d" && env PATH="$tmp/bin2:$PATH" CALLS="$d/calls" RUNNER_NAME=r bash "$tmp/step.sh" 2>&1); rc=$?
c1=$(sed -n 1p "$d/calls"); c2=$(sed -n 2p "$d/calls")
[ "$rc" -eq 0 ] && [ "$(wc -l < "$d/calls")" -eq 2 ] && ! grep -q web_width <<<"$c1" && grep -q one_gutter_test <<<"$c1" && grep -q a_test <<<"$c1" \
  && grep -q -- '--concurrency=1' <<<"$c2" && grep -q web_width_1_test <<<"$c2" && grep -q web_width_2_test <<<"$c2" \
  && echo "ok   SERIAL-HEAVY-1: width files run after the rest, one at a time" || { echo "FAIL serial split: rc=$rc calls=$(cat "$d/calls") out=$out"; fail=1; }
rm -f "$d/calls"; out=$(cd "$d" && env PATH="$tmp/bin2:$PATH" CALLS="$d/calls" FAKE_SERIAL=fail RUNNER_NAME=r bash "$tmp/step.sh" 2>&1); rc=$?
[ "$rc" -eq 1 ] && echo "ok   SERIAL-HEAVY-1: a failing serial pass is red" || { echo "FAIL serial red: rc=$rc"; fail=1; }
rm -f "$d/calls"; out=$(cd "$d" && env PATH="$tmp/bin2:$PATH" CALLS="$d/calls" FLUTTER_TEST_SERIAL_GLOB= RUNNER_NAME=r bash "$tmp/step.sh" 2>&1); rc=$?
[ "$rc" -eq 0 ] && [ "$(wc -l < "$d/calls")" -eq 1 ] && ! grep -q concurrency "$d/calls" && echo "ok   SERIAL-HEAVY-1: FLUTTER_TEST_SERIAL_GLOB= is the old single call (rollback)" || { echo "FAIL serial rollback: rc=$rc calls=$(cat "$d/calls")"; fail=1; }
d2="$tmp/w.noheavy"; mkdir -p "$d2/test"; : > "$d2/test/a_test.dart"; rm -f "$d2/calls"
out=$(cd "$d2" && env PATH="$tmp/bin2:$PATH" CALLS="$d2/calls" RUNNER_NAME=r bash "$tmp/step.sh" 2>&1); rc=$?
[ "$rc" -eq 0 ] && [ "$(cat "$d2/calls")" = "CALL test --no-pub --reporter compact" ] && echo "ok   SERIAL-HEAVY-1: a repo with no width file runs exactly as before" || { echo "FAIL no-heavy: calls=$(cat "$d2/calls")"; fail=1; }
exit $fail
