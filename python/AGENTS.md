# Bursar Python SDK

Python 3.12–3.15, Pydantic v2, and optional PostgreSQL support through `bursar[postgres]`. Run commands from `python/`.

## Entry points

- `src/bursar/__init__.py` defines public exports. `src/bursar/bursar.py` composes the tenant-bound facade with credits, catalog, accounts, and optional billing and commerce.
- `src/bursar/__main__.py` owns the CLI used by all three SDKs. `src/bursar/sql/` contains the shared migration baseline and PostgreSQL functions.
- `src/bursar/config/types.py` defines the Pydantic models behind the published JSON Schema. Regenerate dependent artifacts when changing the schema.
- `src/bursar/engine.py` prices `UsageMetrics`. The parser and evaluator in `src/bursar/expr/` implement the pricing language. Use `decimal.Decimal` for monetary calculations and preserve six-place half-up rounding.

## Credit operations

`src/bursar/credits/service.py` owns metered deductions and the lease lifecycle. Consult `src/bursar/credits/service_types.py` for `credits_options` and method inputs. `PostgresStore` and its repositories under `src/bursar/credits/postgres/` delegate atomic operations to SQL.

Use `credits.deduct` for measured usage and `credits.run_billed` or `credits.run_billed_async` for uncertain costs. Release unused holds on work failure. After work succeeds, retry only settlement with the same operation key and final usage.

## Checks

Run `uv sync --locked`, `uv run ruff check src/ tests/ scripts/`, `uv run ruff format --check src/ tests/ scripts/` and `uv run pyright src/`. Run `uv run pytest` for the full suite. Real PostgreSQL tests use testcontainers by default. An external `DATABASE_URL` requires `BURSAR_ALLOW_DATABASE_RESET=1` and a disposable database. See `tests/conftest.py`.

Keep pricing and accounting behavior consistent with TypeScript. The standalone
Go SDK is incompatible with the current shared schema and is outside this
rewrite. Use `../tests/parity/` for applicable shared cases.
