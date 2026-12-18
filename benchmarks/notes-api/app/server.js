import { createServer } from 'node:http';
import pg from 'pg';
import { validText } from './note.js';

const db = new pg.Pool({ connectionString: process.env.DATABASE_URL });

async function readJson(req) {
  let raw = '';
  for await (const chunk of req) {
    raw += chunk;
    if (raw.length > 4096) throw new SyntaxError('too large');
  }
  return JSON.parse(raw);
}

createServer(async (req, res) => {
  function send(status, body) {
    res.writeHead(status, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(body));
  }

  try {
    if (req.method === 'GET' && req.url === '/readyz') {
      await db.query('SELECT 1');
      return send(200, { ok: true });
    }
    if (req.method === 'POST' && req.url === '/notes') {
      const body = await readJson(req);
      if (!validText(body)) return send(400, {});
      const { rows } = await db.query('INSERT INTO notes (text) VALUES ($1) RETURNING id, text', [body.text]);
      return send(201, rows[0]);
    }
    const match = /^\/notes\/([0-9]{1,9})$/.exec(req.url);
    if (!match) return send(404, {});
    if (req.method === 'GET') {
      const { rows } = await db.query('SELECT id, text FROM notes WHERE id = $1', [match[1]]);
      return rows.length ? send(200, rows[0]) : send(404, {});
    }
    if (req.method === 'PUT') {
      const body = await readJson(req);
      if (!validText(body)) return send(400, {});
      const { rows } = await db.query('SELECT id FROM notes WHERE id = $1', [match[1]]);
      return rows.length ? send(200, { id: rows[0].id, text: body.text }) : send(404, {});
    }
    send(405, {});
  } catch (error) {
    if (error instanceof SyntaxError) return send(400, {});
    console.error(error.message);
    send(500, {});
  }
}).listen(Number(process.env.PORT), '0.0.0.0');
