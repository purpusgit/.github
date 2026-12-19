#!/usr/bin/env python3
"""
Self-CI for purpusgit/.github — exercises every reusable gate's `run:` predicate.

Task 5 of the Rules-to-Gates canonicalisation spec: "a gate that never reds is
untested". The eight org gates in .github/workflows/ are called `@main` by every
consumer repo, yet .github had no CI on itself (PR #15 returned zero check runs).
This harness gives it one.

What it does, per workflow:
  1. Extracts every `run:` script via YAML (never a hand-copied duplicate — it
     reads the LIVE predicate, so it reds the moment the real gate changes shape).
  2. Substitutes `${{ ... }}` GitHub expressions the way Actions does before the
     shell sees them, then `bash -n`-checks the script. Embedded `python3 <<'PYEOF'`
     heredocs are additionally `py_compile`d — bash -n treats a heredoc body as
     inert data, so a Python syntax error in a predicate would otherwise slip past.
  3. For the SELF-CONTAINED gates (no DB, no cross-repo token, single repo),
     runs the real extracted predicate against a PASS fixture (assert exit 0) and a
     FAIL fixture (assert exit != 0).
  4. Runs a CANARY: deliberately weakens the dart predicate and asserts the FAIL
     fixture stops catching it — proving the behavioural assertions genuinely
     exercise the predicate (a test that cannot fail proves nothing).
  5. Runs actionlint over EVERY workflow in this repo — the workflow-validity
     class that steps 1-2 structurally cannot see, because a workflow Actions
     refuses to compile is still perfectly valid YAML. See actionlint_gate().

The DELEGATING gates (taxo-lint, taxo-contract-lint, taxo-data-nightly) call
external Python that needs live MySQL secrets or a cross-repo checkout token, so
their exit codes cannot be asserted in isolation here — they get syntax-checking
only, logged SKIP-BEHAVIOURAL / DEAD-NO-CALLERS with the reason. We do not fake
coverage.

flutter-analyze and tsc-check are PARTIAL: each has exactly one self-contained
predicate (`flutter analyze lib/`, `tsc --noEmit`) and that one is behaviourally
tested — the self-test job installs the Flutter SDK and Node for precisely that.
Their other steps (private-dep resolution via GH_PAT, `npm ci` against a consumer
lockfile) still cannot run here and stay syntax-only, logged PARTIAL with the
reason rather than silently dropped.

Two rules make those two fixtures honest, and they apply to any future gate whose
behavioural step is not the last one:
  * The step is pinned BY NAME (`kind: "step"`), never by `runs[-1]`. Positional
    selection silently retargets the assertion at a different predicate the moment
    a step is added or removed; by name, the harness reds with "step no longer
    exists" and a human repoints it.
  * FAIL fixtures assert an expected diagnostic substring (`expect`), not merely a
    non-zero exit. A missing or broken toolchain exits 127, which a bare
    exit-code assertion would happily score as "violation caught" — a green
    harness proving nothing.

A third rule, added with the sql gate's `code_root` input: a fixture that
exercises a NON-DEFAULT input value must be accompanied by proof that the fixture
depends on that value. Passing under `code_root: packages` is scored identically
by a gate that reads the input and by one that hardcodes `packages`. See
canary_sql_code_root.

A fourth rule, added after PR #98: a behavioural fixture must supply every `env:`
key its step reads UNGUARDED. This harness runs a step's `run:` with a hardcoded
dict and never the step's own `env:`, so adding an env key to a gate and reading it
under `set -u` reds the PASS fixture with "unbound variable" — a stale FIXTURE that
reads as a broken gate, on a required context with no `paths:` filter. The check is
structural and runs before the predicate; see unforwarded_env_keys.

Exit 0 = all checks passed (green). Exit 1 = a predicate broke or a fixture
assertion failed (red).
"""
import os, re, sys, shutil, subprocess, tempfile, py_compile, glob

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF_DIR = os.path.join(ROOT, ".github", "workflows")
FIXTURES = os.path.join(ROOT, "scripts", "gate-fixtures")

# ── behavioural map: which gate is self-contained and how to run it ───────────
# kind:
#   'dir'    -> copy fixtures/<key>/{pass,fail} to a temp dir, run predicate there
#   'step'   -> same, but pick the predicate by STEP NAME instead of runs[-1];
#               optional 'prep' runs first (e.g. dependency resolution), optional
#               'expect' asserts a substring in the FAIL fixture's output, optional
#               'inputs' overrides declared input defaults for this fixture, and
#               optional 'note' records which steps remain syntax-only
#   'colors' -> build a two-branch git repo at runtime (gate is diff-based)
#   'diff'   -> build a two-branch git repo; add pass/fail line (diff-based gate)
#   'barrel' -> build two-branch git repo; test removal detection
#   'rule84' -> 3-step dir fixture test (url, fallback, chat)
#   'consolidated' -> a gate whose steps are byte-identical COPIES of predicates
#               that already live in this directory: assert the equality (that is
#               the coverage — each source predicate has its own fixture above),
#               then red-proof one named step against a real pass/fail fixture
#   'dead'   -> 0 callers org-wide: no behavioural test, needs an existence decision
#   None     -> external: syntax-check only, with `reason`
BEHAVIOUR = {
    "reusable-dart-safety-gate.yml":            {"kind": "dir", "key": "dart",
        "expect": "ERROR: Dart interpolation safety gate FAILED"},
    # `step`, not `dir`: `dir` runs the LAST run: step, and this gate's own predicate
    # is its only one today -- but pinning by name means adding a step above it reds
    # with "step no longer exists" rather than silently retargeting the assertion.
    # The FAIL fixture is the real bug this gate was built for: an EMPTY pin
    # (`...client#`) whose lockfile still holds a good ref, which is why it merged
    # once with CI green.
    "reusable-lockfile-pin-gate.yml": {"kind": "step",
        "step": "Check internal pins and lockfile agreement",
        "key": "lockfile-pin",
        "expect": "has an EMPTY pin",
        # GITHUB_OUTPUT is pinned to a file inside the fixture directory. Without it the
        # predicate inherits the harness job's OWN $GITHUB_OUTPUT and appends a `pins`
        # output to it on every self-test run -- writing into a runner-parsed shared
        # resource, where a malformed line would red the self-test for a reason unrelated
        # to any gate.
        "env": {"GITHUB_OUTPUT": "gha_output"},
        # The ancestry step IS behaviourally tested, against canned API responses rather
        # than the live network. Its pass fixture carries every shape that must not fail
        # -- identical, behind, an unreadable repo (403), a missing base ref (404 then a
        # 404 branch probe), and an upstream 5xx -- and its fail fixture carries the two
        # that must: a commit that is gone (404 then a 200 branch probe) and a `diverged`
        # squash-merged head. A live battery would go red whenever GitHub did, which is
        # the failure mode this harness exists to keep out.
        "also": [
            {"step": "Check each pinned SHA is still on a protected branch",
             "key": "ancestry",
             "expect": "is not an ancestor of",
             # Asserted on the PASS side too: without this, a mutation that stops
             # counting anything as verified prints "0 pin(s) verified … 5
             # indeterminate", exits 0, and is scored as a pass.
             # TWO assertions, and the first is the load-bearing one. The SUMMARY line
             # is byte-identical on the pre-fix and post-fix gate -- the orchestrator
             # proved that by reconstructing the old gate and running it against these
             # same fixtures -- so asserting the summary alone is green on the bug it
             # was written for. The diagnostic string below exists ONLY in the fixed
             # gate, because the old one formatted the sentinel as "HTTP
             # TRANSPORT_FAILURE". A summary line is the part of the output a fix
             # cannot change; that is exactly why it is the wrong thing to assert on.
             "expect_pass": ["cannot reach purpusgit/repo_offline (the API did not answer: RemoteDisconnected)",
                             "2 pin(s) verified against @sandbox, 6 indeterminate"],
             "env": {"GH_TOKEN": "unused-by-the-fixture",
                     "PROTECTED": "sandbox",
                     "ANCESTRY_PINS_FILE": "pins.txt",
                     "ANCESTRY_FIXTURE_RESPONSES": "responses.json"}},
            # The JOB HANDOVER. Since the split, job 1 writes the pins to $GITHUB_OUTPUT
            # and job 2 reads them from env PINS -- and NOTHING drove that branch: both
            # entries above set ANCESTRY_PINS_FILE, which short-circuits it. The one path
            # this split actually adds was the one path the battery did not touch, and its
            # failure mode is a silent green ("nothing to check", exit 0).
            #
            # pass/ hands over two pins with a matching count. fail/ hands over a count of
            # two with only one pin arriving -- what a dropped or redacted output looks
            # like -- and must be RED rather than "nothing to check".
            {"step": "Check each pinned SHA is still on a protected branch",
             "key": "ancestry-handover",
             "expect": "did not survive the job boundary",
             "expect_pass": "2 pin(s) verified against @sandbox, 0 indeterminate",
             "env": {"GH_TOKEN": "unused-by-the-fixture",
                     "PROTECTED": "sandbox",
                     "ANCESTRY_FIXTURE_RESPONSES": "responses.json",
                     "PINS": '@a\tpurpusgit/repo_a\t1111111111111111111111111111111111111111\n@b\tpurpusgit/repo_a\t2222222222222222222222222222222222222222',
                     "PINS_COUNT": "2"},
             # The fail case differs from the pass case ONLY by what arrived: same count,
             # one pin instead of two. That is what a dropped or redacted job output looks
             # like from this side, and it is why the two fixture trees are identical.
             "env_fail": {"PINS": '@a\tpurpusgit/repo_a\t1111111111111111111111111111111111111111'}},
            # The BLACKOUT, which the entry above cannot express. Its fail case keeps the
            # count and drops a pin, so it exercises the mismatch branch -- but the pins and
            # the count are written by the SAME step to the SAME file, so the LIKELY loss
            # takes BOTH. With both gone the mismatch test is skipped, `lines` is empty, and
            # the job printed "nothing to check" and exited 0. Executed on merged main
            # before this fixture existed:
            #     PINS="" PINS_COUNT=""  ->  exit 0, "No SHA-pinned internal dependencies"
            # Same fixture tree as the handover pair; the two cases differ ONLY by what
            # arrived, which is the whole demonstration.
            {"step": "Check each pinned SHA is still on a protected branch",
             "key": "ancestry-handover-blackout",
             "expect": "reported no pin count",
             "expect_pass": "2 pin(s) verified against @sandbox, 0 indeterminate",
             "env": {"GH_TOKEN": "unused-by-the-fixture",
                     "PROTECTED": "sandbox",
                     "ANCESTRY_FIXTURE_RESPONSES": "responses.json",
                     "PINS": '@a\tpurpusgit/repo_a\t1111111111111111111111111111111111111111\n@b\tpurpusgit/repo_a\t2222222222222222222222222222222222222222',
                     "PINS_COUNT": "2"},
             "env_fail": {"PINS": "", "PINS_COUNT": ""}},
            # The FLOOR, on its own fixture pair because it needs a case where every pin
            # is indeterminate — which the battery above cannot express, since that
            # battery's whole point is that indeterminates do NOT fail. pass/ has one
            # verified beside one indeterminate (floor silent); fail/ is a total blackout
            # (floor fires). Without this, "0 verified, N indeterminate" exits green and
            # the gate is present, green, and incapable of the refusal it exists to make.
            {"step": "Check each pinned SHA is still on a protected branch",
             "key": "ancestry-floor",
             "expect": "nothing could be checked",
             "expect_pass": "1 pin(s) verified against @sandbox, 1 indeterminate",
             "env": {"GH_TOKEN": "unused-by-the-fixture",
                     "PROTECTED": "sandbox",
                     "ANCESTRY_PINS_FILE": "pins.txt",
                     "ANCESTRY_FIXTURE_RESPONSES": "responses.json"}},
        ],
        },
    # `step`, not `dir`, since the code_root input landed. The `dir` branch runs the
    # predicate with only sub_gha applied, and sub_gha rewrites EVERY `${{ }}` to the
    # sentinel 'cwb' -- so `code_root` would resolve to a directory no fixture has,
    # the glob would match nothing, and the FAIL fixture would exit 0. That is the
    # very silent-pass shape this input exists to fix, so it must not be how the
    # harness runs. `step` resolves the DECLARED default and carries `expect`.
    "reusable-sql-safety-gate.yml": {"kind": "step",
        "step": "Check for stray semicolons in SQL template literals",
        "key": "sql-semicolon",
        "expect": "SQL template literal safety gate FAILED",
        "also": [
            # Same predicate, NON-default code_root, fixture rooted at packages/.
            # This is the orbit_masterdata_scripts shape: template files under
            # packages/*/src with no root src/ at all. Paired with
            # canary_sql_code_root, which proves this fixture depends on the input.
            {"step": "Check for stray semicolons in SQL template literals",
             "key": "sql-semicolon-code-root",
             "inputs": {"code_root": "packages"},
             "expect": "SQL template literal safety gate FAILED"},
        ]},
    "reusable-sql-typestring-safety-gate.yml":  {"kind": "diff", "fpath": "src/x.sql.ts",
        "base": "export const q = `SELECT id FROM taxo.master WHERE is_deleted = 0`;\n",
        "pass": "  AND type = 'org_department'", "fail": "  AND type = 'Org_Department'",
        "expect": "PascalCase taxo.master type string"},
    # The no-warn gate reads a git diff, so it gets the diff fixture. Its step
    # resolves the script from the purpusgit/.github checkout and then falls back
    # to this checkout's `scripts/no_warn_gate.py` (the introducing-PR path);
    # `prep` plants that copy in the temp repo, so the fallback is what runs and
    # no harness special-case is needed. BASE_SHA / HEAD_SHA are the step's OWN
    # env keys -- this harness never forwards a step's `env:` -- so they are
    # supplied here, pointing at the two branches build_diff_repo creates.
    "no-warn.yml": {"kind": "diff", "fpath": ".github/workflows/x.yml",
        "base": "name: ci\non: pull_request\njobs:\n  build:\n"
                "    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        "pass": "      - run: echo fine",
        "fail": "        continue-on-error: true",
        "expect": "continue-on-error: true",
        "env": {"BASE_SHA": "cwb", "HEAD_SHA": "HEAD"},
        "prep": "mkdir -p scripts && cp {ROOT}/scripts/no_warn_gate.py scripts/"},
    "reusable-colors-safety-gate.yml":          {"kind": "colors"},
    "reusable-barrel-safety-gate.yml":          {"kind": "barrel"},
    # `also`: this gate has THREE self-contained predicates, not one. Each gets its
    # own pass/fail fixture pair under its own key, pinned BY STEP NAME like the
    # primary — a renamed step reds here rather than quietly asserting nothing.
    "reusable-flutter-analyze.yml":  {"kind": "step", "step": "Analyze (lib only)",
        "source": "actions/flutter-analyze/action.yml",
        "key": "flutter-analyze", "prep": "dart pub get --no-example",
        "expect": "unused_element",
        "also": [
            # FAIL fixture is SYNTHETIC and says so in its own header: no live repo
            # in the org carries `any`, a bare `>=`, or a ref-less git dep (verified
            # across all 20 Dart packages, 2026-08-26). PASS fixture is the real
            # pkg_orbit_nearyest manifest, which carries an unbounded
            # `environment: flutter: ">=3.10.0"` — so the pass side is what proves
            # the section filter still holds and the gate has not gone greedy.
            {"step": "Dependency upper-bound check", "key": "pubspec-upper-bound",
             "expect": "unbounded dependency constraint"},
            # Both fixtures are REAL and are the SAME FILE either side of one fix:
            # pkg_orbit_nearyest pubspec.yaml at 66cda62 (the main_org_orbit#373
            # incident manifest) vs. at cwb HEAD (after pkg_orbit_nearyest#54).
            # This is the org's actual "one package resolved a different version in
            # its CI than in the app that consumes it" case, not a reconstruction.
            {"step": "Pre-release allowlist check", "key": "pubspec-prerelease",
             "expect": "un-allowlisted pre-release dependency"},
        ],
        "note": "checkout/git-config + `dart pub get` against private org deps need the"
                " GH_PAT secret; the Test step needs a consumer test suite. Those stay"
                " syntax-only. The analyze predicate and both pubspec constraint"
                " predicates are behaviourally tested."},
    "reusable-tsc-check.yml":       {"kind": "step", "step": "TypeScript type-check",
        "key": "tsc", "expect": "error TS2322",
        "note": "`npm ci` needs the consumer repo's lockfile and the detect step writes to"
                " $GITHUB_OUTPUT; both stay syntax-only. The tsc predicate itself is"
                " behaviourally tested."},
    "reusable-rule84-flavor-fork-gate.yml":     {"kind": "rule84"},
    # A2 consolidation, live on pkg_orbit_japa and pkg_orbit_client_core ONLY
    # (fleet-wide A2 stays deferred). This gate holds no logic of its own: each of
    # its seven mirrored steps is a BYTE-IDENTICAL copy of a predicate above, so
    # that one billed job can do what four to seven separately-billed jobs did.
    # `mirrors` asserts that equality, which is what makes the copies safe: the
    # moment either side is edited alone, THIS harness goes red and names the pair.
    # Equality IS the behavioural coverage here — every mirrored predicate already
    # has its own fixture in this same map, and re-running them under a second name
    # would assert nothing new. `redproof` still runs one of them against the real
    # dart pass/fail fixture so this entry can never be green on a gate that has
    # stopped catching anything.
    # NOT mirrored, and deliberately so, for two different reasons:
    #   * exact-pin / A1 / contrast — no reusable in THIS repo to compare against;
    #     their source of record is the consumer repo's own workflow.
    #   * base_url_host / base_url_default / base_url_fallback and the two
    #     tk_self_* steps — there is NOTHING to mirror because these steps are the
    #     ONLY copy. pkg_orbit_client_core's base_url_discipline.yml is now a thin
    #     push-only caller of this same workflow rather than a second inline copy,
    #     and its self-mode translation caller was deleted outright. An equality
    #     assertion needs two copies; the right fix for a duplicate is to not have
    #     one, and that is what was done here.
    # All of them are still bash -n'd and actionlint'd by the generic loop.
    "reusable-consolidated-gates.yml": {"kind": "consolidated",
        "mirrors": {
            "Rule 24 — colours safety (no hardcoded Colors.* additions)":
                ("reusable-colors-safety-gate.yml", "Check for hardcoded colour additions"),
            "Dart escaped string interpolation check":
                ("reusable-dart-safety-gate.yml", "Check for escaped string interpolation"),
            "Rule 66 — barrel & factory safety":
                ("reusable-barrel-safety-gate.yml", "Detect barrel files and check for removals"),
            "Rule 84 — base URLs live only in client_core flavor_config.dart":
                ("reusable-rule84-flavor-fork-gate.yml", "Base URLs live only in client_core flavor_config.dart"),
            "Rule 84 — no base-URL fallback (a missing URL must be a compile error)":
                ("reusable-rule84-flavor-fork-gate.yml", "No base-URL fallback (a missing URL must be a compile error)"),
            "Rule 84 — a flavor must not own another package's screens":
                ("reusable-rule84-flavor-fork-gate.yml", "A flavor must not own another package's screens"),
        },
        "unmirrored": "exact-pin / A1 / contrast steps: source of record is the consumer repo, not this one. base-URL and self-mode-translation steps: this file is the ONLY copy, so there is no second copy to assert equality against. secret_scan is ALSO the only copy and so has no equality assertion either -- but it IS now fixture-covered behaviourally, in four assertions including that the matched text is never echoed. The Rule B9 step is likewise the only copy, and is likewise fixture-covered below, in two pairs. The two web width steps are also the only copy, fixture-covered below in four pairs. Do not re-add either to this list.",
        "secretscan_step": "Secret scan - no new secret-shaped string added by this PR",
        # Rule B9. Two fixture pairs, because the step makes two separate promises
        # and one of them is the promise the org has already been burned on.
        #   * b9-text-decoration -- does it catch the violation. Both trees are the
        #     REAL pkg_orbit_japa day card either side of the one-line fix.
        #   * b9-scan-root -- does it REFUSE to pass on a tree it could not read.
        #     A shared gate whose scan root is wrong reports green having checked
        #     nothing, which is worse than no gate because it also publishes a tick.
        #     That arm has no violation in it at all: the FAIL tree is a Dart package
        #     whose lib/ holds no .dart, and it must still be non-zero.
        "b9_steps": [
            ("Rule B9 — an adopted ambient TextStyle must neutralise decoration",
             "b9-text-decoration", "unneutralised ambient-TextStyle adoption"),
            ("Rule B9 — an adopted ambient TextStyle must neutralise decoration",
             "b9-scan-root", "wrong scan root"),
        ],
        # Web width gates (T509 phase 1): the ONLY copy, so fixture pairs, not equality.
        # (step, fixture key, expect on the FAIL side, env, env_fail). web-ban-allow's two
        # trees are byte-identical: only the allowlist differs, which is the whole proof.
        "web_steps": [
            ("Web width — no viewport-sized layout in lib/", "web-ban",
             "0.5.sw", {"WEB_BAN_ALLOW": ""}, None),
            ("Web width — no viewport-sized layout in lib/", "web-ban-allow",
             "viewport-sized layout call",
             {"WEB_BAN_ALLOW": "lib/ui/screen_scaling.dart\n"
                               "lib/UI/page_content_width.widget.dart:MediaQuery\\.maybeSizeOf"},
             {"WEB_BAN_ALLOW": ""}),
            ("Web width — every routed screen is in the web_visual manifest", "web-manifest",
             "SettingsScreen (routed at lib/routes.dart:7) has no row", {}, None),
            ("Web width — every routed screen is in the web_visual manifest", "web-manifest-proof",
             "exempt needs proof", {}, None),
        ],
        "redproof": ("Dart escaped string interpolation check", "dart",
                     "ERROR: Dart interpolation safety gate FAILED")},
    # `step`, not `dir`: the dir branch does not forward `expect`, and without one a
    # Python traceback exiting 1 scores as "violation caught". The predicate is pure
    # Python over a directory — no secrets, no network, no DB — so it earns a real
    # behavioural fixture rather than a SKIP. `expect` is verbatim gate output.
    "reusable-drizzle-journal-gate.yml": {"kind": "step",
        "step": "Check every .sql file has a matching journal entry",
        "key": "drizzle-journal",
        "expect": "ERROR: Drizzle journal completeness gate FAILED"},
    # `--code` and `--data` were being scored as one thing, and they are not.
    # --data needs live TAXO_DB_* MySQL secrets and genuinely cannot run here.
    # --code is pure Python over a directory -- no DB, no network, no token -- and it
    # is the half that carries a REQUIRED context (`taxo-lint / Taxonomy code scan
    # (*.sql.ts)` on service_orbit_orgs). It had no red-proof of any kind: zero failed
    # runs across all four callers, and no fixture. `prep` copies the LIVE
    # scripts/taxo_lint.py into the `gate/` path the predicate checks out, so this
    # exercises the checker that actually ships rather than a duplicate of it.
    "reusable-taxo-lint.yml": {"kind": "step",
        "step": "Run taxonomy code gate (--code, no DB)",
        "key": "taxo-lint-code",
        "prep": "mkdir -p gate/scripts && cp {ROOT}/scripts/taxo_lint.py gate/scripts/",
        "expect": "RESULT: FAIL",
        "note": "the --data job needs live MySQL secrets and stays syntax-only. It is also"
                " gated `if: ${{ inputs.run_data }}` (default false), so it resolves"
                " SKIPPED rather than running -- a job-level condition, tracked"
                " separately; not something a fixture here can prove."
                " RATIFIED 2026-08-27: run_data stays false in EVERY caller -- the"
                " nightly taxo-data-lint-nightly.yml asserts the identical thing on a"
                " schedule (same checker, same secrets, no repo input), so there is no"
                " per-PR coverage gap here to close and this entry should not be re-read"
                " as one. Rationale lives on the input's own description in"
                " reusable-taxo-lint.yml."},
    # STILL syntax-only, but the reason narrowed 2026-08-26: the gate now has a
    # self-contained "Validate gate inputs" step (pure bash over the checked-out tree,
    # no DB, no secrets) that COULD carry a real pass/fail fixture. It does not yet,
    # because this harness reads a step's `run:` only -- it does not forward the step's
    # `env:`, and every value that step validates arrives via `env:` with no declared
    # default (`harness`/`schema_files` are `required: true`), so a fixture here would
    # run it with unset variables under `set -u` and red for the wrong reason. Forwarding
    # per-fixture `env:` is the follow-up; it is a change to THIS harness, not to the gate.
    # Until then the input validation is red-proofed only by the PR that introduced it
    # (payload refused / clean input passed on a live consumer run), which is a one-time
    # proof, not a standing one. Do not read this entry as "nothing here is testable".
    "reusable-sql-execution-gate.yml": {"kind": "step",
        # The schema-load / seed / harness steps still cannot run here: they need a
        # live MySQL service and the consumer repo's own harness. "Validate gate
        # inputs" always could — it is pure bash over the checked-out tree — and was
        # uncovered ONLY because this harness did not forward `env:`. It does now.
        "step": "Validate gate inputs",
        "key": "sql-exec-inputs",
        # MYSQL_PORT joined the step's env: when the host port became an input. Omit it and
        # the PASS fixture dies on "unbound variable" under set -u — red for the wrong reason,
        # which is indistinguishable here from the gate itself being broken.
        "env": {"DB_NAME": "orbit_japa", "HARNESS": "ci/x/run.sh", "MYSQL_PORT": "3306",
                "SCHEMA_FILES": "db/schema.sql", "SEED_FILES": ""},
        # The two fixture trees are BYTE-IDENTICAL; the fail case differs ONLY by
        # environment, so what is asserted is unambiguously the input check and not a
        # missing file. ';' falls outside the step's own allowlist.
        "env_fail": {"HARNESS": "ci/x/run.sh;id"},
        "expect": "REFUSED an input",
        "note": "the schema-load / seed / Run-harness steps still need a live MySQL"
                " service and the consumer repo's own harness, and stay syntax-only."},
    # STALE AS OF 2026-08-26 and corrected here: it is no longer 0 callers.
    # service_orbit_orgs/.github/workflows/taxo-contract-lint.yml calls this gate,
    # publishing `taxo-contract-lint / taxo-lint / G4 wrong-concept / wrong-level check`.
    # That context is NOT required on any branch protection, so the gate is wired but
    # not enforcing. Left `dead` for behavioural purposes -- checkout of the contract
    # needs a cross-repo token -- but the reason must not keep saying "0 callers":
    # that sentence is exactly the evidence someone would cite to unwire a live gate.
    "reusable-taxo-contract-lint.yml": {"kind": "dead", "reason": "1 caller (service_orbit_orgs), context published but NOT required on any protection as of 2026-08-26. Behavioural test needs a cross-repo checkout token; checker.py is offline-tested by taxo-contract/test_checker.py, which self-test-gates.yml runs."},
    "taxo-data-lint-nightly.yml":    {"kind": None, "reason": "DB-backed scheduled job; needs TAXO_DB_* MySQL secrets"},
    # LANE-2 Job 3 (git-gates, lanes#2/#59). NOT a gate -- schedule +
    # workflow_dispatch only, no pull_request/push trigger, no status check
    # published, no branch-protection write. Its one behavioural surface is a
    # live, org-wide GitHub API read (every active repo's branches/PRs) plus a
    # write to purpusgit/lanes#2 via a scoped app-installation token this
    # harness has no credential for and must not be given one to fixture-test
    # in CI. The script's own logic (pagination-error vs clean-end distinction,
    # branch-cutover exclusion, report rendering) is unit-testable offline and
    # was verified that way before merge (see PR #85 description) -- it is not
    # exercised by this harness because doing so would require live org
    # credentials in a workflow every fork/PR runs.
    "pushed-but-not-landed-surfacer.yml": {"kind": None,
        "reason": "org-wide GitHub API read/write job; needs a live installation"
                   " token this harness must not be handed. Not a gate: schedule +"
                   " workflow_dispatch only, comment-only output."},
    # Scheduled org-wide monitor, not a PR gate: it queries the live GitHub API for
    # every gated repo, so its exit code cannot be asserted from a fixture without
    # faking that API -- which would assert the fake, not the detector.
    "auth-coverage-drift.yml": {"kind": None, "reason": "scheduled org-wide monitor; needs live GitHub API access across every gated repo"},
    # Scheduled generator, not a PR gate: it reads lanes/specs and commits to specs as the bot.
    # Its render/audit logic is tested offline by `lane_registry_gen.py --self-check`, the job's first step.
    "lane-registry-gen.yml": {"kind": None, "reason": "scheduled registry generator; needs live lanes/specs reads and a specs write token. Not a gate: schedule + workflow_dispatch only"},
    "reusable-settle.yml":          {"kind": None, "reason": "a sleep on pull_request before heavy jobs; no predicate to exercise (GIT-00, 2026-11-01)"},
    "reusable-critic-passed.yml":    {"kind": None, "reason": "pure actions/github-script gate, no run: predicate to extract; proven by the mandated live rollout, not by a fixture"},
    # On-request Claude critic, not a gate and never required (credit spec G7). Its gate logic (G2-G5, label
    # removal, model choice, pack budget) lives in scripts/claude_critic.py and is tested by
    # scripts/test_claude_critic.py, a separate step of this job; the workflow itself needs the API and a PR.
    "reusable-claude-critic.yml":    {"kind": None, "reason": "on-request Claude critic, never required; its logic is tested by scripts/test_claude_critic.py (separate step)"},
    "reusable-ux-critic.yml": {"kind": None, "reason": "advisory UX critic, never required; its logic is tested by scripts/test_ux_critic.py (separate step)"},
    # OFFLINE-01's declaration gate. Its logic is scripts/declaration_gate.py, tested end to end (four replayed PRs, one check per
    # rule, one extractor per stack, and each rule's test proven red with the rule broken) by scripts/test_declaration_gate.py,
    # a separate step of this job. The workflow itself only checks out two trees and calls the script, so there is no `run:`
    # predicate worth extracting; the report/block switch is exercised in the script's own tests.
    # PHONE-EDGE-1 gutter gate (tracker B15): diff-based, so no self-contained `run:` predicate to extract; the
    # workflow only checks out two trees and calls the script. Fixtures: scripts/test_gutter_gate.py (separate step).
    "reusable-google-client-gate.yml": {"kind": None, "reason": "GOOGLE-CLIENT-1 live gate: logic in scripts/google_client_live_gate.py, tested by its --demo (separate step); the workflow only checks out and calls it"},
    "reusable-gutter-gate.yml": {"kind": None, "reason": "gutter gate: logic in scripts/gutter_gate.py, tested by scripts/test_gutter_gate.py (separate step); the workflow only checks out and calls it"},
    "reusable-declaration-gate.yml": {"kind": None, "reason": "declaration gate: logic in scripts/declaration_gate.py, tested by scripts/test_declaration_gate.py (separate step); the workflow only checks out and calls it"},
    # SPEED-1 (specs architecture/speed/spec-ui-speed-gates.md §4): the workflow only fetches
    # tools/speed_gate/speed_gate.py from this repo's main and runs it, so there is no `run:`
    # predicate to extract. The gate's added-line parsing, G1/G4 patterns, skips and exception
    # handling are tested end to end by tools/speed_gate/test_speed_gate.py (separate step).
    "reusable-speed-gate.yml": {"kind": None, "reason": "SPEED-1 logic in tools/speed_gate/speed_gate.py, tested by tools/speed_gate/test_speed_gate.py (separate step); the workflow only fetches the script and calls it"},
    # ux-wireframe-link (CALM-1 spec 3.3): reads the PR's files, the base manifest and the specs ledger from the API, so there is no `run:`
    # predicate to extract. Logic and fixtures: scripts/wireframe_link.py, tested by scripts/test_wireframe_link.py (separate step).
    "reusable-ux-wireframe-link.yml": {"kind": None, "reason": "ux-wireframe-link: logic in scripts/wireframe_link.py, tested by scripts/test_wireframe_link.py (separate step); the workflow only fetches the script and calls it"},
    "ux-wireframe-link.yml": {"kind": None, "reason": "org-ruleset target of ux-wireframe-link; same script and steps as the reusable, pinned by scripts/test_wireframe_link.py"},
    "reusable-notify-inbox.yml": {"kind": None, "reason": "posts one comment on a specs inbox when a dispatched run ends; not a gate, no predicate"},
    "runner-disk-alarm.yml": {"kind": None, "reason": "scheduled report-only alarm, not a gate on any PR; its check step and the notify dedupe have their own self-test, scripts/test_runner_disk_alarm.sh, run by self-test-gates.yml"},
}
FAILURES = []
def fail(msg): FAILURES.append(msg); print(f"  ✗ {msg}")
def ok(msg):   print(f"  ✓ {msg}")

def load_yaml(path):
    import yaml
    with open(path) as f:
        return yaml.safe_load(f)

def extract_runs(doc):
    """Every step.run script in the workflow, in order."""
    runs = []
    # `jobs:`, or a composite action's `runs:` (the same fallback extract_steps uses).
    for job in (list((doc.get("jobs") or {}).values()) or [doc.get("runs") or {}]):
        for step in (job.get("steps") or []):
            if isinstance(step, dict) and "run" in step and step["run"]:
                runs.append(step["run"])
    return runs

def extract_named_runs(doc):
    """{step name: run script} for every named `run:` step.

    Lets a behavioural fixture pin itself to a step by NAME. Positional
    selection (runs[-1]) silently retargets when a step is added or removed;
    by name, the harness reds instead of quietly asserting on a different
    predicate than the one the fixture was written for.
    """
    named = {}
    for job in (list((doc.get("jobs") or {}).values()) or [doc.get("runs") or {}]):
        for step in (job.get("steps") or []):
            if isinstance(step, dict) and step.get("run") and step.get("name"):
                named[step["name"]] = step["run"]
    return named

def extract_steps(doc):
    """Every `run:` step as a dict, in order, with the JOB's `env:` merged under the
    step's own.

    extract_runs gives the `run:` body only; the env-forwarding guard below needs
    the `env:` block as well — and the job-level one too, because a job `env:`
    reaches every step in that job and this harness forwards it no more than it
    forwards the step's own (reusable-sql-execution-gate.yml declares five DB_*
    keys there, so that is not a hypothetical shape).

    Ordering mirrors extract_runs, so the POSITIONAL behavioural kinds — dir, diff,
    colors and barrel select runs[-1], rule84 selects runs[0..2] — can be guarded by
    the same index they are run by. `jobs:` or a composite action's `runs:`, because
    the auth-coverage gate is an action.yml with no jobs at all.
    """
    out = []
    for job in (list((doc.get("jobs") or {}).values()) or [doc.get("runs") or {}]):
        jenv = job.get("env") or {}
        for s in (job.get("steps") or []):
            if isinstance(s, dict) and s.get("run"):
                out.append({**s, "env": {**jenv, **(s.get("env") or {})}})
    return out


def extract_named_steps(doc):
    """{step name: step dict} over extract_steps — for fixtures pinned BY NAME."""
    return {s["name"]: s for s in extract_steps(doc) if s.get("name")}

def input_defaults(doc):
    """{input name: declared default} from a workflow's `on.workflow_call.inputs`
    or a composite action's `inputs`.

    sub_gha below replaces EVERY `${{ ... }}` with the sentinel 'cwb'. For a
    base_ref that is harmless (cwb is the real default). For a path input it is
    not: `--code "caller/${{ inputs.code_dir }}"` becomes `caller/cwb`, a
    directory no fixture can have, and the predicate then reds for the wrong
    reason. Resolving the DECLARED default instead means the fixture follows the
    gate if that default is ever changed, rather than testing a dead path.
    """
    on = doc.get("on", doc.get(True)) or {}
    ins = {}
    if isinstance(on, dict) and isinstance(on.get("workflow_call"), dict):
        ins = on["workflow_call"].get("inputs") or {}
    ins = ins or doc.get("inputs") or {}
    return {k: v["default"] for k, v in ins.items()
            if isinstance(v, dict) and v.get("default") is not None}

def fixture_inputs(doc, spec):
    """Declared defaults, with any per-fixture `inputs` override applied on top.

    Without the override a fixture can only ever exercise the DEFAULT value of an
    input — which, for a path input, is the code path that already worked. The
    interesting case is always the non-default one, and it needs its own fixture
    tree plus a canary proving the tree depends on the override (see
    canary_sql_code_root).
    """
    return {**input_defaults(doc), **(spec.get("inputs") or {})}

def sub_inputs(script, defaults):
    """Apply input_defaults BEFORE sub_gha gets to them."""
    for k, v in defaults.items():
        script = re.sub(r"\$\{\{\s*inputs\." + re.escape(k) + r"\s*\}\}", str(v), script)
    return script

def sub_gha(script):
    """Actions expands ${{ ... }} before the shell runs. Mirror that so the
    residual is valid bash. 'cwb' happens to also be the colours gate's default
    base_ref, so the diff fixture works with the same substitution."""
    return re.sub(r"\$\{\{.*?\}\}", "cwb", script)

def bash_n(script, label):
    r = subprocess.run(["bash", "-n"], input=sub_gha(script),
                       text=True, capture_output=True)
    if r.returncode != 0:
        fail(f"{label}: bash -n rejected predicate\n{r.stderr.strip()}")
        return False
    return True

def pycompile_heredocs(script, label):
    """Compile any python `<<'DELIM' ... DELIM` heredoc body — bash -n won't."""
    for m in re.finditer(r"<<'(\w+)'\n(.*?)\n\s*\1", script, re.DOTALL):
        body = m.group(2)
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as t:
            t.write(body); tmp = t.name
        try:
            py_compile.compile(tmp, doraise=True)
        except py_compile.PyCompileError as e:
            fail(f"{label}: embedded python heredoc has a syntax error\n{e}")
        finally:
            os.unlink(tmp)

def run_predicate(script, workdir, env=None):
    """Run the (gha-substituted) predicate in workdir, return exit code.

    `env` is the fixture's environment. sub_gha rewrites every `${{ }}` to a
    sentinel, so a step that reads its inputs through `env:` sees nothing unless
    the harness forwards them — the single structural reason secret_scan and the
    sql-execution input validation were uncoverable here."""
    r = subprocess.run(["bash", "-c", sub_gha(script)], cwd=workdir,
                       text=True, capture_output=True,
                       env={**os.environ, **env} if env else None)
    return r.returncode, r.stdout + r.stderr

# ── the stale-fixture landmine: a step's `env:` is NOT forwarded by this harness ─
# run_predicate passes a HARDCODED dict and never the step's own `env:`. So adding
# an env key to a gate step and reading it under `set -u` reds the PASS fixture
# with "unbound variable": the gate change is fine, the FIXTURE is stale, and the
# red lands on self-test-gates.yml — a REQUIRED context with no `paths:` filter, so
# it blocks every PR in this repo while reading as a broken gate. That is PR #98
# (MYSQL_PORT), caught only because the step was run in a harness before merge.
# These two functions stop it happening silently: the fixture's env is checked
# against the step's BEFORE the predicate runs, and the message names the key.
#
# Only UNGUARDED reads are asserted. `os.environ.get(K, default)` and `${K:-}` are
# legitimately fine unsupplied, and three live steps rely on that deliberately
# (drizzle's MIGRATIONS_DIR, ancestry's PINS/PINS_COUNT) — flagging those would
# make this guard itself the false red it exists to prevent.
def unforwarded_env_keys(step, fixture_env):
    """[(key, how)] for every `env:` key the step reads UNGUARDED that the fixture
    does not supply.

    Pure on purpose: it returns findings and never calls fail(), which is what
    lets canary_env_forwarded() red-proof it without polluting FAILURES.
    """
    body = step.get("run") or ""
    # Anchored per line, so a `set -uo pipefail` mentioned in a COMMENT does not make a
    # step look like it runs under -u when it does not. reusable-consolidated-gates.yml's
    # Verdict step is exactly that shape (`set +e`, plus a comment naming `set -uo
    # pipefail`, plus an `env: ROWS` it reads bare) — unguarded today, and the one live
    # false-red this guard could otherwise produce once it is.
    setu = bool(re.search(r"^\s*set\s+-[a-zA-Z]*u", body, re.M)) \
        or bool(re.search(r"^\s*set\s+-o\s+nounset", body, re.M))
    out = []
    for k in (step.get("env") or {}):
        if k in (fixture_env or {}):
            continue
        if re.search(r"os\.environ\s*\[\s*['\"]" + re.escape(k) + r"['\"]", body):
            out.append((k, "reads it as os.environ[...], which raises KeyError"))
        elif setu and re.search(r"\$\{" + re.escape(k) + r"\}|\$" + re.escape(k)
                                + r"(?![A-Za-z0-9_])", body):
            out.append((k, "reads it bare under `set -u`, i.e. unbound variable"))
    return out


def assert_env_forwarded(step, fixture_env, label):
    """fail() for each unforwarded key, naming the key and the fix."""
    for k, how in unforwarded_env_keys(step, fixture_env):
        fail(f"{label}: the step declares env key {k!r} and {how} — but this "
             f"fixture does not supply it — add {k!r} to the entry's `env:` in "
             "BEHAVIOUR, in the same commit as the gate change. The gate is fine; "
             "the FIXTURE is stale, and left alone it reds the PASS fixture as "
             '"unexpectedly RED", which reads as a broken gate and blocks this '
             "repo's required self-test context.")


def canary_env_forwarded():
    """Red-proof of the guard, in the shape that actually happened on PR #98: a
    step declaring MYSQL_PORT and reading it bare under `set -euo pipefail`.

    Four assertions, because the guard has two ways to be useless — not firing on a
    real shape, and firing on the shapes that are legitimately fine — and it has TWO
    detection arms, so a regression breaking only the os.environ one has to be caught
    too. It is the arm the ancestry fixtures depend on.
    """
    bad     = {"run": 'set -euo pipefail\necho "$MYSQL_PORT"\n', "env": {"MYSQL_PORT": "x"}}
    hard    = {"run": 'python3 -c \'import os; os.environ["GH_TOKEN"]\'\n', "env": {"GH_TOKEN": "x"}}
    guarded = {"run": 'set -euo pipefail\necho "${MYSQL_PORT:-3306}"\n', "env": {"MYSQL_PORT": "x"}}
    if not unforwarded_env_keys(hard, {}):
        fail("canary[env-forwarding]: an unsupplied os.environ[...] read was NOT "
             "flagged — the KeyError arm is inert, and it is the arm the ancestry "
             "fixtures rely on")
    elif not unforwarded_env_keys(bad, {}):
        fail("canary[env-forwarding]: an unsupplied, bare-read env key was NOT "
             "flagged — the guard is inert and the PR #98 class can recur silently")
    elif unforwarded_env_keys(bad, {"MYSQL_PORT": "3306"}):
        fail("canary[env-forwarding]: a SUPPLIED key was flagged — the guard would "
             "false-red on every healthy fixture")
    elif unforwarded_env_keys(guarded, {}):
        fail("canary[env-forwarding]: a `${K:-default}` read was flagged — the guard "
             "would false-red on the three live steps that deliberately default")
    else:
        ok("canary[env-forwarding]: flags the unsupplied bare read, and ignores both "
           "a supplied key and a defaulted read")


def behavioural_dir(script, key, label, prep=None, expect=None, expect_pass=None,
                    env=None, env_fail=None, resolve=None):
    """`resolve`, when given, is called with the prepared fixture directory and
    returns {"<expression>": "<value>"} for `${{ <expression> }}` occurrences the
    plain input substitution cannot reach — a step OUTPUT, for instance, whose
    value only exists once an earlier step has run. Without it sub_gha rewrites
    those to a sentinel and the predicate is invoked with arguments no fixture
    ever meant it to have."""
    src = os.path.join(FIXTURES, key)
    for case, want_zero in (("pass", True), ("fail", False)):
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "repo")
            shutil.copytree(os.path.join(src, case), work)
            case_script = script
            if resolve:
                resolved = resolve(work, case)
                if resolved is None:
                    fail(f"{label}: could not resolve the {case} fixture's "
                         "configuration — cannot assert on the predicate")
                    continue
                for expr, value in resolved.items():
                    case_script = re.sub(
                        r"\$\{\{\s*" + re.escape(expr) + r"\s*\}\}",
                        value.replace("\\", "\\\\"), case_script)
            if prep:
                p = subprocess.run(["bash", "-c", prep], cwd=work,
                                   text=True, capture_output=True)
                if p.returncode != 0:
                    fail(f"{label}: prep {prep!r} failed on the {case} fixture "
                         f"(exit {p.returncode}) — cannot assert on the predicate\n"
                         f"{p.stdout}{p.stderr}")
                    continue
            # A fail case may differ from its pass case ONLY by environment — that
            # is the whole demonstration for the input-validation fixture, whose two
            # trees are byte-identical.
            case_env = dict(env or {})
            if not want_zero:
                case_env.update(env_fail or {})
            code, out = run_predicate(case_script, work, env=case_env or None)
            if want_zero and code != 0:
                fail(f"{label}: PASS fixture unexpectedly RED (exit {code})\n{out}")
            elif want_zero and expect_pass and any(
                    e not in out for e in ([expect_pass] if isinstance(expect_pass, str)
                                           else expect_pass)):
                # Exit 0 is necessary but not sufficient, for the same reason the
                # non-zero side needs `expect`: a gate that CHECKED NOTHING and a gate
                # that found nothing wrong both exit 0. Without this, a mutation that
                # turns every verification into "could not check" is scored as a pass —
                # which is the exact defect the gates in this repo exist to catch, in
                # the harness that is supposed to catch it.
                missing = [e for e in ([expect_pass] if isinstance(expect_pass, str)
                                       else expect_pass) if e not in out]
                fail(f"{label}: PASS fixture exited 0 but the output does not contain "
                     f"{missing!r} — it may have passed by checking NOTHING\n{out}")
            elif not want_zero and code == 0:
                fail(f"{label}: FAIL fixture was NOT caught (exit 0) — gate is asleep\n{out}")
            elif not want_zero and expect and expect not in out:
                # Non-zero is necessary but not sufficient: a missing toolchain
                # exits 127 and would otherwise be scored as a caught violation.
                fail(f"{label}: FAIL fixture exited {code} but the output does not "
                     f"contain {expect!r} — the gate went red for the WRONG reason\n{out}")
            else:
                if want_zero:
                    detail = "exit 0" + (f", reports {expect_pass!r}" if expect_pass else "")
                else:
                    detail = "non-zero" + (f", reports {expect!r}" if expect else "")
                ok(f"{label}: {case} fixture behaves ({detail})")

def build_diff_repo(tmp, fpath, base_content, added_line, origin_ref=True):
    """Two-branch git repo the diff-based gates need. Base branch 'cwb' holds
    base_content at fpath; the work branch appends added_line.

    origin_ref=False never creates refs/remotes/origin/cwb, so the gate cannot
    resolve its base ref — the silent-pass case a diff-based gate must go RED on
    instead of reporting an empty diff as "nothing changed, passed"."""
    g = ["git", "-c", "user.email=t@t.co", "-c", "user.name=t"]
    def run(*a): subprocess.run(list(a), cwd=tmp, check=True, capture_output=True)
    run(*g, "init", "-q", "-b", "cwb")
    full = os.path.join(tmp, fpath)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    open(full, "w").write(base_content)
    run(*g, "add", "-A"); run(*g, "commit", "-qm", "base")
    if origin_ref:
        run(*g, "update-ref", "refs/remotes/origin/cwb", "HEAD")
    run(*g, "checkout", "-qb", "work")
    with open(full, "a") as f:
        f.write("\n" + added_line + "\n")
    run(*g, "add", "-A"); run(*g, "commit", "-qm", "work")

def build_barrel_repo(tmp, fpath, base_content, work_content, origin_ref=True,
                      extras=None):
    """Two-branch git repo where work branch overwrites fpath with work_content.
    Supports testing both removal (fail) and addition (pass) cases.

    base_content=None -> fpath does not exist on the base branch at all, i.e. a
    barrel file NEW in this PR. That is legitimate and must still pass; it is the
    case a naive "cat-file -e non-zero => fail" fix would have broken.
    origin_ref=False  -> refs/remotes/origin/cwb is never created, so the gate
    cannot resolve its base ref and must go RED.
    extras={path: content} -> extra files written IDENTICALLY on both branches,
    so they contribute no diff. Used to plant a real barrel alongside a
    non-barrel `index.dart`, which is the only way to tell "the gate correctly
    ignored the class file" apart from "the gate found nothing to check at all"."""
    g = ["git", "-c", "user.email=t@t.co", "-c", "user.name=t"]
    def run(*a): subprocess.run(list(a), cwd=tmp, check=True, capture_output=True)
    run(*g, "init", "-q", "-b", "cwb")
    full = os.path.join(tmp, fpath)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if base_content is None:
        open(os.path.join(os.path.dirname(full), "keep.txt"), "w").write("placeholder\n")
    else:
        open(full, "w").write(base_content)
    for xp, xc in (extras or {}).items():
        xfull = os.path.join(tmp, xp)
        xdir = os.path.dirname(xfull)
        if xdir:
            os.makedirs(xdir, exist_ok=True)
        open(xfull, "w").write(xc)
    run(*g, "add", "-A"); run(*g, "commit", "-qm", "base")
    if origin_ref:
        run(*g, "update-ref", "refs/remotes/origin/cwb", "HEAD")
    run(*g, "checkout", "-qb", "work")
    open(full, "w").write(work_content)
    run(*g, "add", "-A"); run(*g, "commit", "-qm", "work")

def _assert_diff(script, label, case, want_zero, tmp, expect=None, env=None):
    code, out = run_predicate(script, tmp, env=env)
    if want_zero and code != 0:
        fail(f"{label}: {case} fixture unexpectedly RED (exit {code})\n{out}")
    elif not want_zero and code == 0:
        fail(f"{label}: {case} fixture was NOT caught (exit 0) — gate is asleep\n{out}")
    elif not want_zero and expect and expect not in out:
        # Non-zero is necessary but not sufficient: a broken predicate can exit
        # 1/127 for reasons unrelated to the violation and would otherwise be
        # scored as a catch.
        fail(f"{label}: {case} fixture exited {code} but the output does not contain "
             f"{expect!r} — the gate went red for the WRONG reason\n{out}")
    else:
        ok(f"{label}: {case} fixture behaves ({'exit 0' if want_zero else 'non-zero'}"
           f"{'' if want_zero or not expect else f', reports {expect!r}'})")

def behavioural_colors(script, label):
    for case, line, want_zero in (
        ("pass", "  final c = colorScheme.primary;", True),
        ("fail", "  final c = Colors.red;", False),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            build_diff_repo(tmp, "lib/w.dart", "class W {}\n", line)
            _assert_diff(script, label, case, want_zero, tmp,
                         expect=None if want_zero else "Hardcoded Colors.* added")
    # R2 — base ref unresolvable. The diff then comes back empty and the gate used
    # to print "No lib/ Dart files changed. Gate passed." and exit 0, i.e. a gate
    # that could not compute its diff scored itself green. Must be RED.
    with tempfile.TemporaryDirectory() as tmp:
        build_diff_repo(tmp, "lib/w.dart", "class W {}\n",
                        "  final c = Colors.red;", origin_ref=False)
        _assert_diff(script, label, "fail[base-ref-unresolvable]", False, tmp,
                     expect="could not resolve base ref")

def behavioural_diff(script, spec, label):
    for case, want_zero in (("pass", True), ("fail", False)):
        with tempfile.TemporaryDirectory() as tmp:
            build_diff_repo(tmp, spec["fpath"], spec["base"], spec[case])
            prep = spec.get("prep")
            if prep:
                p = subprocess.run(["bash", "-c", prep.replace("{ROOT}", ROOT)],
                                   cwd=tmp, text=True, capture_output=True)
                if p.returncode != 0:
                    fail(f"{label}: prep {prep!r} failed on the {case} fixture "
                         f"(exit {p.returncode}) — cannot assert on the predicate\n"
                         f"{p.stdout}{p.stderr}")
                    continue
            _assert_diff(script, label, case, want_zero, tmp,
                         expect=None if want_zero else spec.get("expect"),
                         env=spec.get("env"))

def behavioural_barrel(runs, label):
    """Barrel removal detection, plus the two cases R1 separates.

    The gate's `git show`/`cat-file` probe on the base ref is non-zero for BOTH
    "file is new in this PR" (legitimate) and "base ref will not resolve"
    (uncomputable diff). The first must pass, the second must red; a fix that
    collapses them either way is wrong, so both are pinned here."""
    script = runs[-1]
    fpath = "lib/index.dart"
    base = "export 'a.dart';\nexport 'b.dart';\n"
    # A real barrel, planted unchanged on both branches in the private-file case.
    # Without it an "ignored the private file" pass is indistinguishable from a
    # "found no barrels at all" pass — the gate short-circuits on an empty list.
    real_barrel = {"lib/pkg.dart": "export 'src/a.dart';\nexport 'src/b.dart';\n"}
    # A PRIVATE implementation file that happens to be named index.dart, losing
    # lines. This is pkg_orbit_binder/lib/src/utils/index.dart: the Binder class,
    # zero exports, under lib/src/ so no downstream can import it. Its name alone
    # used to make it a barrel, freezing every line and failing this REQUIRED
    # check on any legitimate refactor.
    klass_base = ("class Binder {\n  void a() {}\n  void b() {}\n  void c() {}\n}\n")
    klass_work = ("class Binder {\n  void a() {}\n}\n")
    # The PR #373 incident itself, and the case with zero coverage before now: a
    # PUBLIC factory class at lib/endpoints/*/index.dart. Zero export lines, so
    # an `^export `-based rule would wave it through — but Rule 66 forbidden
    # action #2 is removing a method from exactly this. Verified live: all 6 of
    # pkg_orbit_client_core's lib/endpoints/*/index.dart have 0 export lines and
    # hold *EndpointsFactory classes; org_service's holds the very three
    # getSpiritual*Endpoints methods Rule 66 cites.
    factory_base = ("class OrgServiceEndpointsFactory {\n"
                    "  SpiritualCauseEndpoints getSpiritualCauseEndpoints() => x;\n"
                    "  SpiritualUnitTypeEndpoints getSpiritualUnitTypeEndpoints() => y;\n}\n")
    factory_work = ("class OrgServiceEndpointsFactory {\n"
                    "  SpiritualCauseEndpoints getSpiritualCauseEndpoints() => x;\n}\n")
    cases = [
        # case, fpath, base_content, work_content, want_zero, expect, origin_ref, extras
        ("pass", fpath, base, "export 'a.dart';\nexport 'b.dart';\nexport 'c.dart';\n",
         True, None, True, None),
        ("fail", fpath, base, "export 'a.dart';\n", False, "RULE 66 VIOLATION", True, None),
        # R1 — barrel file absent at base: NEW in this PR, still a pass.
        ("pass[new-barrel-file-at-base]", fpath, None, base, True, None, True, None),
        # R1 — base ref unresolvable: no diff is computable, so RED.
        ("fail[base-ref-unresolvable]", fpath, base, "export 'a.dart';\n", False,
         "could not resolve base ref", False, None),
        # ── both directions of "protection follows reachability, not filename" ──
        # A: a PRIVATE lib/src/**/index.dart shedding lines must PASS, while a
        #    real barrel sits in the same tree (so the gate provably had
        #    something to check and did not just short-circuit on an empty list).
        ("pass[private-lib-src-index.dart-loses-lines]", "lib/src/utils/index.dart",
         klass_base, klass_work, True, None, True, real_barrel),
        # B: a PUBLIC nested barrel must STILL red when it sheds an export — the
        #    fix must not have bought A by switching the gate off.
        ("fail[public-nested-barrel-still-reds]", "lib/nested/index.dart",
         base, "export 'a.dart';\n", False, "RULE 66 VIOLATION", True, real_barrel),
        # C: a PUBLIC factory index.dart with ZERO exports shedding a METHOD must
        #    still red. This is the PR #373 incident and the case an
        #    `^export `-based rule would have silently let through.
        ("fail[public-factory-method-removal-still-reds]", "lib/endpoints/org_service/index.dart",
         factory_base, factory_work, False, "RULE 66 VIOLATION", True, real_barrel),
    ]
    for case, fp, base_content, work_content, want_zero, expect, origin_ref, extras in cases:
        with tempfile.TemporaryDirectory() as tmp:
            build_barrel_repo(tmp, fp, base_content, work_content,
                              origin_ref=origin_ref, extras=extras)
            _assert_diff(script, label, case, want_zero, tmp, expect=expect)

def assert_rows_completeness(doc, label):
    """Every `steps.<X>.outcome` in the Verdict ROWS env must match a real step
    `id:` in the same job, and every gate step (`id:` + `continue-on-error: true`)
    must have a matching row. Failing either half is a broken gate assertion:
    a stale row resolves to "" and (until 2026-09-11) was printed as "not enabled
    for this repo" — a comment reading as mitigation while nothing was checked. A
    silent step (id present, no row) fails without appearing in the summary, and
    with continue-on-error: true the job still passes.

    Falsified by removing a row while keeping its step, or renaming a step id while
    keeping the row — either produces a named RED here rather than a silent green
    on a live consumer.
    """
    import re
    job = next(iter((doc.get("jobs") or {}).values()), None)
    if not job:
        fail(f"{label}[rows-completeness]: no jobs in workflow — cannot audit rows")
        return
    steps = job.get("steps") or []
    gate_ids = {s["id"] for s in steps
                if isinstance(s, dict) and s.get("id") and s.get("continue-on-error")}
    verdict = next((s for s in steps
                    if isinstance(s, dict) and str(s.get("name", "")).startswith("Verdict")),
                   None)
    if not verdict:
        fail(f"{label}[rows-completeness]: no Verdict step found — cannot audit rows")
        return
    rows_env = ((verdict.get("env") or {}).get("ROWS") or "")
    if not rows_env:
        fail(f"{label}[rows-completeness]: Verdict has no ROWS env — cannot audit rows")
        return
    row_refs = set(re.findall(r"steps\.([A-Za-z0-9_]+)\.outcome", rows_env))
    missing_id = sorted(row_refs - gate_ids)
    missing_row = sorted(gate_ids - row_refs)
    if missing_id:
        fail(f"{label}[rows-completeness]: ROWS references step id(s) that do not "
             f"exist as `id:` on a gate step in this job — the row would resolve to "
             f'"" at runtime and print as "not enabled for this repo" while holding '
             f"nothing: {', '.join(missing_id)}. Either add the step or delete the row.")
    if missing_row:
        fail(f"{label}[rows-completeness]: gate step id(s) with no ROWS row — a "
             f"failure would go uncounted (continue-on-error preserves the outcome "
             f"but Verdict never reads it): {', '.join(missing_row)}. Either add a "
             f"row or remove the id/continue-on-error.")
    if not missing_id and not missing_row:
        ok(f"{label}[rows-completeness]: {len(gate_ids)} gate id(s) all covered by "
           f"{len(row_refs)} row(s), and vice versa — no silent step, no broken row")


def behavioural_consolidated(named, beh, label, doc=None):
    """Assert every mirrored step is byte-identical to its source predicate, then
    red-proof one of them against a real fixture.

    A reusable WORKFLOW cannot be `uses:`d as a STEP, so a job that consolidates
    several gates to save billed minutes has no choice but to copy their `run:`
    blocks. Copies drift. This is what stops them: the equality is asserted against
    the LIVE source predicate on every PR to this repo, so editing one side alone
    reds here and says which pair disagrees. Nothing is duplicated silently.
    """
    # Rows/ids completeness — the "not enabled for this repo" arm in Verdict is a
    # legitimate opt-out ONLY if the row it prints refers to a real gate step in the
    # same job. A row referring to a step that does not exist (typo, rename, delete)
    # resolves to "" at runtime and used to print the same mitigation string; the
    # orchestrator's ruling: a boundary whose loss is documented as "not enabled for
    # this repo" is worse than one nobody noticed. This assertion refuses to ship a
    # workflow that would print that comment while holding nothing, so the runtime
    # arm that now fails on "" never has to.
    if doc is not None:
        assert_rows_completeness(doc, label)

    for step_name, (src_file, src_step) in beh["mirrors"].items():
        mine = named.get(step_name)
        if mine is None:
            fail(f"{label}: mirrored step {step_name!r} no longer exists in this gate — "
                 "repoint or remove the mirror; do NOT let it silently stop asserting.")
            continue
        src_path = os.path.join(WF_DIR, src_file)
        if not os.path.exists(src_path):
            fail(f"{label}: mirror source {src_file} is gone — the consolidated copy is "
                 "now the only copy and nothing can check it.")
            continue
        theirs = extract_named_runs(load_yaml(src_path)).get(src_step)
        if theirs is None:
            fail(f"{label}: source step {src_step!r} no longer exists in {src_file} — "
                 "the single-purpose gate changed shape; repoint this mirror.")
        elif mine != theirs:
            fail(f"{label}: {step_name!r} has DRIFTED from {src_file}[{src_step!r}] — "
                 "the consolidated copy and the single-purpose gate no longer agree. "
                 "Edit both in one commit.")
        else:
            ok(f"{label}: {step_name!r} is byte-identical to {src_file}[{src_step!r}]")
    if beh.get("unmirrored"):
        print(f"  ⤳ PARTIAL: no equality assertion possible for — {beh['unmirrored']}")
    # Same stale-fixture guard as the `step` entries: these three are run with a
    # hardcoded env too (behavioural_secretscan supplies BASE_SHA, the other two
    # supply nothing), so an env: key added to any of them has to land in the
    # fixture in the same commit or the PASS side reds for the wrong reason.
    nsteps = extract_named_steps(doc) if doc is not None else {}
    for sn, fx in ([(beh["redproof"][0], {})]
                   + [(s, {}) for s, _, _ in beh.get("b9_steps", [])]
                   + [(beh["secretscan_step"], {"BASE_SHA": "<built from the fixture repo>"})]):
        if sn in nsteps:
            assert_env_forwarded(nsteps[sn], fx, f"{label}[{sn}]")

    rp_step, rp_key, rp_expect = beh["redproof"]
    script = named.get(rp_step)
    if script is None:
        fail(f"{label}: red-proof step {rp_step!r} no longer exists — this entry would "
             "be green on a gate proven to catch nothing.")
    else:
        behavioural_dir(script, rp_key, label + "[red-proof]", expect=rp_expect)

    # The secret scan defaults TRUE, so it is live on every consumer, and it is
    # fail-closed. Until env forwarding existed it could not be covered here at all.
    # It must never go back to being silently uncovered.
    for step_name, key, expect in beh.get("b9_steps", []):
        step = named.get(step_name)
        if step is None:
            fail(f"{label}: Rule B9 step {step_name!r} no longer exists — a gate "
                 "wired into a consumer would go uncovered silently.")
        else:
            behavioural_dir(step, key, f"{label}[{key}]", expect=expect)

    for step_name, key, expect, env, env_fail in beh.get("web_steps", []):
        step = named.get(step_name)
        if step is None:
            fail(f"{label}: web width step {step_name!r} no longer exists — a gate "
                 "wired into a consumer would go uncovered silently.")
            continue
        if step_name in nsteps:
            assert_env_forwarded(nsteps[step_name], env, f"{label}[{key}]")
        behavioural_dir(step, key, f"{label}[{key}]", expect=expect,
                        env=env or None, env_fail=env_fail)

    ss = named.get(beh["secretscan_step"])
    if ss is None:
        fail(f"{label}: secret-scan step {beh['secretscan_step']!r} no longer exists — "
             "a fail-closed step live on every consumer would go uncovered silently.")
    else:
        behavioural_secretscan(ss, label + "[secret-scan]")


def behavioural_secretscan(script, label):
    """Three runs, four assertions.

    BASE_SHA is a commit sha that exists only once the fixture repo is built, so
    this cannot be a `dir` fixture — the value is not knowable beforehand.
    """
    # AWS's own published example key: matches the AKIA shape, is not a credential.
    AKIA = "AKIA" + "IOSFODNN7EXAMPLE"
    CLEAN = 'const greeting = "hello";'
    for case, line, sha, want_zero, expect in (
        ("pass",                 CLEAN,                  None, True,
         "Secret scan passed: this PR adds no secret-shaped line."),
        ("fail",                 f'const k = "{AKIA}";', None, False,
         "secret-shaped line(s) added by this PR"),
        # A scanner that cannot compute its diff must RED, never report a clean tree.
        ("fail[base-sha-empty]", CLEAN,                  "",   False,
         "could not resolve the PR base sha"),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            build_diff_repo(tmp, "lib/x.dart", "class X {}\n", line)
            base = subprocess.run(["git", "rev-parse", "cwb"], cwd=tmp,
                                  text=True, capture_output=True).stdout.strip()
            code, out = run_predicate(
                script, tmp, env={"BASE_SHA": base if sha is None else sha})
            if want_zero and code != 0:
                fail(f"{label}: {case} unexpectedly RED (exit {code})\n{out}")
            elif not want_zero and code == 0:
                fail(f"{label}: {case} NOT caught (exit 0) — the gate is asleep\n{out}")
            elif expect not in out:
                fail(f"{label}: {case} exited {code} but did not report {expect!r} — "
                     f"red for the WRONG reason\n{out}")
            else:
                ok(f"{label}: {case} behaves (reports {expect!r})")
            # The step promises the matched text is NEVER echoed: printing it copies
            # the credential into a log, a second disclosure on top of the commit.
            # Nothing asserted that, and a helpful refactor would pass every check above.
            if case == "fail":
                if AKIA in out:
                    fail(f"{label}: fail[secret-not-echoed] — the matched secret WAS "
                         "echoed into the run log.")
                else:
                    ok(f"{label}: fail[secret-not-echoed] — matched text absent from output")

def behavioural_rule84(runs, label):
    """Test all 3 rule84 steps against their respective fixtures."""
    if len(runs) < 3:
        fail(f"{label}: expected 3 run: steps, got {len(runs)}")
        return
    behavioural_dir(runs[0], "rule84-url",      label + "[url]",
                    expect="Hardcoded service host in a flavor")
    behavioural_dir(runs[1], "rule84-fallback",  label + "[fallback]",
                    expect="used as a base-URL fallback")
    behavioural_dir(runs[2], "rule84-chat",      label + "[chat]",
                    expect="holds chat screens owned by pkg_inapp_chat")

def canary(dart_script):
    """Negative test of the test: weaken the dart predicate (strip its `exit 1`)
    and confirm the FAIL fixture stops being caught."""
    weak = dart_script.replace("exit 1", "exit 0")
    if weak == dart_script:
        fail("canary: could not locate `exit 1` to weaken — canary is inert")
        return
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "repo")
        shutil.copytree(os.path.join(FIXTURES, "dart", "fail"), work)
        code, _ = run_predicate(weak, work)
    if code == 0:
        ok("canary: weakened dart predicate goes green on the FAIL fixture — "
           "behavioural assertions genuinely exercise the predicate")
    else:
        fail(f"canary: weakened predicate still exited {code}; the FAIL fixture "
             "does not actually depend on the predicate")

def canary_analyze(analyze_script):
    """Second canary, for the analyze gate specifically.

    The flags are the whole predicate here: `--no-fatal-infos` is deliberate,
    `--no-fatal-warnings` would not be. Weaken the invocation exactly that way
    and assert the FAIL fixture (a warning-level `unused_element`) stops being
    caught — which is what proves the fixture tests the WARNING bar and not just
    'analyze ran'.
    """
    weak = analyze_script.replace("--no-fatal-infos", "--no-fatal-infos --no-fatal-warnings")
    if weak == analyze_script:
        fail("canary[analyze]: `--no-fatal-infos` not found in the analyze predicate — "
             "the gate changed shape; repoint this canary")
        return
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "repo")
        shutil.copytree(os.path.join(FIXTURES, "flutter-analyze", "fail"), work)
        p = subprocess.run(["bash", "-c", "dart pub get --no-example"], cwd=work,
                           text=True, capture_output=True)
        if p.returncode != 0:
            fail(f"canary[analyze]: prep failed\n{p.stdout}{p.stderr}")
            return
        code, _ = run_predicate(weak, work)
    if code == 0:
        ok("canary[analyze]: predicate weakened to --no-fatal-warnings goes green on "
           "the FAIL fixture — the fixture genuinely tests the warning bar")
    else:
        fail(f"canary[analyze]: weakened predicate still exited {code}; the FAIL "
             "fixture is red for some reason other than the planted warning")

def canary_sql_code_root(default_script):
    """Third canary: proves the code_root fixture depends on the code_root INPUT.

    The `also` fixture above runs the packages/-rooted tree with
    `code_root: packages` and asserts the violation is caught. On its own that
    proves very little — a predicate that IGNORED the input and hardcoded
    `packages` would score exactly the same, and so would one that scanned the
    whole tree recursively from the repo root.

    So run the SAME violating tree at the DEFAULT root and require the opposite
    outcome: green, having scanned zero files. That is the live defect this input
    exists to fix (orbit_masterdata_scripts, whose SQL template files sit under
    packages/*/src with no root src/ at all — the gate passed there having read
    nothing). Reproducing it here is what makes the pair a test rather than a
    coincidence.

    `default_script` is the predicate with DECLARED defaults substituted, i.e.
    code_root='src'.
    """
    fixture = os.path.join(FIXTURES, "sql-semicolon-code-root", "fail")
    if not os.path.isdir(fixture):
        fail("canary[sql-code_root]: the packages/-rooted FAIL fixture is missing — "
             "the code_root assertion above has nothing to depend on")
        return
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "repo")
        shutil.copytree(fixture, work)
        code, out = run_predicate(default_script, work)
    if code != 0:
        fail(f"canary[sql-code_root]: the packages/-rooted FAIL fixture exited {code} at "
             "the DEFAULT root, but nothing there is reachable from src/. Either the "
             "fixture is not actually rooted under packages/, or the predicate no "
             "longer honours code_root — either way the code_root assertion above "
             f"proves nothing.\n{out}")
    elif "0 .sql.ts file(s) scanned" not in out:
        fail(f"canary[sql-code_root]: exited 0 at the default root but did not report "
             f"scanning zero files, so the silent-pass shape is not confirmed\n{out}")
    else:
        ok("canary[sql-code_root]: the same violating tree goes GREEN having scanned 0 "
           "files at the default root — the silent pass code_root exists to fix is "
           "reproduced, so the packages/ assertion genuinely depends on the input")

# ── actionlint: workflow-validity check ──────────────────────────────────────
# Added 2026-08-10 after notify-host-tip-moved.yml was fanned out to 13 repos
# carrying a literal empty `${{ }}` inside what reads as a shell comment in a
# `run:` body. Actions evaluates expressions everywhere in a run: block scalar —
# `#` means nothing to it — and an empty expression cannot compile, so Actions
# REJECTED the whole workflow at validation time.
#
# Nothing in this harness could see it. The file is valid YAML: yaml.safe_load
# parses it clean, so load_yaml() and bash_n() both pass it. And the symptom on
# GitHub is an absence, not a red step: a workflow that fails validation never
# gets its trigger filter evaluated, so a run is materialised for EVERY push
# regardless of `on: push: branches:`, then dies in 0s with 0 jobs, a 404
# logs_url and the file PATH reported where the `name:` should be. It went
# unnoticed for days because there was nothing to read.
#
# actionlint parses GitHub's expression grammar, which is the one thing
# yaml.safe_load and `bash -n` structurally cannot do.
ACTIONLINT_FLAGS = ["-no-color", "-oneline", "-shellcheck=", "-pyflakes="]
# NARROWED, deliberately. The two empty flags disable actionlint's shellcheck
# and pyflakes integrations. On this tree at c8b4cf4 they contribute four
# pre-existing style/info findings — SC2005 (colors gate), SC2016 (dart gate),
# SC2086 (rule84 gate), SC2001 (sql-typestring gate) — none of which this PR
# introduced, and silencing them means editing live predicates that every
# consumer repo resolves `@main`. Turning them on would red this harness on day
# one for reasons no PR caused, which is how a gate gets disabled by whoever is
# unblocking a release at 2am.
#   What the exclusion costs: no shell-quoting lint (SC2086-class unquoted
#   expansion) and no lint of embedded python heredocs beyond the py_compile
#   above. What it does NOT cost: anything in the expression/syntax class — that
#   is actionlint's own parser, unaffected by these flags, and the fixture below
#   pins exactly that. Re-enable by clearing the two flags once the four are
#   fixed in their own PR.

# The defective line, verbatim from notify-host-tip-moved.yml @ 6fba4248 (the
# fan-out commit). Copied rather than paraphrased on purpose: a fixture that
# tests a hand-written approximation of a bug proves nothing about the bug.
BROKEN_EXPR_LINE = (
    "          # $GITHUB_REPOSITORY / $GITHUB_SHA rather than `${{ }}` interpolation —"
)
FIXED_EXPR_LINE = BROKEN_EXPR_LINE.replace("`${{ }}` interpolation",
                                           "expression interpolation")
ACTIONLINT_FIXTURE = """name: Notify host — tip moved
on:
  push:
    branches: [cwb]
permissions: {}
jobs:
  notify:
    name: dispatch package-tip-moved
    runs-on: ubuntu-latest
    steps:
      - name: Dispatch to main_org_orbit
        run: |
          set -euo pipefail
__LINE__
          # nothing untrusted gets spliced into the script text.
          echo "dispatched: $GITHUB_REPOSITORY @ $GITHUB_SHA"
"""


def _actionlint(exe, paths, cwd):
    r = subprocess.run([exe] + ACTIONLINT_FLAGS + list(paths),
                       cwd=cwd, text=True, capture_output=True)
    return r.returncode, r.stdout + r.stderr


def actionlint_gate():
    """Lint every workflow in THIS repo, and prove the linter can still go red.

    Fails closed: if actionlint is absent or unrunnable this reds. An absent
    check is precisely the failure mode the incident above consisted of, so
    'could not run the linter' must never score as 'the linter found nothing'.
    """
    print("── actionlint (workflow validity: expression + syntax)")
    exe = shutil.which("actionlint")
    if not exe:
        fail("actionlint: not installed / not on PATH — refusing to score an "
             "un-run linter as green (see the Install actionlint step in "
             "self-test-gates.yml)")
        return

    # Red-proof first: if the fixture does not behave, the clean run below means
    # nothing. Same reasoning as the dart canary — a check that cannot fail
    # proves nothing.
    with tempfile.TemporaryDirectory() as tmp:
        wfd = os.path.join(tmp, ".github", "workflows")
        os.makedirs(wfd)
        cases = [("fixture-broken.yml", BROKEN_EXPR_LINE),
                 ("fixture-control.yml", FIXED_EXPR_LINE)]
        for fn, line in cases:
            with open(os.path.join(wfd, fn), "w") as f:
                f.write(ACTIONLINT_FIXTURE.replace("__LINE__", line))
        code, out = _actionlint(exe, [os.path.join(wfd, "fixture-broken.yml")], tmp)
        if code == 0:
            fail("actionlint[fixture]: the real defect shape (empty `${{ }}` in a "
                 "run: comment) was NOT caught — this actionlint no longer detects "
                 "the incident class")
        elif "[expression]" not in out:
            fail(f"actionlint[fixture]: exited {code} but reported no [expression] "
                 f"finding — red for the WRONG reason\n{out}")
        else:
            ok("actionlint[fixture]: empty `${{ }}` inside a run: comment goes RED "
               "[expression] — the real defect shape is caught")
        code, out = _actionlint(exe, [os.path.join(wfd, "fixture-control.yml")], tmp)
        if code != 0:
            fail(f"actionlint[fixture]: the control (same file, empty expression "
                 f"removed) is not clean — the fixture reds for an unrelated "
                 f"reason and pins nothing\n{out}")
        else:
            ok("actionlint[fixture]: same file with the expression removed is GREEN")

    # Scope: every workflow on disk, derived at runtime. Never a hardcoded list —
    # a list is how a file gets added and stays invisible to its own gate.
    # self-test-gates.yml is INCLUDED here (main() excludes it from the gate loop
    # because it is not a gate; it is still a workflow that can fail validation).
    wfs = sorted(glob.glob(os.path.join(WF_DIR, "*.yml")) +
                 glob.glob(os.path.join(WF_DIR, "*.yaml")))
    if not wfs:
        fail("actionlint: derived zero workflow files from "
             f"{WF_DIR} — scope derivation is broken, not the repo empty")
        return
    code, out = _actionlint(exe, wfs, ROOT)
    if code != 0:
        n = len([l for l in out.splitlines() if l.strip()])
        fail(f"actionlint: {n} finding(s) across {len(wfs)} workflow(s)\n{out}")
    else:
        ok(f"actionlint: all {len(wfs)} workflow(s) clean")
    print()


# ── the M34 auth-coverage gate ───────────────────────────────────────────────
# Required on TEN repos -- measured 2026-09-12 by reading branch protection on
# `sandbox` for every repo carrying a .github/auth-coverage.json: service_auth,
# service_mongo_social, service_mongo_admin, service_orbit_orgs, service_orbit_kafka,
# service_orbit_analytics, service_iap_web_commerce (formerly service_org_broadcast),
# service_marketplace_ecom, service_nearyest, and service_broadcast_audience (added
# 2026-09-12, SPEC_W E1 -- the broadcast eviction destination; auth-coverage is enforced
# on its sandbox with both required contexts, verified via the branch-protection API).
# This comment said FOUR, then NINE; action.yml two directories over is bumped to "Ten
# services" in the same change. Counted, not remembered -- and the count is dated
# because it will move again.
# Deliberately a COMPOSITE ACTION rather than a reusable
# workflow -- see action.yml for why. The side effect is that main()'s loop over
# .github/workflows/ structurally cannot see it, so the org's most-required
# non-Flutter gate had no coverage here at all.
#
# It also had no red-proof in the wild: every failed run on the `auth-coverage`
# context across the repos then measured failed in a DIFFERENT step of the same job (a
# secret-scan step), never in the predicate. Green forever on the thing it is
# actually for. That is the shape this harness exists to break.
AUTH_COVERAGE_DIR = os.path.join(ROOT, ".github", "actions", "auth-coverage")

# Both looked up BY NAME, so a rename in action.yml fails loudly here rather than
# silently degrading into a sentinel.
CONFIG_STEP_NAME = "Resolve the scan configuration from the BASE branch"

# The route planted in scripts/gate-fixtures/auth-coverage/fail. Asserting on this
# rather than on the gate's banner is what stops the FAIL case being satisfied by
# any other kind of refusal.
PLANTED_ROUTE = "src/api/index.ts:PATCH /organizations/org-dimension"


def canary_auth_coverage(script, resolve):
    """Fourth canary. Weakens the auth-coverage predicate and confirms the FAIL
    fixture stops being caught — proving the behavioural assertion above depends on
    the predicate rather than on anything incidental. There was no canary on this
    gate, and it is the one every route closure in the estate is measured against."""
    weak = script.rstrip() + " || true\n"
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "repo")
        shutil.copytree(os.path.join(FIXTURES, "auth-coverage", "fail"), work)
        resolved = resolve(work, "fail")
        if resolved is None:
            fail("canary[auth-coverage]: could not resolve the fixture's "
                 "configuration — canary is inert")
            return
        for expr, value in resolved.items():
            weak = re.sub(r"\$\{\{\s*" + re.escape(expr) + r"\s*\}\}", value, weak)
        code, _ = run_predicate(weak, work)
    if code == 0:
        ok("canary[auth-coverage]: weakened predicate goes green on the FAIL "
           "fixture — the behavioural assertion genuinely exercises it")
    else:
        fail(f"canary[auth-coverage]: weakened predicate still exited {code}; the "
             "FAIL fixture does not actually depend on the predicate")


def auth_coverage_gate():
    print("── .github/actions/auth-coverage (composite action; required on 10 repos)")
    action = os.path.join(AUTH_COVERAGE_DIR, "action.yml")
    if not os.path.exists(action):
        fail("auth-coverage: action.yml is missing — a gate ten repos require has "
             "no predicate on disk")
        return
    doc = load_yaml(action)
    named = {st["name"]: st["run"] for st in ((doc.get("runs") or {}).get("steps") or [])
             if isinstance(st, dict) and st.get("run") and st.get("name")}
    script = named.get("Auth coverage")
    if script is None:
        fail("auth-coverage: step 'Auth coverage' no longer exists in action.yml — the "
             "action changed shape. Repoint the fixture BY NAME; do not let it fall "
             "back to a positional guess.")
        return
    if bash_n(script, "auth-coverage"):
        ok("auth-coverage: bash -n clean")

    # The scan roots and the allowlist path are no longer action INPUTS. They are
    # OUTPUTS of an earlier step, which reads them from the pull request's BASE
    # branch so the branch under review cannot choose what gets scanned. sub_inputs
    # cannot see a step output and sub_gha rewrites it to a sentinel, so the fixture
    # would invoke the predicate with a directory that does not exist — and the
    # predicate would refuse, correctly, having been asked the wrong question.
    #
    # So the harness runs the resolving step instead of guessing what it produces.
    # That is strictly more coverage than the input substitution it replaces: the
    # step's own shell, its JSON parsing and validation, and the wiring between the
    # two steps are all now exercised, and the fixtures carry the same
    # .github/auth-coverage.json a real repository must commit to its base branch.
    config_step = named.get(CONFIG_STEP_NAME)
    if config_step is None:
        fail(f"auth-coverage: step {CONFIG_STEP_NAME!r} no longer exists in "
             "action.yml — the action changed shape. Repoint this BY NAME; do not "
             "let the fixture fall back to a sentinel, which is how both fixtures "
             "silently started asserting nothing about routes.")
        return

    script = sub_inputs(script, input_defaults(doc)).replace(
        "$GITHUB_ACTION_PATH", AUTH_COVERAGE_DIR)

    def resolve_config(work, _case):
        """Run the action's own configuration step in the fixture and read its
        outputs. GITHUB_BASE_REF is deliberately unset: that is the step's
        not-a-pull-request path, which reads the checked-out file, so the fixture
        needs no git remote. The base-versus-head distinction is what the step is
        FOR and cannot be exercised offline — it is asserted in the action's own
        self-test, which runs as its own step of the same job."""
        outfile = os.path.join(work, "_gha_output")
        open(outfile, "w").close()
        env = {k: v for k, v in os.environ.items() if k != "GITHUB_BASE_REF"}
        env.update({"GITHUB_OUTPUT": outfile, "RUNNER_TEMP": work})
        r = subprocess.run(["bash", "-c", sub_gha(config_step)], cwd=work,
                           text=True, capture_output=True, env=env)
        if r.returncode != 0:
            print(f"    (config step exited {r.returncode})\n{r.stdout}{r.stderr}")
            return None
        out = {}
        for line in open(outfile):
            if "=" in line:
                k, v = line.rstrip("\n").split("=", 1)
                out[f"steps.config.outputs.{k}"] = v
        return out if {"steps.config.outputs.roots",
                       "steps.config.outputs.allowlist"} <= set(out) else None

    # The assertion names the planted route, NOT the generic banner. The banner is
    # emitted by every refusal this predicate has — including the empty-root one —
    # so asserting on it cannot tell "caught the ungated route" from "could not
    # find the directory". If the fixture's route is ever renamed, this must be
    # renamed with it, and failing loudly is the correct outcome.
    # Same guard, for the two steps this gate actually executes. resolve_config
    # supplies GITHUB_OUTPUT and RUNNER_TEMP; the predicate gets nothing.
    ansteps = extract_named_steps(doc)
    assert_env_forwarded(ansteps.get("Auth coverage") or {}, {}, "auth-coverage")
    assert_env_forwarded(ansteps.get(CONFIG_STEP_NAME) or {},
                         {"GITHUB_OUTPUT": 1, "RUNNER_TEMP": 1},
                         f"auth-coverage[{CONFIG_STEP_NAME}]")

    behavioural_dir(script, "auth-coverage", "auth-coverage",
                    expect=PLANTED_ROUTE, resolve=resolve_config)
    canary_auth_coverage(script, resolve_config)
    print()


def main():
    files = sorted(os.path.basename(p) for p in glob.glob(os.path.join(WF_DIR, "*.yml")))
    files = [f for f in files if f != "self-test-gates.yml"]
    print(f"Found {len(files)} workflow(s) in .github/workflows/\n")

    dart_script = None
    analyze_script = None
    sql_default_script = None
    for fn in files:
        print(f"── {fn}")
        doc = load_yaml(os.path.join(WF_DIR, fn))
        runs = extract_runs(doc)
        named = extract_named_runs(doc)
        nsteps = extract_named_steps(doc)
        steps = extract_steps(doc)
        if not runs:
            print("  (no run: steps)")
        for i, script in enumerate(runs):
            label = f"{fn}[run#{i+1}]"
            if bash_n(script, label):
                ok(f"{label}: bash -n clean")
            pycompile_heredocs(script, label)

        beh = BEHAVIOUR.get(fn)
        # `source`: the gate's predicates live in a composite action this workflow calls
        # (ci-trim item 4: one copy of each predicate). The BY-NAME lookups below read that
        # action, so the fixtures follow the predicate rather than the thin wrapper.
        if beh and beh.get("source"):
            src = os.path.join(ROOT, ".github", beh["source"])
            if not os.path.exists(src):
                fail(f"{fn}: predicate source .github/{beh['source']} is missing")
            else:
                print(f"  (predicates read from .github/{beh['source']})")
                doc = load_yaml(src)
                named = extract_named_runs(doc)
                nsteps = extract_named_steps(doc)
                for i, script in enumerate(extract_runs(doc)):
                    label = f"{beh['source']}[run#{i+1}]"
                    if bash_n(script, label):
                        ok(f"{label}: bash -n clean")
        # The env-forwarding guard for the POSITIONAL kinds, whose fixtures supply no
        # env at all: anything those steps read unguarded out of `env:` is simply unset
        # when the harness runs them. None of them declares an `env:` today, which is
        # exactly why it has to be asserted — the first one to gain a key is the
        # recurrence, and without this it would land as "PASS fixture unexpectedly RED"
        # with nothing pointing at the fixture. The `step` and `consolidated` kinds are
        # guarded at their own call sites, where the per-fixture env is known.
        if beh and beh["kind"] in ("dir", "diff", "colors", "barrel") and steps:
            # `diff` is the one positional kind that forwards `env:` (see
            # behavioural_diff); the rest run with no fixture env at all.
            fixture_env = beh.get("env") if beh["kind"] == "diff" else None
            assert_env_forwarded(steps[-1], fixture_env or {}, fn)
        elif beh and beh["kind"] == "rule84":
            for i in range(min(3, len(steps))):
                assert_env_forwarded(steps[i], {}, f"{fn}[run#{i+1}]")
        if beh is None:
            print(f"  ! no behaviour entry for {fn} — add one (new gate?)")
            fail(f"{fn}: unmapped gate; refusing to silently skip")
        elif beh["kind"] == "dead":
            print(f"  ⚰ DEAD-NO-CALLERS: {beh['reason']}")
        elif beh["kind"] is None:
            print(f"  ⤳ SKIP-BEHAVIOURAL: {beh['reason']}")
        elif beh["kind"] == "dir":
            behavioural_dir(runs[-1], beh["key"], fn, expect=beh.get("expect"))
            if beh.get("key") == "dart":
                dart_script = runs[-1]
        elif beh["kind"] == "step":
            script = named.get(beh["step"])
            if script is None:
                fail(f"{fn}: behavioural step {beh['step']!r} no longer exists in this "
                     "gate — the gate changed shape. Repoint or remove the fixture; "
                     "do NOT let it fall back to a positional guess.")
            else:
                script = sub_inputs(script, fixture_inputs(doc, beh))
                # Checked against the PASS env alone: `env_fail` only reaches the
                # fail case, so a key supplied there and nowhere else still reds the
                # pass side — which is the landmine, not a fix for it.
                assert_env_forwarded(nsteps[beh["step"]], beh.get("env"), fn)
                prep = beh.get("prep")
                behavioural_dir(script, beh["key"], fn,
                                prep=prep and prep.replace("{ROOT}", ROOT),
                                expect=beh.get("expect"),
                                expect_pass=beh.get("expect_pass"),
                                env=beh.get("env"), env_fail=beh.get("env_fail"))
                if beh["key"] == "flutter-analyze":
                    analyze_script = script
                if beh["key"] == "sql-semicolon":
                    sql_default_script = script
            # Additional self-contained predicates in the same gate file. Pinned by
            # name for the same reason the primary is: positional selection would
            # silently retarget the moment a step is added above it. An entry may
            # also carry `inputs` to exercise a NON-default input value — see
            # fixture_inputs.
            for extra in beh.get("also", []):
                xscript = named.get(extra["step"])
                if xscript is None:
                    fail(f"{fn}: behavioural step {extra['step']!r} no longer exists in "
                         "this gate — the gate changed shape. Repoint or remove the "
                         "fixture; do NOT let it fall back to a positional guess.")
                    continue
                assert_env_forwarded(nsteps[extra["step"]], extra.get("env"),
                                     f"{fn}[{extra['step']}:{extra['key']}]")
                behavioural_dir(sub_inputs(xscript, fixture_inputs(doc, extra)),
                                extra["key"], f"{fn}[{extra['step']}:{extra['key']}]",
                                expect=extra["expect"],
                                expect_pass=extra.get("expect_pass"),
                                env=extra.get("env"), env_fail=extra.get("env_fail"))
            if beh.get("note"):
                print(f"  ⤳ PARTIAL: {beh['note']}")
        elif beh["kind"] == "colors":
            behavioural_colors(runs[-1], fn)
        elif beh["kind"] == "diff":
            behavioural_diff(runs[-1], beh, fn)
        elif beh["kind"] == "barrel":
            behavioural_barrel(runs, fn)
        elif beh["kind"] == "rule84":
            behavioural_rule84(runs, fn)
        elif beh["kind"] == "consolidated":
            behavioural_consolidated(named, beh, fn, doc=doc)
        print()

    actionlint_gate()

    auth_coverage_gate()

    print("── canary (negative test of the test)")
    if dart_script:
        canary(dart_script)
    else:
        fail("canary: dart predicate not found")
    if analyze_script:
        canary_analyze(analyze_script)
    else:
        fail("canary[analyze]: analyze predicate not found")
    canary_env_forwarded()
    if sql_default_script:
        canary_sql_code_root(sql_default_script)
    else:
        fail("canary[sql-code_root]: sql predicate not found")
    print()

    if FAILURES:
        print(f"RED — {len(FAILURES)} check(s) failed:")
        for m in FAILURES:
            print(f"  - {m.splitlines()[0]}")
        sys.exit(1)
    print("GREEN — every gate predicate parses and every fixture behaves.")

if __name__ == "__main__":
    main()
