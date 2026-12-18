// Independent-review identity gate.
//
// GitHub accounts are provider-scoped opaque IDs (github:<sha256>). When the
// same person signs in through Cloudflare Access or email code they get a
// canonical email identity (email:<sha256>) that differs from the GitHub ID.
// To stop that person reviewing their own proposal/clue under another login
// method, the GitHub callback records each verified email as a canonical
// email identity key in review_identity_keys(account_id, identity_key).
//
// Only verified emails are ever recorded, and only as irreversible hashes:
// no raw email, account merge, role grant, or attachment access happens here.
// The table is append-only (schema triggers reject UPDATE/DELETE).

const enc = new TextEncoder();
const MAX_ID_LENGTH = 512;

function statementFor(db, sql, params) {
  const statement = db.prepare(sql);
  if (!statement) throw new Error('statement unavailable');
  if (typeof statement.bind === 'function') return statement.bind(...params);
  return statement;
}

async function identityKeysOf(db, accountId) {
  const bound = statementFor(db, 'SELECT identity_key FROM review_identity_keys WHERE account_id=?', [accountId]);
  if (typeof bound.all !== 'function') throw new Error('query unavailable');
  const result = await bound.all();
  const rows = Array.isArray(result) ? result : result?.results;
  if (!Array.isArray(rows)) throw new Error('query result invalid');
  const keys = new Set();
  for (const row of rows) {
    if (row && typeof row === 'object' && typeof row.identity_key === 'string') {
      keys.add(row.identity_key);
    }
  }
  return keys;
}

// Canonical email identity key shared by email-code login, Access identities
// and verified GitHub emails: email:<sha256("email\0" + normalized email)>.
export async function emailIdentityKey(email) {
  const digest = new Uint8Array(
    await crypto.subtle.digest('SHA-256', enc.encode(`email\x00${email}`)),
  );
  return `email:${Array.from(digest, (byte) => byte.toString(16).padStart(2, '0')).join('')}`;
}

// Append-only insert of already-verified identity keys. No update or delete is
// ever issued, so an account can never drop or overwrite an existing key.
export async function appendReviewIdentityKeys(db, accountId, identityKeys) {
  if (!db || typeof db.prepare !== 'function') throw new Error('database unavailable');
  if (typeof accountId !== 'string' || !accountId || accountId.length > MAX_ID_LENGTH) {
    throw new Error('account id invalid');
  }
  const unique = new Set();
  for (const key of identityKeys || []) {
    if (typeof key !== 'string' || !key || key.length > MAX_ID_LENGTH) {
      throw new Error('identity key invalid');
    }
    unique.add(key);
  }
  for (const key of unique) {
    const statement = statementFor(
      db,
      'INSERT OR IGNORE INTO review_identity_keys(account_id,identity_key) VALUES(?,?)',
      [accountId, key],
    );
    if (typeof statement.run !== 'function') throw new Error('write unavailable');
    await statement.run();
  }
}

// Returns true only when `actor` may independently review `owner`'s work.
// Mirrors the schema's review trigger and adds fail-closed DB handling:
//   - same raw account id is never independent;
//   - a GitHub account with no trusted identity key is never independent;
//   - accounts sharing any recorded identity key are the same person;
//   - a canonical email account id is itself an identity key, so it matches
//     the other account's recorded keys in either direction;
//   - a database/query failure returns false instead of allowing review.
export async function independentReviewer(db, owner, actor) {
  try {
    if (typeof owner !== 'string' || typeof actor !== 'string') return false;
    if (!owner || !actor || owner.length > MAX_ID_LENGTH || actor.length > MAX_ID_LENGTH) return false;
    if (owner === actor) return false;
    if (!db || typeof db.prepare !== 'function') return false;

    // Always consult the database for both accounts so a missing table or
    // database error fails closed even when both IDs are canonical emails.
    const ownerKeys = await identityKeysOf(db, owner);
    const actorKeys = await identityKeysOf(db, actor);

    const ownerLower = owner.toLowerCase();
    const actorLower = actor.toLowerCase();
    const ownerIsGithub = ownerLower.startsWith('github:');
    const actorIsGithub = actorLower.startsWith('github:');
    const ownerIsEmail = ownerLower.startsWith('email:');
    const actorIsEmail = actorLower.startsWith('email:');

    if (ownerIsGithub && ownerKeys.size === 0) return false;
    if (actorIsGithub && actorKeys.size === 0) return false;

    for (const key of ownerKeys) {
      if (actorKeys.has(key)) return false;
    }
    if (ownerIsEmail && actorKeys.has(owner)) return false;
    if (actorIsEmail && ownerKeys.has(actor)) return false;

    return true;
  } catch {
    return false;
  }
}
