'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');

test('the default page describes the turtle image and serves it as PNG', async () => {
  const page = await fetch(process.env.BASE_URL + '/index.html');
  assert.equal(page.status, 200);
  const html = await page.text();
  const image = html.match(/<img\b[^>]*\bsrc=["']\.\/img\/turtle\.png["'][^>]*>/i);
  assert.ok(image, 'the default page must retain its turtle illustration');
  assert.match(image[0], /\salt=["'][^"']*\bturtle\b[^"']*["']/i);
  const png = await fetch(process.env.BASE_URL + '/img/turtle.png');
  assert.equal(png.status, 200);
  assert.equal(png.headers.get('content-type'), 'image/png');
});
