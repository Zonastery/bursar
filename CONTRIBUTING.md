# Contributing

bursar is a **monorepo** with three SDKs that must stay
behaviorally in sync:

- `python/` — the `bursar` package on PyPI (Pydantic models, `ast`-based safe
  expression engine, PostgreSQL-backed store).
- `javascript/` — the `@zonastery/bursar` package on npm (TypeScript mirror using
  `decimal.js`).
- `golang/` — the `github.com/Zonastery/bursar/golang/v3` Go package (Go mirror
  using `shopspring/decimal`).
- `tests/parity/expression_cases.json` (repo root) — a shared fixture loaded by
  **all** SDK test suites so a cross-SDK divergence fails CI.
- `docs/` — the Docusaurus + Sphinx/TypeDoc documentation site.

The SQL migrations bundled in `python/src/bursar/sql/*.sql` are the single source
of truth for the database schema; the JS integration tests apply the same files.

After the greenfield baseline is released, migrations are immutable. Append the next numbered SQL file for every schema or function change. The baseline checksum test protects the ordered names and contents of the released files. Do not update it for subsequent migrations.

## Development Setup

### Python (`python/`)

```bash
git clone https://github.com/Zonastery/bursar.git
cd bursar/python
uv sync --locked              # includes the default dev group and test tools
```

### JavaScript (`javascript/`)

```bash
cd bursar/javascript
bun ci                        # Bun 1.4.5; installs the committed bun.lock
```

The published SDK remains ESM for Node.js 22 or newer. Bun manages development
dependencies and scripts; consumers do not need Bun.

### Go (`golang/`)

```bash
cd golang
go mod download
go test ./...
```

The Go SDK requires Go 1.27.4 or newer. It is a versioned source module; use
`github.com/Zonastery/bursar/golang/v3` from applications. It deliberately provides no
CLI or schema migration command: use the Python `bursar` CLI for the shared SQL
baseline and tenant administration.

The optional Google ADK adapter is a separate module at
`golang/integrations/googleadk`. Both modules require Go 1.27.4 or newer;
the separate module keeps ADK dependencies optional.

## Running Tests

### Python

```bash
cd python
uv run pytest                 # full suite
uv run pytest -q              # quiet
```

Store/manager/SQL **integration tests run against real PostgreSQL with
pg_partman 5 and pg_jsonschema 0.3**. They read the connection string from
`DATABASE_URL` or start a disposable PostgreSQL 17 testcontainer when Docker
is available. Without either, local database tests skip with a visible reason;
CI fails closed if the database cannot start. PostgreSQL 18 is not yet supported:
its generated NOT NULL constraints are rejected by the immutable bootstrap
migration. To run all three SDK suites against
the repository's test image, run this from the repository root:

```bash
gmake test-integration
```

The fixtures apply `python/src/bursar/sql/*.sql` themselves; no preloaded Bursar
schema is needed. CI runs this matrix on Python 3.12 through 3.15.
Supplying `DATABASE_URL` requires `BURSAR_ALLOW_DATABASE_RESET=1` because the
harness truncates every Bursar-owned table between tests. Set it only for a
disposable test database; `gmake test-integration` handles this automatically
for its isolated container.

### JavaScript

```bash
cd javascript
bun run test                  # full suite; requires disposable PostgreSQL
bun run test:unit             # explicitly excludes database integration suites
BURSAR_ALLOW_DATABASE_RESET=1 \
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/bursar bun run test
                              # use an explicitly disposable database
bun run typecheck             # typecheck
```

### Go

```bash
cd golang
go test -race ./...
go vet ./...
go run honnef.co/go/tools/cmd/staticcheck@v0.8.2 ./...

cd integrations/googleadk
go mod tidy
go test -race ./...
go vet ./...
go run honnef.co/go/tools/cmd/staticcheck@v0.8.2 ./...
```

The required coverage checks use the maintained, pinned `go-test-coverage`
tool and enforce at least 90% for every package and for each Go module overall.
From the repository root, run:

```bash
gmake test-go-coverage       # requires the bootstrapped PostgreSQL test database
gmake test-go-adk-coverage   # optional Google ADK module
```

`gmake test-integration` provisions both test tenants and runs both coverage
checks automatically. Coverage profiles are written below the ignored
`coverage/` directories and uploaded by CI for inspection.

## Code Style

### Python

- **Formatter / linter**: ruff (120-char line width, double quotes; rulesets
  E, F, I, N, W, UP, B, ASYNC, RUF100, SIM, RET, C901).
- **Type checker**: pyright (standard mode).

```bash
cd python
uv run ruff format src/ tests/ scripts/
uv run ruff check --fix src/ tests/ scripts/
uv run pyright src/
```

### JavaScript

- **Formatter**: Oxfmt.
- **Linter**: Oxlint with the repository rules, plus Knip for unused code.

```bash
cd javascript
bun run format:fix
bun run lint
bun run typecheck
```

### Go

- **Formatter**: `gofmt`.
- **Static analysis**: `go vet` + the pinned Staticcheck tool dependency.

```bash
cd golang
gofmt -w $(rg --files -g '*.go')
go vet ./...
go run honnef.co/go/tools/cmd/staticcheck@v0.8.2 ./...
```

### Git hooks (lefthook)

`lefthook.yml` (repo root) wires all SDKs:

- **pre-commit** — check-only `ruff`, Oxfmt, Oxlint, `gofmt`, and SQLFluff runs on
  staged files, plus trailing-whitespace and merge-conflict-marker checks.
  Failed checks print the corresponding fix command so changes stay explicit
  and reviewable before they are re-staged.
- **pre-push** (parallel) — `pyright` + `pytest` for Python,
  `tsc --noEmit` + `vitest run` + `knip` for JavaScript, and
  `go vet` + Staticcheck + `go test -race` for Go. SQL changes also regenerate
  the ERD. Set `BURSAR_ERD_DATABASE_URL` to a disposable database migrated
  from your branch before pushing those changes.

Hooks are convenience only and are bypassable (`--no-verify`); **CI is the
authoritative gate.** Install them with `lefthook install`.

## Pull Request Process

1. Branch from `main`.
2. Make changes with descriptive commits (conventional-changelog style).
3. **Keep all SDKs in sync.** Any behavior change to one SDK must be
   mirrored in the others, and any new/changed expression or pricing behavior
   must have a matching case in `tests/parity/expression_cases.json` that passes
   in every SDK. Do not introduce a divergence.
4. Ensure all tests pass and there are no new type errors.
5. Open a PR against `main`.
6. Wait for `parity-gate` on the PR or merge queue entry. CI selects checks
   from all changed paths. Ordinary documentation skips SDK tests, while shared
   fixtures, SQL, dependencies, and workflow changes can select broader checks.
   Unknown paths fall back to the full suite. Pushes and merge queues use the
   complete event diff. Manual runs and release tags run the full suite. Every
   selected check must pass. A successful `main` run deploys the site when the
   docs job ran.

   Run `python3 .github/ci/test_plan.py` to test the selection and gate logic.
   SDK integration checks cover Python 3.12–3.15 and Node 22/24/26 against
   PostgreSQL 16/17 with pg_partman and pg_jsonschema. Go checks use the race
   detector and enforce coverage thresholds. Package smoke exercises built
   artifacts across all three SDKs against shared PostgreSQL receipts.

## Adding Storage Backends (Python)

Implement the `CreditStore` ABC in `python/src/bursar/credits/`:

- All abstract methods declared in
  `python/src/bursar/credits/store.py` must be implemented (balance/credit ops,
  the atomic `deduct_with_allowance`, the
  `create_lease`/`settle_lease`/`release_lease`/`renew_lease` lease lifecycle,
  pricing/version management, plans, allowance/quota checks, refunds, expiry
  sweep, analytics, ledger/usage listing, and teams).
- Return the typed Pydantic models from `python/src/bursar/credits/types/`.
- Mirror the implementation in `javascript/src/credits/` against the
  `CreditStore` interface in `javascript/src/credits/store.ts`.
- Add unit tests and, for DB-backed stores, integration tests (see
  `python/tests/test_store_integration.py` and
  `javascript/tests/store-integration.test.ts`).

## Releasing

Releases are tag-triggered. The Python and npm packages are published from the
same tag via **OIDC trusted publishing** (no long-lived tokens); the Go module
is distributed directly from an immutable nested-module tag:

```bash
# tag and push (version must match python/pyproject.toml and javascript/package.json)
git tag v3.0.0
git push origin v3.0.0
```

Tag a commit already merged into `main`. After the full CI gate, preflight
verifies the tag, SDK versions, package identities, digests and existing registry
versions. The following jobs use the `release` GitHub environment in order.

- `release-go-tag` — creates or verifies the core and optional Google ADK Go
module tags when the Go SDK is included in the release.
- `release-pypi` — publishes the source distribution and the wheel built from it, retained and checksum-verified after package smoke, to PyPI via OIDC.
- `release-npm` — publishes the exact npm tarball built and exercised by package smoke, via npm OIDC with provenance.
- `release-github` — publishes the GitHub Release after both registries succeed.

The Go SDK lives in `golang/` as the nested module
`github.com/Zonastery/bursar/golang/v3`. During the Go v4 follow-up, Python and
JavaScript v4 releases leave Go at v3.1.7 and do not create Go module tags.
For releases that include Go, preflight checks its semantic import suffix and
adapter dependency against the shared release version. After preflight,
`release-go-tag` creates the corresponding core and adapter tags at the root
tag's exact commit. A rerun accepts an existing nested tag only when it
resolves to that same commit; a conflicting tag fails the release. Maintainers
create and push only the shared root tag—the workflow owns both nested tags. No
separate Go registry or release CLI is needed.

After a registry outage, use **Re-run failed jobs** on the original tag run to
reuse the tested artifacts. You can also dispatch
`gh workflow run ci.yml --ref vX.Y.Z`, replacing `vX.Y.Z` with the release
tag. A tag dispatch runs the workflow revision stored at that tag, so older
tags may have different recovery behavior. All checks and publishing use that
tag revision. Protect release tags against mutation. The `release` environment can
require approval before publishing begins. Tag (release) runs are
explicitly **not** cancellable in the workflow concurrency config so a publish
cannot be killed mid-flight.

### One-time maintainer setup

- **Branch ruleset** — require pull requests and the GitHub Actions
  `parity-gate` status check on `main` to enforce the gate before merging.
- **Release tags** — restrict creation of `v*` to release maintainers and
  protect the root and both nested Go tag patterns against updates and deletion.
- **PyPI trusted publisher** (<https://pypi.org/manage/account/publishing/>):

  | Field              | Value              |
  | ------------------ | ------------------ |
  | PyPI Project       | `bursar`           |
  | Owner / Repository | `Zonastery/bursar` |
  | Workflow name      | `ci.yml`           |
  | Environment        | `release`          |

- **npm trusted publisher**: configure the package's "Trusted publisher" on
  npmjs.com to point at this repo's `ci.yml` workflow / `release` environment.
- **GitHub environment**: create a `release` environment (Settings →
  Environments) and, ideally, add required reviewers and restrict it to tag
  refs.
- **Go tag permission**: keep Actions' `contents: write` permission enabled and,
  if repository rules protect tags, allow `ci.yml` to create `golang/v*` and
  `golang/integrations/googleadk/v*`. The release job fails closed if it cannot
  create or verify both nested tags.
