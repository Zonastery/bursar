# Bursar JavaScript SDK

`@zonastery/bursar` is a strict TypeScript SDK published as ESM for Node.js 22+. Use the Bun version pinned in `package.json` for installation and scripts.

## Entry points

- `src/index.ts` exposes the public API. `src/bursar.ts` composes the tenant-bound facade with credits, catalog, accounts, and optional billing and commerce.
- `src/node.ts` exposes `loadConfigFile` and server runtime utilities. Keep `src/browser.ts` free of server dependencies. Check subpath exports in `package.json`.
- `src/config.ts` validates input against the generated schema. Update the Python config models and regenerate shared artifacts when changing the schema.
- `src/engine.ts` prices `UsageMetrics`. Use `decimal.js` or decimal strings for credit inputs. Never use native numbers for credit amounts. Decimal objects compare by reference in sets and maps, so key them by canonical value.

## Credit operations

`src/credits/service.ts` owns metered deductions. `src/credits/lease-workflow.ts` handles reservation, renewal, settlement and release. Consult `src/credits/service-types.ts` for the current `creditsOptions` and method inputs. `PostgresStore` delegates atomic operations to the shared SQL functions in `../python/src/bursar/sql/`.

Use `credits.deduct` for measured usage and `credits.runBilled` for uncertain costs. Release unused holds on work failure. After work succeeds, retry only settlement with the same operation key and final usage.

## Checks

Run `bun ci`, `bun run typecheck`, `bun run lint` and `bun run test:unit` here. `bun run test` includes real PostgreSQL tests through testcontainers. An external `DATABASE_URL` requires `BURSAR_ALLOW_DATABASE_RESET=1` and a disposable database. See `tests/global-setup.ts`.

Keep pricing, six-place half-up rounding, and accounting behavior consistent with Python. The standalone Go SDK is incompatible with the current shared schema and is outside this rewrite. Use `../tests/parity/` for applicable shared cases. Concurrent requests can overlap at the database. Assert committed outcomes independently of completion order.
