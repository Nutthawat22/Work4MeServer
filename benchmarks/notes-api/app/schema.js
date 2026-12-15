import pg from 'pg';

const db = new pg.Client({ connectionString: process.env.DATABASE_URL });
await db.connect();
try {
  await db.query('CREATE TABLE notes (id serial PRIMARY KEY, text text NOT NULL)');
} finally {
  await db.end();
}
