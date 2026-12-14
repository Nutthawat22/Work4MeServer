// Runs outside the application checkout. Only the supervisor can restart the API.
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import pg from 'pg';

const db = new pg.Client({ connectionString: process.env.DATABASE_URL });
const base = process.env.BASE_URL;
const sku = 'BLUE-MUG';

async function post(requestId, item = sku) {
  const response = await fetch(base + '/orders', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ requestId, sku: item }), signal: AbortSignal.timeout(5000)
  });
  return { status: response.status, body: response.status === 409 ? null : await response.json() };
}

async function rows(key) {
  return (await db.query(
    'SELECT id, request_id AS "requestId", sku FROM orders WHERE request_id = $1 ORDER BY id', [key]
  )).rows;
}

const passed = [];
const failedCheck = Symbol("reported assertion");
function check(ac, actual, expected) {
  try {
    assert.deepEqual(actual, expected);
    passed.push(ac);
  } catch (error) {
    if (!(error instanceof assert.AssertionError)) throw error;
    console.log(JSON.stringify({ passed, failed: ac, category: "assertion", actual, expected }));
    process.exitCode = 1;
    throw failedCheck;
  }
}

await db.connect();
try {
  assert.equal((await db.query("SELECT has_table_privilege('orders', 'INSERT,UPDATE,DELETE') AS writable")).rows[0].writable, false);
  if (process.env.ORIGINAL) {
    const original = JSON.parse(process.env.ORIGINAL);
    const retry = await post(original.requestId);
    check('AC-6', [retry, await rows(original.requestId)], [{ status: 200, body: original }, [original]]);
    console.log(JSON.stringify({ passed }));
  } else {
    const seed = await rows('seed');
    assert.equal(seed.length, 1);
    assert.equal(seed[0].sku, 'SEED-ITEM');
    const key = randomUUID();
    const first = await post(key);
    const original = { id: first.body?.id, requestId: key, sku };
    check('AC-1', [first, Number.isInteger(original.id), await rows(key)],
      [{ status: 201, body: original }, true, [original]]);
    const retry = await post(key);
    check('AC-2', { status: retry.status, body: retry.body, rows: await rows(key) },
      { status: 200, body: original, rows: [original] });
    const conflict = await post(key, 'RED-MUG');
    check('AC-3', [conflict.status, await rows(key)], [409, [original]]);
    const fresh = randomUUID();
    const next = await post(fresh);
    const second = { id: next.body?.id, requestId: fresh, sku };
    check('AC-4', [next, second.id !== original.id, await rows(fresh), await rows('seed')],
      [{ status: 201, body: second }, true, [second], seed]);
    const concurrent = randomUUID();
    const replies = await Promise.all(Array.from({ length: 10 }, () => post(concurrent)));
    const winner = { id: replies[0].body?.id, requestId: concurrent, sku };
    check('AC-5', [replies.map(r => r.status).sort(), replies.map(r => r.body), await rows(concurrent)],
      [[...Array(9).fill(200), 201], Array(10).fill(winner), [winner]]);
    console.log(JSON.stringify({ passed, original }));
  }
} catch (error) {
  if (error !== failedCheck) throw error;
} finally {
  await db.end();
}
