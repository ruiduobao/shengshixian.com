import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { createD1 } from './preview-d1.mjs';

function freshSchema() {
  const sqlite = new DatabaseSync(':memory:');
  sqlite.exec(`CREATE TABLE items(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    flag INTEGER DEFAULT 0,
    blob BLOB
  );`);
  return { sqlite, d1: createD1(sqlite) };
}

test('createD1 prepare/bind returns D1-shaped async results', async () => {
  const { d1 } = freshSchema();
  const insert = d1.prepare('INSERT INTO items(name, flag) VALUES(?, ?)');
  assert.equal(typeof insert.run, 'function');
  assert.equal(typeof insert.bind, 'function');

  const pending = insert.bind('alpha', true).run();
  assert.equal(typeof pending.then, 'function');
  const inserted = await pending;
  assert.equal(inserted.success, true);
  assert.deepEqual(inserted.results, []);
  assert.equal(inserted.meta.changes, 1);
  assert.equal(inserted.meta.last_row_id, 1);

  // The original prepared statement stays reusable and binds are independent.
  const beta = await insert.bind('beta', false).run();
  assert.equal(beta.meta.last_row_id, 2);

  const all = await d1.prepare('SELECT id, name, flag FROM items ORDER BY id').all();
  assert.equal(all.success, true);
  assert.deepEqual(all.results, [
    { id: 1, name: 'alpha', flag: 1 },
    { id: 2, name: 'beta', flag: 0 },
  ]);
  assert.equal(Object.getPrototypeOf(all.results[0]), Object.prototype);
  assert.equal(all.meta.changes, 0);

  const first = await d1.prepare('SELECT * FROM items WHERE name=?').bind('alpha').first();
  assert.deepEqual(first, { id: 1, name: 'alpha', flag: 1, blob: null });
  assert.equal(Object.getPrototypeOf(first), Object.prototype);
  assert.equal(await d1.prepare('SELECT * FROM items WHERE name=?').bind('nope').first(), null);
  assert.equal(await d1.prepare('SELECT name FROM items WHERE id=?').bind(2).first('name'), 'beta');
});

test('createD1 binds booleans/null/typed arrays and rejects undefined', async () => {
  const { d1 } = freshSchema();
  const bytes = new Uint8Array([1, 2, 3]);
  const inserted = await d1.prepare('INSERT INTO items(name, flag, blob) VALUES(?, ?, ?)')
    .bind('bin', false, bytes.buffer).run();
  assert.equal(inserted.meta.changes, 1);
  const row = await d1.prepare('SELECT flag, blob FROM items WHERE name=?').bind('bin').first();
  assert.equal(row.flag, 0);
  assert.deepEqual([...row.blob], [1, 2, 3]);

  await assert.rejects(
    () => d1.prepare('INSERT INTO items(name) VALUES(?)').bind(undefined).run(),
    /D1_TYPE_ERROR/,
  );
  await assert.rejects(
    () => d1.prepare('INSERT INTO items(name, flag) VALUES(?, ?)').bind('x', Number.NaN).run(),
    /D1_TYPE_ERROR/,
  );
});

test('createD1 RETURNING via all()/first() exposes rows and meta', async () => {
  const { d1 } = freshSchema();
  const returned = await d1.prepare('INSERT INTO items(name) VALUES(?) RETURNING id, name').bind('ret').all();
  assert.deepEqual(returned.results, [{ id: 1, name: 'ret' }]);
  assert.equal(returned.meta.changes, 1);
  const first = await d1.prepare('UPDATE items SET flag=1 WHERE name=? RETURNING id, flag').bind('ret').first();
  assert.deepEqual(first, { id: 1, flag: 1 });
  const none = await d1.prepare('UPDATE items SET flag=1 WHERE name=? RETURNING id').bind('missing').first();
  assert.equal(none, null);
});

test('createD1 batch is atomic with per-statement results and rollback', async () => {
  const { d1 } = freshSchema();
  await d1.prepare('INSERT INTO items(name, flag) VALUES(?, ?)').bind('seed', 0).run();
  const results = await d1.batch([
    d1.prepare('UPDATE items SET flag=? WHERE name=?').bind(1, 'seed'),
    d1.prepare('INSERT INTO items(name, flag) VALUES(?, ?) RETURNING id, name').bind('next', 1),
    d1.prepare('SELECT name FROM items ORDER BY id').bind(),
  ]);
  assert.equal(results.length, 3);
  assert.equal(results[0].success, true);
  assert.equal(results[0].meta.changes, 1);
  assert.deepEqual(results[1].results, [{ id: 2, name: 'next' }]);
  assert.equal(results[1].meta.changes, 1);
  assert.deepEqual(results[2].results, [{ name: 'seed' }, { name: 'next' }]);

  const before = await d1.prepare('SELECT count(*) AS n FROM items').first();
  await assert.rejects(
    () => d1.batch([
      d1.prepare('INSERT INTO items(name) VALUES(?)').bind('rolled-back'),
      d1.prepare('INSERT INTO items(name) VALUES(?)').bind('seed'),
    ]),
    /UNIQUE constraint failed/,
  );
  const after = await d1.prepare('SELECT count(*) AS n FROM items').first();
  assert.equal(after.n, before.n);
  assert.equal(await d1.prepare('SELECT id FROM items WHERE name=?').bind('rolled-back').first(), null);

  assert.deepEqual(await d1.batch([]), []);
  await assert.rejects(() => d1.batch([{ bind() {} }]), /batch only accepts statements/);
});

test('createD1 batch nests inside an outer transaction via savepoint', async () => {
  const { sqlite, d1 } = freshSchema();
  sqlite.exec('BEGIN IMMEDIATE');
  const ok = await d1.batch([d1.prepare('INSERT INTO items(name) VALUES(?)').bind('outer-1')]);
  assert.equal(ok.length, 1);
  // Inner failing batch must roll back only its savepoint, keeping outer work.
  await assert.rejects(
    () => d1.batch([
      d1.prepare('INSERT INTO items(name) VALUES(?)').bind('outer-2'),
      d1.prepare('INSERT INTO items(name) VALUES(?)').bind('outer-1'),
    ]),
    /UNIQUE constraint failed/,
  );
  sqlite.exec('COMMIT');
  const rows = await d1.prepare('SELECT name FROM items ORDER BY id').all();
  assert.deepEqual(rows.results.map((row) => row.name), ['outer-1']);
  assert.equal(sqlite.isTransaction, false);
});

test('createD1 exec delegates multi-statement SQL and errors stay readable', async () => {
  const { d1 } = freshSchema();
  await d1.prepare("INSERT INTO items(name) VALUES('a')").run();
  await d1.exec("CREATE TABLE extra(x INTEGER); INSERT INTO extra VALUES(7);");
  const extra = await d1.prepare('SELECT x FROM extra').first();
  assert.equal(extra.x, 7);
  await assert.rejects(
    () => d1.prepare("INSERT INTO items(name) VALUES('a')").run(),
    /UNIQUE constraint failed: items\.name/,
  );
  await assert.rejects(() => d1.prepare('SELECT * FROM missing_table').all(), /no such table/);
  await assert.rejects(() => d1.prepare('   ').all(), /non-empty SQL/);
  assert.throws(() => createD1(null), /node:sqlite/);
});
