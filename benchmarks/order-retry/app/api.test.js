import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import test from 'node:test';

const base = process.env.BASE_URL;
function post(body) {
  return fetch(base + '/orders', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
  });
}

test('API is ready and validates orders', async () => {
  assert.equal((await fetch(base + '/health')).status, 200);
  assert.equal((await post({ sku: 'BOOK' })).status, 400);
});

test('creates a new order', async () => {
  const body = { requestId: randomUUID(), sku: 'BOOK' };
  const response = await post(body);
  assert.equal(response.status, 201);
  const order = await response.json();
  assert.ok(Number.isInteger(order.id));
  assert.deepEqual(order, { ...body, id: order.id });
});
