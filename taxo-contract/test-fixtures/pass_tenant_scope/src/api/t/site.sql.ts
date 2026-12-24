// Two deliberate reads, exempt in this file with a count of two (the fixture contract).
const A = `SELECT id FROM ${s}.org_member WHERE identifier = ? LIMIT 2`;
const B = `SELECT COUNT(*) FROM ${s}.org_member WHERE user_idfr = ?`;
