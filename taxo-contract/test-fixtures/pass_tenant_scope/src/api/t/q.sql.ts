// The same statements, each scoped or exempt: the checker must stay green.
const A = `SELECT * FROM ${schema}.org_member WHERE id = ? AND organization_idfr = ?`;
const B = `
  UPDATE ${org.tenantSchema}.org_member_request
  SET status = 'closed'
  WHERE identifier = ? AND om.organization_idfr IN (?)`;
// A join constrained by a parent that filtered organization_idfr in the same statement.
const C = `
  SELECT c.* FROM ${s}.org_campaign c
  JOIN ${s}.org_project p ON p.id = c.project_idfr
  WHERE p.organization_idfr = ?`;
// The predicate written the other way round.
const D = `SELECT id FROM ${s}.org_project p WHERE ? = p.organization_idfr`;
// A table on tenant_scope_exempt (the fixture contract).
const E = `SELECT * FROM ${s}.fixture_exempt_table WHERE id = ?`;
// INSERT is not judged; a non-tenant schema is not judged.
const F = `INSERT INTO ${s}.org_member (id) VALUES (?)`;
const G = `SELECT * FROM meta.organization WHERE id = ?`;
// The org filter inside a nested template counts for its statement.
const H = `SELECT * FROM ${s}.org_member WHERE id = ? ${orgId ? `AND organization_idfr = ?` : ''}`;
