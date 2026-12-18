import assert from 'node:assert/strict';
import test from 'node:test';

const base = process.env.BASE_URL;

test('save a note through the web application and read it again', async () => {
  const page = await fetch(base);
  assert.equal(page.status, 200);
  assert.match(await page.text(), /<form method="post" action="\/notes">/);
  const created = await fetch(base + '/notes', {
    method: 'POST', body: new URLSearchParams({ text: 'Read <this> & save' }), redirect: 'manual'
  });
  assert.equal(created.status, 303);
  const path = created.headers.get('location');
  assert.match(path, /^\/notes\/[0-9]+$/);
  for (let i = 0; i < 2; i++) {
    const read = await fetch(base + path);
    assert.equal(read.status, 200);
    assert.match(await read.text(), /<article>Read &lt;this&gt; &amp; save<\/article>/);
  }
});
