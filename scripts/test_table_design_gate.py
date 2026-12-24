#!/usr/bin/env python3
"""Self-test for scripts/table_design_gate.py: temp git repos, no network. Run: python3 scripts/test_table_design_gate.py

Fixtures: the rule file's §0 example (zero findings), and one shape per check from the 90-day critique
(specs database/critique-tables-2026-09-26-to-12-25.md), each reproducing the finding the critique recorded.
"""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import table_design_gate as G  # noqa: E402

CFG = G.load_config(G.DEFAULT_CONFIG)
BODY = "Fixes a thing.\n\nTable-Design: TABLE-DESIGN-1 rev 4\n"

# coding-rules database/table-design-1-how-a-table-is-built.md §0, verbatim.
EXAMPLE = """-- tenant-migration: per-schema
-- table-kind: entity            -- entity | child | junction | log | config | counter (TD-2)
-- fk-in-code: owner_user_identifier -> purpus_user.user.identifier   (TD-7)
-- fk-in-code: pledge_status_idfr -> taxo.master.id                   (TD-7: tenant to central, TEN-7)
CREATE TABLE IF NOT EXISTS {{TENANT_SCHEMA}}.donation_pledge (          -- tenant table: placeholder, never org_n. (TD-5)
  id                    INT NOT NULL AUTO_INCREMENT,                     -- local surrogate (TD-1)
  identifier            CHAR(36) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL,  -- stable id (TD-2)
  organization_idfr     INT NOT NULL,                                    -- org id: same type as organization.id (TD-3, TD-4)
  campaign_idfr         INT NOT NULL,                                    -- master row, same schema (TD-6)
  owner_user_identifier CHAR(36) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL, -- a user, from outside purpus_user (TD-3)
  pledge_status_idfr    INT NULL,                                        -- taxo.master.id (TD-3)
  amount_minor          BIGINT NOT NULL COMMENT 'amount in minor units (paise) of currency_code',  -- (TD-9, TD-11)
  currency_code         CHAR(3) NOT NULL COMMENT 'ISO 4217',
  is_deleted            TINYINT(1) NOT NULL DEFAULT 0,                   -- (TD-8)
  created_at            DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT 'UTC',
  updated_at            DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT 'UTC',
  PRIMARY KEY (id),
  UNIQUE KEY uq_donation_pledge_identifier (identifier),
  KEY ix_donation_pledge_org_campaign (organization_idfr, campaign_idfr),
  CONSTRAINT fk_donation_pledge_organization_idfr FOREIGN KEY (organization_idfr)
    REFERENCES {{TENANT_SCHEMA}}.organization (id) ON DELETE RESTRICT,
  CONSTRAINT fk_donation_pledge_campaign_idfr FOREIGN KEY (campaign_idfr)
    REFERENCES {{TENANT_SCHEMA}}.donation_campaign (id) ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='A member''s pledge to one campaign of one organisation';     -- (TD-11)
"""

GOOD_TAIL = """  is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uq_identifier (identifier)
) COMMENT='t';
"""
IDENT = "  identifier CHAR(36) COLLATE utf8mb4_unicode_ci NOT NULL,\n"


def central(cols, name="purpus_pay.payment_x", kind=""):
    return (f"-- table-kind: {kind}\n" if kind else "") + f"CREATE TABLE {name} (\n  id INT NOT NULL AUTO_INCREMENT,\n" \
        + IDENT + cols + GOOD_TAIL


def lint(text, path="sql/x.sql", known=None):
    out = []
    G.check_file(path, text, CFG, "svc", known or {}, out)
    return out


def checks(findings, level="fail"):
    return sorted({f.check for f in findings if f.level == level})


class Parse(unittest.TestCase):
    def test_rule_example_has_zero_findings(self):
        self.assertEqual([f.text() for f in lint(EXAMPLE)], [])

    def test_l1_no_primary_key(self):
        self.assertIn("L1", checks(lint(central("").replace("  PRIMARY KEY (id),\n", ""))))

    def test_l2_entity_without_identifier_but_log_passes(self):
        no_ident = central("").replace(IDENT, "").replace("  UNIQUE KEY uq_identifier (identifier)\n", "  KEY k (id)\n")
        self.assertIn("L2", checks(lint(no_ident)))
        self.assertNotIn("L2", checks(lint("-- table-kind: log\n" + no_ident)))

    def test_l2_org_scoped_unique_counts(self):
        t = central("  organization_idfr INT NOT NULL,\n  -- fk-in-code: organization_idfr -> meta.organization.id\n") \
            .replace("(identifier)", "(organization_idfr, identifier)")
        self.assertNotIn("L2", checks(lint(t)))

    def test_l3_int_id_and_text_idfr_and_short_identifier(self):
        t = central("  donor_id INT NOT NULL,\n  campaign_idfr CHAR(36) NOT NULL,\n  event_identifier VARCHAR(64) COLLATE x,\n")
        self.assertEqual([f.what for f in lint(t) if f.check == "L3"].__len__(), 3)

    def test_l4_int_user_id_outside_purpus_user(self):
        t = central("  payer_user_idfr INT NOT NULL,\n  local_user_idfr INT NOT NULL,\n"
                    "  -- fk-in-code: payer_user_idfr -> purpus_user.user.id\n"
                    "  -- fk-in-code: local_user_idfr -> x.local_user.id\n")
        f = [x for x in lint(t) if x.check == "L4"]
        self.assertEqual([x.column for x in f], ["payer_user_idfr"])
        self.assertNotIn("L4", checks(lint(t.replace("purpus_pay.payment_x", "purpus_user.payment_x"))))

    def test_l4_japa_user_idfr_only_inside_orbit_japa(self):
        t = central("  japa_user_idfr INT NOT NULL,\n  -- fk-in-code: japa_user_idfr -> orbit_japa.japa_user.id\n",
                    name="orbit_japa.mala")
        self.assertNotIn("L4", checks(lint(t)))
        self.assertIn("L4", checks(lint(t.replace("orbit_japa.mala", "nearyest.mala"))))

    def test_l5_org_names(self):
        t = central("  org_idfr INT NOT NULL,\n  org_member_idfr INT NOT NULL,\n  org_reviewer_idfr INT NOT NULL,\n"
                    "  -- fk-in-code: org_idfr -> a.b.id\n  -- fk-in-code: org_member_idfr -> a.b.id\n"
                    "  -- fk-in-code: org_reviewer_idfr -> a.b.id\n")
        self.assertEqual(sorted(f.column for f in lint(t) if f.check == "L5"), ["org_idfr", "org_reviewer_idfr"])

    def test_l5_tenant_table_needs_org_column_child_warns(self):
        t = central("", name="{{TENANT_SCHEMA}}.thing")
        self.assertIn("L5", checks(lint(t)))
        self.assertIn("L5", checks(lint("-- table-kind: child\n" + t), "warning"))
        self.assertNotIn("L5", checks(lint("-- table-kind: child\n" + t)))

    def test_l6_literal_org_n_and_its_marked_exceptions(self):
        self.assertIn("L6", checks(lint("ALTER TABLE org_n.org_member ADD COLUMN nick VARCHAR(20) NULL;\n")))
        self.assertNotIn("L6", checks(lint("ALTER TABLE org_n.organization ADD COLUMN nick VARCHAR(20) NULL;\n")))
        self.assertNotIn("L6", checks(lint(
            "ALTER TABLE org_n.org_member ADD COLUMN nick VARCHAR(20) NULL; -- tenant-schema-anchor\n")))
        self.assertIn("L6", checks(lint("ALTER TABLE `bkg_n`.`slot` ADD COLUMN n INT NULL;\n")))

    def test_l7_idfr_needs_fk_or_line(self):
        t = central("  campaign_idfr INT NOT NULL,\n")
        self.assertIn("L7", checks(lint(t)))
        self.assertNotIn("L7", checks(lint("-- fk-in-code: campaign_idfr -> x.campaign.id\n" + t)))
        with_fk = t.replace("  PRIMARY KEY (id),", "  PRIMARY KEY (id),\n  CONSTRAINT fk_c FOREIGN KEY (campaign_idfr) "
                            "REFERENCES purpus_pay.campaign (id),")
        self.assertNotIn("L7", checks(lint(with_fk)))

    def test_l8_lifecycle_columns(self):
        t = central("").replace("  is_deleted TINYINT(1) NOT NULL DEFAULT 0,\n", "")
        self.assertIn("L8", checks(lint(t)))
        self.assertNotIn("L8", checks(lint("-- table-kind: log\n" + t)))

    def test_l9_collation_uuid_default_if_not_exists(self):
        self.assertIn("L9", checks(lint(central("").replace(IDENT, "  identifier CHAR(36) NOT NULL,\n"))))
        self.assertIn("L9", checks(lint(central("  ref CHAR(36) DEFAULT 'uuid()',\n"))))
        self.assertIn("L9", checks(lint("ALTER TABLE purpus_pay.p ADD COLUMN IF NOT EXISTS note VARCHAR(10) NULL;\n")))

    def test_l10_table_comment_is_a_warning(self):
        f = lint(central("").replace(") COMMENT='t';", ");"))
        self.assertIn("L10", checks(f, "warning"))
        self.assertNotIn("L10", checks(f))

    def test_l12_fk_type_must_match(self):
        t = ("CREATE TABLE purpus_pay.parent (id INT NOT NULL, " + IDENT.strip() +
             " is_deleted TINYINT(1), created_at DATETIME, updated_at DATETIME, PRIMARY KEY (id), UNIQUE (identifier))"
             " COMMENT='p';\n" + central("  parent_idfr INT UNSIGNED NOT NULL,\n").replace(
                 "  PRIMARY KEY (id),", "  PRIMARY KEY (id),\n  FOREIGN KEY (parent_idfr) REFERENCES purpus_pay.parent (id),"))
        f = [x for x in lint(t) if x.check == "L12"]
        self.assertEqual(len(f), 1, [x.text() for x in lint(t)])
        self.assertIn("unsigned", f[0].what)

    def test_existing_table_and_column_are_notes(self):
        t = "ALTER TABLE purpus_pay.p ADD COLUMN donor_id INT NULL;\n"
        known = {("purpus_pay", "p"): {"donor_id": G.Column("donor_id", "INT NULL", 1)}}
        self.assertEqual(checks(lint(t, known=known)), [])
        self.assertIn("L3", checks(lint(t, known=known), "note"))
        self.assertIn("L3", checks(lint(t)))

    def test_template_string_migration_and_quoted_parens(self):
        ts = ("// tenant-migration: per-schema\nexport const up = (schema) => `\n"
              "CREATE TABLE IF NOT EXISTS ${escapeId(schema)}.thing (\n  id INT NOT NULL AUTO_INCREMENT,\n" + IDENT +
              "  note VARCHAR(20) COMMENT 'a, b (c',\n" + GOOD_TAIL + "`;\n")
        f = lint(ts, path="src/migrations/001.ts")
        self.assertEqual(checks(f), ["L5"], [x.text() for x in f])   # tenant (marker + ${...}) and no organization_idfr

    def test_generated_nlq_relations_are_skipped(self):
        self.assertEqual(lint("CREATE TABLE `nlq`.`l01_me` (`full_name` VARCHAR(767) NULL) ENGINE=InnoDB;\n"), [])

    def test_body_line(self):
        self.assertIsNone(G.body_check(BODY, CFG))
        self.assertIsNone(G.body_check(BODY.replace("rev 4", "rev 3"), CFG))
        self.assertIn("rev 4", G.body_check(BODY.replace("rev 4", "rev 2"), CFG))
        self.assertIsNotNone(G.body_check("Table-Design: TABLE-DESIGN-1 rev 4 (mostly)", CFG))

    def test_exceptions_rows(self):
        rows = G.read_exceptions("| Table | Column | Check | Reason | Approval |\n|---|---|---|---|---|\n"
                                 "| purpus_pay.p | donor_id | L3 | legacy feed | https://x/1 |\n"
                                 "| purpus_pay.q | - | L2 | no link | |\n")
        self.assertEqual(rows, [("purpus_pay.p", "donor_id", "L3", "legacy feed")])


class Repo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        self.sh("init", "-q", "-b", "sandbox")
        self.sh("config", "user.email", "t@example.com")
        self.sh("config", "user.name", "t")

    def sh(self, *args):
        subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)

    def commit(self, files):
        for path, text in files.items():
            full = os.path.join(self.repo, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(text)
        self.sh("add", "-A")
        self.sh("commit", "-q", "--allow-empty", "-m", "x")

    def gate(self, base, head, body=BODY, mode="block", head_ref="feature", base_branch="sandbox"):
        self.commit(base)
        self.sh("checkout", "-q", "-b", "pr")
        self.commit(head)
        bf = os.path.join(self.repo, ".git", "body.txt")
        with open(bf, "w", encoding="utf-8") as fh:
            fh.write(body)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = G.main(["--repo", self.repo, "--repo-name", "svc", "--base-ref", "sandbox", "--mode", mode,
                         "--body-file", bf, "--head-ref", head_ref, "--base-branch", base_branch,
                         "--snapshot", os.path.join(self.repo, "no-snapshot")])
        return rc, out.getvalue()

    def test_no_ddl_is_green_without_the_body_line(self):
        rc, out = self.gate({"README.md": "a"}, {"src/app.ts": "x"}, body="")
        self.assertEqual(rc, 0, out)
        self.assertIn("no CREATE TABLE", out)

    def test_bad_table_fails_block_and_passes_report(self):
        bad = {"sql/002.sql": central("  donor_id INT NOT NULL,\n")}
        rc, out = self.gate({"sql/001.sql": "SELECT 1;\n"}, bad)
        self.assertEqual(rc, 1, out)
        self.assertIn("L3", out)
        self.assertIn("rule TD-3", out)

    def test_report_mode_never_fails(self):
        rc, out = self.gate({"sql/001.sql": "SELECT 1;\n"}, {"sql/002.sql": central("  donor_id INT NOT NULL,\n")},
                            mode="report")
        self.assertEqual(rc, 0, out)

    def test_missing_body_line_fails(self):
        rc, out = self.gate({"sql/001.sql": "SELECT 1;\n"}, {"sql/002.sql": EXAMPLE}, body="no line")
        self.assertEqual(rc, 1, out)
        self.assertIn("L11", out)

    def test_existing_on_base_is_a_note(self):
        base = {"sql/001.sql": central("  donor_id INT NOT NULL,\n")}
        rc, out = self.gate(base, {"sql/001.sql": base["sql/001.sql"] + "\n-- touched\n"})
        self.assertEqual(rc, 0, out)
        self.assertIn("NOTE", out)

    def test_exception_counts_only_from_the_base(self):
        ex = ("| Table | Column | Check | Reason | Approval |\n|---|---|---|---|---|\n"
              "| purpus_pay.payment_x | donor_id | L3 | partner feed sends ints | https://github.com/purpusgit/specs/pull/1 |\n")
        bad = {"sql/002.sql": central("  donor_id INT NOT NULL,\n")}
        rc, out = self.gate({"sql/001.sql": "SELECT 1;\n"}, {**bad, G.EXCEPTIONS: ex})
        self.assertEqual(rc, 1, out)                       # added in the same PR: not applied

    def test_exception_on_base_passes(self):
        ex = ("| purpus_pay.payment_x | donor_id | L3 | partner feed sends ints | https://github.com/purpusgit/specs/pull/1 |\n")
        rc, out = self.gate({G.EXCEPTIONS: ex}, {"sql/002.sql": central("  donor_id INT NOT NULL,\n")})
        self.assertEqual(rc, 0, out)
        self.assertIn("KEPT", out)

    def test_promotion_pr_is_skipped(self):
        rc, out = self.gate({"sql/001.sql": "SELECT 1;\n"}, {"sql/002.sql": central("  donor_id INT NOT NULL,\n")},
                            head_ref="sandbox", base_branch="main")
        self.assertEqual(rc, 0, out)
        self.assertIn("promotion PR", out)

    def test_test_and_mirror_files_are_never_read(self):
        bad = central("  donor_id INT NOT NULL,\n")
        rc, out = self.gate({"README.md": "a"}, {"sql/test/x.sql": bad, "sql/x-mirror.sql": bad, "ci/x.sql": bad},
                            body="")
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main(verbosity=1)
