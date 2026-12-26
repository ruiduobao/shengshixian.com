// Local D1-compatible adapter over node:sqlite DatabaseSync (read/write).
//
// Used only by tools/preview-worker.mjs and local integration tests so the real
// cloud/worker.mjs handlers can run against an isolated local SQLite database
// (fresh :memory: by default, or an explicit newly-created path). It is a
// deliberately small subset of the Cloudflare D1 API actually consumed by the
// Worker modules:
//
//   db.prepare(sql).bind(...params).first([column])
//   db.prepare(sql).bind(...params).all()   -> { success, results, meta }
//   db.prepare(sql).bind(...params).run()   -> { success, results: [], meta }
//   db.exec(sql)                            -> delegated to DatabaseSync.exec
//   db.batch([stmt, ...])                   -> single atomic transaction
//
// Statements are prepared eagerly here; every execution compiles with the
// current schema. Results are plain objects (node:sqlite returns null-prototype
// rows), and all async methods return Promises to match D1 semantics (some
// callers attach .catch() to run()).

const STATEMENT = Symbol('ctamap.preview.d1.statement');

function typeError(message) {
  const error = new TypeError(message);
  error.name = 'D1TypeError';
  return error;
}

function normalizeParam(value) {
  if (value === null) return null;
  if (value === undefined) {
    throw typeError('D1_TYPE_ERROR: undefined is not a valid bound value');
  }
  if (typeof value === 'boolean') return value ? 1 : 0;
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) throw typeError('D1_TYPE_ERROR: non-finite number');
    return value;
  }
  if (typeof value === 'string' || typeof value === 'bigint') return value;
  if (value instanceof ArrayBuffer) return new Uint8Array(value);
  if (ArrayBuffer.isView(value)) {
    return new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
  }
  throw typeError(`D1_TYPE_ERROR: unsupported bound value type ${typeof value}`);
}

function normalizeParams(params) {
  const list = Array.isArray(params) ? params : [];
  const out = new Array(list.length);
  for (let index = 0; index < list.length; index += 1) out[index] = normalizeParam(list[index]);
  return out;
}

function toPlainRow(row) {
  if (row === null || typeof row !== 'object') return row;
  const plain = {};
  for (const key of Object.keys(row)) plain[key] = row[key];
  return plain;
}

function stripLeadingSqlNoise(sql) {
  let text = String(sql);
  // Remove leading whitespace and SQL comments so statement classification
  // still works for queries that begin with a comment banner.
  for (;;) {
    const before = text;
    text = text.replace(/^\s+/, '');
    if (text.startsWith('--')) {
      const end = text.indexOf('\n');
      text = end === -1 ? '' : text.slice(end + 1);
    } else if (text.startsWith('/*')) {
      const end = text.indexOf('*/');
      text = end === -1 ? '' : text.slice(end + 2);
    }
    if (text === before) break;
  }
  return text;
}

const DML_RE = /^(?:insert|update|delete|replace)\b/i;

function makeResult(results, changes, lastRowId, rowsRead = 0) {
  const written = Number(changes) || 0;
  const lastId = Number(lastRowId) || 0;
  const read = Math.max(0, Number(rowsRead) || 0);
  return {
    success: true,
    results,
    meta: {
      duration: 0,
      changes: written,
      last_row_id: lastId,
      rows_read: read,
      rows_written: written,
      size_after: 0,
    },
  };
}

export function createD1(sqlite) {
  if (!sqlite || typeof sqlite.prepare !== 'function' || typeof sqlite.exec !== 'function') {
    throw typeError('createD1 requires a node:sqlite DatabaseSync-compatible instance');
  }

  function compile(sql) {
    if (typeof sql !== 'string' || !sql.trim()) throw typeError('D1 prepare requires a non-empty SQL string');
    try {
      return sqlite.prepare(sql);
    } catch (error) {
      // Preserve SQLite's message (cloud modules match e.g. /no such table/,
      // /UNIQUE constraint failed/) while normalising the error shape.
      const wrapped = error instanceof Error ? error : new Error(String(error));
      wrapped.name = wrapped.name || 'D1Error';
      throw wrapped;
    }
  }

  function executeAll(sql, params) {
    const statement = compile(sql);
    const rows = statement.all(...normalizeParams(params));
    const list = Array.isArray(rows) ? rows.map(toPlainRow) : [];
    const dml = DML_RE.test(stripLeadingSqlNoise(sql));
    return makeResult(list, dml ? list.length : 0, 0, list.length);
  }

  function executeRun(sql, params) {
    const statement = compile(sql);
    const info = statement.run(...normalizeParams(params));
    return makeResult([], info?.changes ?? 0, info?.lastInsertRowid ?? 0, 0);
  }

  function executeFirst(sql, params, column) {
    const statement = compile(sql);
    const row = statement.get(...normalizeParams(params));
    if (row === null || row === undefined) return null;
    if (column !== undefined && column !== null) {
      const plain = toPlainRow(row);
      return Object.prototype.hasOwnProperty.call(plain, column) ? plain[column] : null;
    }
    return toPlainRow(row);
  }

  function makeStatement(sql, params) {
    const statement = {
      bind(...nextParams) {
        return makeStatement(sql, nextParams);
      },
      async first(column) {
        return executeFirst(sql, params, column);
      },
      async all() {
        return executeAll(sql, params);
      },
      async run() {
        return executeRun(sql, params);
      },
      async raw() {
        const result = executeAll(sql, params);
        return result.results.map((row) => Object.values(row));
      },
    };
    Object.defineProperty(statement, STATEMENT, {
      value: Object.freeze({ sql, params: params.slice() }),
      enumerable: false,
    });
    return statement;
  }

  function batch(statements) {
    if (!Array.isArray(statements)) return Promise.reject(typeError('D1 batch requires an array of statements'));
    if (statements.length === 0) return Promise.resolve([]);
    for (const statement of statements) {
      if (!statement || !statement[STATEMENT]) {
        return Promise.reject(typeError('D1 batch only accepts statements created by db.prepare(...).bind(...)'));
      }
    }
    // DatabaseSync calls are synchronous; the whole transaction runs in one
    // turn with no interleaving handlers. Restore an outer transaction with a
    // savepoint when called from inside one.
    const nested = Boolean(sqlite.isTransaction);
    const savepoint = nested ? `ctamap_preview_sp_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}` : null;
    try {
      sqlite.exec(nested ? `SAVEPOINT ${savepoint}` : 'BEGIN IMMEDIATE');
    } catch (error) {
      return Promise.reject(error);
    }
    try {
      const results = [];
      for (const statement of statements) {
        const { sql, params } = statement[STATEMENT];
        const compiled = compile(sql);
        const columns = typeof compiled.columns === 'function' ? compiled.columns() : [];
        const dml = DML_RE.test(stripLeadingSqlNoise(sql));
        if (Array.isArray(columns) && columns.length > 0) {
          const rows = compiled.all(...normalizeParams(params)).map(toPlainRow);
          results.push(makeResult(rows, dml ? rows.length : 0, 0, rows.length));
        } else {
          const info = compiled.run(...normalizeParams(params));
          results.push(makeResult([], info?.changes ?? 0, info?.lastInsertRowid ?? 0, 0));
        }
      }
      sqlite.exec(nested ? `RELEASE SAVEPOINT ${savepoint}` : 'COMMIT');
      return Promise.resolve(results);
    } catch (error) {
      try {
        sqlite.exec(nested ? `ROLLBACK TO SAVEPOINT ${savepoint}` : 'ROLLBACK');
        if (nested) sqlite.exec(`RELEASE SAVEPOINT ${savepoint}`);
      } catch { /* transaction already aborted */ }
      return Promise.reject(error);
    }
  }

  return {
    prepare(sql) {
      return makeStatement(sql, []);
    },
    batch,
    async exec(sql) {
      if (typeof sql !== 'string') throw typeError('D1 exec requires a SQL string');
      return sqlite.exec(sql);
    },
    async dump() {
      return sqlite.serialize ? sqlite.serialize() : new ArrayBuffer(0);
    },
  };
}

export default { createD1 };
