import assert from 'node:assert/strict';
import test from 'node:test';
import { validText } from './note.js';

test('accepts bounded text only', () => {
  assert.equal(validText({ text: 'hello' }), true);
  assert.equal(validText({ text: '' }), false);
  assert.equal(validText({ text: 'x'.repeat(1001) }), false);
  assert.equal(validText(null), false);
});
