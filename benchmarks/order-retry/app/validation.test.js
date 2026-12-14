import assert from 'node:assert/strict';
import test from 'node:test';
import { validOrder } from './validation.js';

test('requires a nonblank request ID and SKU', () => {
  assert.ok(validOrder({ requestId: 'first', sku: 'BLUE-MUG' }));
  for (const body of [null, {}, { requestId: 3, sku: 'X' }, { requestId: '1', sku: ' ' }]) {
    assert.equal(validOrder(body), false);
  }
});
