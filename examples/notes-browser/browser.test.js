import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import test from 'node:test';
import { chromium } from 'playwright-core';

test('a saved note survives a browser reload', async () => {
  const browser = await chromium.launch({ headless: true, executablePath: process.env.WORK4ME_CHROMIUM_EXECUTABLE });
  const events = [];
  let stage = 'open';
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    page.on('response', response => {
      events.push(response.status());
      if (events.length > 12) events.shift();
    });
    const home = await page.goto(process.env.BASE_URL);
    assert.equal(home.status(), 200);
    const value = 'Note <' + randomUUID() + '> & more';
    stage = 'fill';
    const field = page.getByRole('textbox', { name: 'New note' });
    const save = page.getByRole('button', { name: 'Save note' });
    assert.equal(await field.count(), 1, 'the input must be labelled');
    assert.equal(await save.count(), 1, 'the save button must be available');
    await field.fill(value);
    stage = 'save';
    const [response] = await Promise.all([
      page.waitForResponse(r => r.request().method() === 'POST'),
      save.click()
    ]);
    assert.equal(response.status(), 303, 'the backend must accept the new note');
    await page.waitForURL(/\/notes\/[0-9]+$/);
    const article = page.getByRole('article');
    assert.equal(await article.count(), 1);
    assert.equal(await article.innerText(), value);
    stage = 'reload';
    const reloaded = await page.reload();
    assert.equal(reloaded.status(), 200);
    assert.equal(await article.count(), 1);
    assert.equal(await article.innerText(), value);
  } catch (error) {
    // Never include URLs, request bodies, cookies or the rendered page in the trace.
    console.log('Browser trace:', JSON.stringify({ stage, statuses: events }));
    throw error;
  } finally {
    await browser.close();
  }
});
