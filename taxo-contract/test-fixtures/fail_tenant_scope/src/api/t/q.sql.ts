// Planted N2 failures: each statement reads or writes a shared tenant table with no organization_idfr predicate.
const A = `SELECT * FROM ${schema}.org_member WHERE id = ?`;
const B = `
  UPDATE ${org.tenantSchema}.org_member_request
  SET status = 'closed'
  WHERE identifier = ?`;
const C = `DELETE FROM org_n.org_campaign WHERE id = ?`;
// organization_idfr only in the SELECT list is not a filter.
const D = `SELECT id, organization_idfr FROM ${s}.org_project WHERE is_deleted = 0`;
