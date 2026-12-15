import assert from 'node:assert/strict';
import test from 'node:test';

const base = process.env.BASE_URL;
function send(method, path, body) {
  return fetch(base + path, {
    method, headers: { 'Content-Type': 'application/json' }, body: body && JSON.stringify(body)
  });
}

test('updates a note and returns the latest text on a later read', async () => {
  const created = await send('POST', '/notes', { text: 'first' });
  assert.equal(created.status, 201);
  const { id } = await created.json();
  assert.equal((await send('PUT', `/notes/${id}`, { text: 'second' })).status, 200);
  const read = await send('GET', `/notes/${id}`);
  assert.equal(read.status, 200);
  assert.equal((await read.json()).text, 'second');
});

test('a missing note returns 404', async () => {
  assert.equal((await send('GET', '/notes/999999')).status, 404);
  assert.equal((await send('PUT', '/notes/999999', { text: 'x' })).status, 404);
});
