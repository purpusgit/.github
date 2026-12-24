// The same file with a third read: over its count of two, so all three are red.
const A = `SELECT id FROM ${s}.org_member WHERE identifier = ? LIMIT 2`;
const B = `SELECT COUNT(*) FROM ${s}.org_member WHERE user_idfr = ?`;
const C = `UPDATE ${s}.org_member SET is_deleted = 1 WHERE id = ?`;
