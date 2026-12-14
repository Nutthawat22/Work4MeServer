import { createServer } from 'node:http';
import pg from 'pg';
import { validOrder } from './validation.js';

const db = new pg.Pool({ connectionString: process.env.DATABASE_URL });

createServer(async (req, res) => {
  function send(status, body) {
    res.writeHead(status, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(body));
  }

  try {
    if (req.method === 'GET' && req.url === '/health') {
      await db.query('SELECT 1');
      return send(200, { ok: true });
    }
    if (req.method !== 'POST' || req.url !== '/orders') return send(404, {});
    let raw = '';
    for await (const chunk of req) {
      raw += chunk;
      if (raw.length > 4096) return send(413, {});
    }
    const body = JSON.parse(raw);
    if (!validOrder(body)) return send(400, {});
    const { requestId, sku } = body;
    const result = await db.query(
      'INSERT INTO orders (request_id, sku) VALUES ($1, $2) RETURNING id',
      [requestId, sku]
    );
    send(201, { id: result.rows[0].id, requestId, sku });
  } catch (error) {
    if (error instanceof SyntaxError) return send(400, {});
    console.error(error.message);
    send(500, {});
  }
}).listen(3000, '0.0.0.0');
