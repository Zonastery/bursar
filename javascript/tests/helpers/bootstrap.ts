/** Shared migration utilities for integration tests against PostgreSQL. */
import { readdirSync, readFileSync } from "fs";
import { join, dirname } from "path";
import { fileURLToPath } from "url";
import { createHash } from "crypto";
import pg from "pg";

const __dirname = dirname(fileURLToPath(import.meta.url));
const SQL_DIR = join(__dirname, "../../../python/src/bursar/sql");
const RESET_SQL = readFileSync(join(__dirname, "../../../tests/postgres/reset_bursar.sql"), "utf8");
export const TEST_TENANT_ID = "00000000-0000-0000-0000-000000000001";

export function validateMigrationFiles(files: string[]): string[] {
  const sorted = [...files].sort();
  if (sorted.length === 0) throw new Error("Bursar package contains no SQL migrations");
  for (const [index, file] of sorted.entries()) {
    const expectedPrefix = String(index + 1).padStart(3, "0");
    const match = /^(\d{3})_[a-z0-9]+(?:_[a-z0-9]+)*\.sql$/.exec(file);
    if (match?.[1] !== expectedPrefix) {
      throw new Error(
        `migration files must be contiguous NNN_name.sql entries; expected ${expectedPrefix}, found ${file}`,
      );
    }
  }
  return sorted;
}

function migrationFiles(): string[] {
  return validateMigrationFiles(readdirSync(SQL_DIR).filter((file) => file.endsWith(".sql")));
}

export async function applyMigrations(pool: pg.Pool): Promise<void> {
  const client = await pool.connect();
  try {
    await client.query("BEGIN");
    await client.query("SET LOCAL search_path TO pg_catalog, pg_temp");
    await client.query("SELECT set_config('lock_timeout', '30000ms', true)");
    await client.query("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", [
      "bursar:migrations",
    ]);
    const files = migrationFiles();
    const schema = await client.query<{ trusted: boolean }>(
      readFileSync(join(SQL_DIR, "runner", "inspect_ledger.sql"), "utf8"),
    );
    const applied = new Map<string, string>();
    if (schema.rows.length > 0) {
      if (!schema.rows[0]?.trusted) {
        throw new Error(
          "existing bursar schema requires a private migration ledger owned by the migrator",
        );
      }
      const ledger = await client.query<{ version: string; checksum: string }>(
        'SELECT version, checksum FROM ONLY bursar.schema_migrations ORDER BY version COLLATE "C"',
      );
      if (
        ledger.rows.length === 0 ||
        ledger.rows.some(({ version }, index) => version !== files[index])
      ) {
        throw new Error(
          "migration ledger must contain a nonempty contiguous prefix starting at 001",
        );
      }
      for (const { version, checksum } of ledger.rows) applied.set(version, checksum);
    }

    for (const file of files) {
      const sql = readFileSync(join(SQL_DIR, file), "utf8");
      const checksum = createHash("sha256").update(sql).digest("hex");
      if (applied.has(file)) {
        if (applied.get(file) !== checksum) {
          throw new Error(`migration checksum mismatch for ${file}`);
        }
        continue;
      }
      await client.query(sql);
      await client.query(
        "INSERT INTO bursar.schema_migrations(version, checksum) VALUES ($1, $2)",
        [file, checksum],
      );
    }
    await client.query("SELECT bursar.create_tenant($1::uuid, $2::text, $3::text, 'test')", [
      TEST_TENANT_ID,
      "bursar-tests",
      "Bursar tests",
    ]);
    await client.query("COMMIT");
  } catch (error) {
    await client.query("ROLLBACK").catch(() => {});
    throw error;
  } finally {
    client.release();
  }
}

/** Reset all Bursar data and provision the canonical test tenant. */
export async function truncateBursarTables(pool: pg.Pool): Promise<void> {
  const books = await pool.query(`
    SELECT account.id, COALESCE(sum(lot.granted - lot.consumed), 0) AS lots,
           GREATEST(account.balance, 0) AS balance
    FROM bursar.credit_accounts AS account
    LEFT JOIN bursar.credit_lots AS lot
      ON lot.tenant_id = account.tenant_id AND lot.account_id = account.id
    GROUP BY account.tenant_id, account.id, account.balance
    HAVING COALESCE(sum(lot.granted - lot.consumed), 0) <> GREATEST(account.balance, 0)
    ORDER BY account.id LIMIT 1
  `);
  if (books.rows.length)
    throw new Error(`Credit books do not balance: ${JSON.stringify(books.rows[0])}`);
  await pool.query(RESET_SQL);
  await pool.query("SELECT bursar.create_tenant($1::uuid, $2::text, $3::text, 'test')", [
    TEST_TENANT_ID,
    "bursar-tests",
    "Bursar tests",
  ]);
}
