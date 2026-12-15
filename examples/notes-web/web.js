import { createServer } from 'node:http';

const backend = process.env.WORK4ME_BACKEND_URL;
const form = `<!doctype html><html lang="en"><meta charset="utf-8"><title>Notes</title>
<main><h1>Notes</h1><form method="post" action="/notes">
<label>New note <input name="text" required maxlength="1000"></label>
<button>Save note</button></form>`;

function escapeText(text) {
  return text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
}

createServer(async (req, res) => {
  function send(status, body = '') {
    res.writeHead(status, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end(body);
  }
  try {
    if (req.method === 'GET' && req.url === '/health') return send(204);
    if (req.method === 'GET' && req.url === '/') return send(200, form + '</main></html>');
    if (req.method === 'POST' && req.url === '/notes') {
      let raw = '';
      req.setEncoding('utf8');
      for await (const chunk of req) {
        raw += chunk;
        if (raw.length > 16384) return send(413);
      }
      const text = new URLSearchParams(raw).get('text');
      const created = await fetch(backend + '/notes', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text }), signal: AbortSignal.timeout(3000)
      });
      if (created.status !== 201) return send(created.status === 400 ? 400 : 502);
      const { id } = await created.json();
      if (!Number.isSafeInteger(id)) return send(502);
      res.writeHead(303, { Location: '/notes/' + id });
      return res.end();
    }
    if (req.method === 'GET' && /^\/notes\/[0-9]+$/.test(req.url)) {
      const note = await fetch(backend + req.url, { signal: AbortSignal.timeout(3000) });
      if (!note.ok) return send(note.status === 404 ? 404 : 502);
      const { text } = await note.json();
      return send(200, form + '<article>' + escapeText(text) + '</article></main></html>');
    }
    send(404);
  } catch {
    send(502);
  }
}).listen(Number(process.env.PORT), '0.0.0.0');
