import pg from 'pg';

const db = new pg.Client({ connectionString: process.env.DATABASE_URL });
await db.connect();
try {
  if (process.argv[2] === 'migrate') {
    await db.query(`
      CREATE TABLE IF NOT EXISTS orders (
        id serial PRIMARY KEY,
        request_id text NOT NULL,
        sku text NOT NULL
      )
    `);
  } else if (process.argv[2] === 'seed') {
    await db.query("INSERT INTO orders (request_id, sku) VALUES ('seed', 'SEED-ITEM')");
  } else {
    throw new Error('Expected migrate or seed');
  }
} finally {
  await db.end();
}
