# Changelog

Notable user-facing changes to Bursar are recorded here. Future release tags
also publish generated notes on the [GitHub Releases](https://github.com/Zonastery/bursar/releases)
page after the Python and TypeScript packages are published successfully.

## [Unreleased]

See the [comparison with 3.1.3](https://github.com/Zonastery/bursar/compare/v3.1.3...HEAD).

### Changed

- Validate checkout offers against the selected provider product from the checkout intent's pinned catalog revision.
- Remove the obsolete standalone web service from this package.
- Establish a consolidated greenfield database baseline with append-only migrations after release.
- Preserve active plan windows across payment-provider handoffs and prevent old subscription events from reclaiming access.
- Support an optional minimum monetary hold alongside usage estimates in all SDKs and Google ADK integrations. Actual settlement uses observed usage and provider receipts.
- Report settled lease receipt amounts consistently and expose usage reversals. Invoice totals retain the provider-supplied or recorded gross amount.

### Fixed

- Defer Dodo subscription receipts until their lifecycle event is recorded, preserving subscription conflict checks, billing dates, and activation hooks.
- Include tax in synthetic paid and due subscription invoice totals across all SDKs.

### Database rollout

- New installations require a fresh schema for this consolidated baseline. Existing databases from prior versions cannot apply these files in place and need a separate migration plan.

## [3.1.3] - 2026-12-13

### Changed

- Tightened the PostgreSQL schema and split Go configuration and database
  operations into focused modules.
- Refreshed SDK guides, runnable examples, and the Bursar skill.

### Fixed

- Kept usage receipts stable across replay, released expired reservations at
  admission, and drained in-flight outbox work during shutdown.
- Corrected auto-recharge retries and rejected ambiguous subscription changes.

### Database rollout

- This release revises the bundled baseline migration files and their
  checksums. Existing Bursar databases, including those provisioned with 3.1.1,
  need a separate migration plan before deployment; do not reapply the revised
  baseline to an existing schema.

## [3.1.1] - 2026-12-12

### Changed

- Simplified credit transactions, billing row validation, pricing configuration,
  and Stripe and Dodo event handling across the Python, TypeScript, and Go SDKs.

### Fixed

- Preserved distinct amounts due and paid when the TypeScript SDK writes invoices.

## [3.1.0] - 2026-12-12

### Changed

- The Python, TypeScript, and Go SDKs group accounts, catalog, credits, billing,
  and commerce under the `Bursar` facade. Update callers that use the previous
  facade methods.
- Simplified the PostgreSQL schema and tenant access rules. The SDKs read
  tenant data directly where grants allow and use atomic database operations
  for usage charging, grants, refunds, leases, and outbox claims.

### Database rollout

- Install the revised migration baseline on a fresh database and deploy the
  matching SDK versions together. Existing installations need a separate
  upgrade plan.

## [3.0.0] - 2026-12-11

### Changed

- The Go SDK and Google ADK adapter use the `/v3` import paths. Update both
  imports and module requirements when upgrading.
- Consolidated the PostgreSQL ledger and billing migrations and added a
  migration runner that verifies the applied sequence and checksums before
  applying remaining files in a transaction.
- CI now verifies the documentation, web service, CLI image, and packaged SDKs
  before publishing the release.

### Database rollout

- This release installs a revised PostgreSQL baseline. Existing Bursar
  installations need a separate migration plan before deploying 3.0.0.

## [2.2.0] - 2026-12-04

### Changed

- Reject duplicate pricing definitions and invalid rollout fields. Usage
  operations must match the operation specified for a reservation or
  affordability check.
- Publish the exact npm tarball and Python wheel exercised by package smoke,
  together with the source distribution from which the wheel was built. Release
  recovery runs the checks against the original tag.
- Priced personal and team receipt metadata uses canonical decimal text for measures, fixed
  six-place totals, and retains boolean dimension types. String dimensions remain
  distinct from numeric dimensions.

### Fixed

- Preserve free team receipts and reserved credit buckets, correct ledger
  pagination, and retain decimal precision when reading monetary values.
- Reject stale priced writes in the JavaScript, Python, and Go SDKs and reprice once where
  possible. This covers immediate deductions, metric reservations, usage
  recording, and team operations.

### Database rollout

- Baseline SQL migrations have changed, including their checksums. Use a fresh
  Bursar schema or plan a separate upgrade for existing installations. Do not
  reapply the revised baseline to an existing schema.

## [2.1.1] - 2026-11-28

### Fixed

- Use the winning checkout's catalog revision and billed account for payment
  settlement, including when the original offer has been retired.
- Preserve auto-recharge enrollments across catalog updates and use the same
  active limits for status and charging.
- Report YAML validation errors for the right offer and infer a single rate
  card for both omitted and null values.

### Changed

- Filter storefront offers by provider environment, availability dates, and
  trusted region.
- Publish the verified npm tarball and support resuming npm publication from
  the original release tag after a partial publish.

### Database rollout

- This release updates the original PostgreSQL migrations for a fresh Bursar
  schema. Existing installations with earlier migration checksums need a
  separate upgrade plan.

## [2.1.0] - 2026-11-27

### Added

- Added a unified version 1 pricing configuration model with consistent
  authoring and validation across the Python, JavaScript, and Go SDKs.
- Added guarded usage-storage cutover and bounded storage maintenance paths.

### Changed

- Simplified catalog and storage contracts across SDKs and updated the original
  PostgreSQL migrations in place.
- Aligned provider adapters and maintenance jobs with the canonical catalog
  and tenant-scoped database contracts.

### Fixed

- Hardened cross-SDK catalog round trips, provider checkout handling, and
  maintenance behavior.

## [2.0.6] - 2026-11-17

### Changed

- Synchronized Python, JavaScript, telemetry, and Google ADK Go dependency
  versions for this patch release. No public API changes.

## [2.0.5] - 2026-11-16

### Added

- Added the Bursar web service foundation, a Go HTTP service for hosted
  deployments.

### Changed

- Upgraded the Python SDK dependency and development-dependency sets to their
  latest stable releases, including Stripe 17 and Google ADK 2.14. The optional
  Stripe extra now requires `stripe>=16,<18` for Checkout
  `allowed_payment_method_types`, and the Google ADK extra supports
  `google-adk>=2.7,<2.15`.
- Upgraded the JavaScript and Go SDK dependency sets and pinned the Bun
  toolchain to 1.4.0.

### Fixed

- Restored the repository CI gates so generated pricing schemas, generated
  TypeScript declarations, and lint tooling are verified on every change.
- Regenerated the JavaScript pricing configuration types so they match the
  shared JSON Schema exactly.

## [2.0.4] - 2026-08-21

### Added

- Added the Go Google ADK integration module and expanded Go API and integration
  documentation.
- Added cross-SDK contract, package-smoke, and production-confidence coverage
  for billing, commerce, storage, auto-recharge, entitlements, and financial
  invariants.

### Changed

- Expanded and aligned the JavaScript, Python, and Go billing, commerce,
  provider, storage, and PostgreSQL lifecycle contracts.
- Standardized the JavaScript SDK quality toolchain on Oxlint and Oxfmt and
  expanded the CI matrix across supported Node, Python, PostgreSQL, and Go
  versions.

### Fixed

- Hardened billing event processing, subscription entitlement reconciliation,
  provider error handling, storage maintenance, and PostgreSQL state boundaries.
- Added release and parity gates that validate SDK versions, package artifacts,
  and cross-SDK behavior before publishing.

## [2.0.3] - 2026-08-15

### Added

- Added the Go SDK and cross-SDK contract parity and package smoke coverage.
- Added OpenTelemetry instrumentation plus storage diagnostics, maintenance,
  and recovery APIs to the Python and TypeScript SDKs.

### Changed

- Expanded billing, commerce, provider, storage, and persistence contracts
  across the supported SDKs.

### Fixed

- Hardened storage runtime maintenance, partition permissions, provider event
  mapping, and PostgreSQL integration contracts.

## [2.0.2] - 2026-08-10

### Added

- Stabilized the application-facing `Bursar` facade and explicit credit,
  billing, catalog, account, and commerce capability contracts across the
  Python and TypeScript SDKs.
- Added caller-stable idempotency helpers, exact decimal credit inputs, and
  explicit provider-environment types for replay-safe financial operations.
- Added AI SaaS onboarding guides, package smoke examples, agent-readable
  documentation, and improved repository discovery metadata.

### Changed

- Centralized configuration loading and aligned the Python and TypeScript
  configuration, pricing, commerce, provider, storage, and persistence
  contracts.
- Made six-decimal, half-up credit accounting an SDK invariant instead of a
  configurable catalog field.
- Consolidated the PostgreSQL baseline and clarified tenant, catalog, billing,
  and storage lifecycle responsibilities.
- Narrowed package-root exports while retaining detailed contracts in focused
  subpackages.

### Fixed

- Aligned the Google ADK integration with the public credit capability.
- Corrected provider event identity mapping, retry/idempotency behavior,
  catalog plan resolution, and storage worker coordination.
- Strengthened cross-SDK parity, package smoke, browser-entry, migration
  manifest, and CI quality checks.

### Security

- Provider-backed operations now fail closed unless their environment is
  explicitly configured.
- Hardened PostgreSQL caller-role membership validation and tenant creation
  while preserving host-owned extension privileges.

### Upgrade note

- v2.0.2 ships a consolidated greenfield SQL baseline. Existing v2.0.1
  `bursar.schema_migrations` ledgers are intentionally not supported in place;
  recreate the Bursar schema or database before deploying this release.

## [2.0.1] - 2026-08-08

### Security

- Hardened runtime PostgreSQL function privileges.

### Documentation

- Updated SDK references for the 2.x release line.

## [2.0.0] - 2026-08-08

### Added

- Expanded credit, billing, subscription, team, Stripe, and Dodo workflows.
- Published synchronized Python and TypeScript SDK behavior against one PostgreSQL schema and shared contract fixtures.

### Changed

- Redesigned schema and integration contracts for the 2.x release line.
- Consolidated the documentation and refreshed Context7 indexing metadata.

### Security

- Tightened credit-account ownership checks and database contracts.

## Earlier releases

- [1.0.1](https://github.com/Zonastery/bursar/compare/v1.0.0...v1.0.1)
- [1.0.0](https://github.com/Zonastery/bursar/compare/v0.0.2...v1.0.0)
- [0.0.2](https://github.com/Zonastery/bursar/compare/v0.0.1...v0.0.2)
- [0.0.1](https://github.com/Zonastery/bursar/releases/tag/v0.0.1)

[Unreleased]: https://github.com/Zonastery/bursar/compare/v3.1.3...HEAD
[3.1.3]: https://github.com/Zonastery/bursar/compare/v3.1.1...v3.1.3
[3.1.1]: https://github.com/Zonastery/bursar/compare/v3.1.0...v3.1.1
[3.1.0]: https://github.com/Zonastery/bursar/compare/v3.0.0...v3.1.0
[3.0.0]: https://github.com/Zonastery/bursar/compare/v2.2.0...v3.0.0
[2.2.0]: https://github.com/Zonastery/bursar/compare/v2.1.1...v2.2.0
[2.1.1]: https://github.com/Zonastery/bursar/compare/v2.1.0...v2.1.1
[2.1.0]: https://github.com/Zonastery/bursar/compare/v2.0.6...v2.1.0
[2.0.6]: https://github.com/Zonastery/bursar/compare/v2.0.5...v2.0.6
[2.0.5]: https://github.com/Zonastery/bursar/compare/v2.0.4...v2.0.5
[2.0.4]: https://github.com/Zonastery/bursar/compare/v2.0.3...v2.0.4
[2.0.3]: https://github.com/Zonastery/bursar/compare/v2.0.2...v2.0.3
[2.0.2]: https://github.com/Zonastery/bursar/compare/v2.0.1...v2.0.2
[2.0.1]: https://github.com/Zonastery/bursar/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/Zonastery/bursar/compare/v1.0.1...v2.0.0
