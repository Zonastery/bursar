# Bursar SQL layout

<p align="center">
  <img
    src="https://raw.githubusercontent.com/zonastery/bursar/main/docs/static/img/logo.png"
    alt="Bursar logo"
    width="192"
    height="192"
  />
</p>

The Python, JavaScript, and Go SDKs share these SQL migrations. On first
install, migration 001 creates the private `bursar` schema and its migration
ledger. Use a dedicated migration owner with the usual private defaults for new
schemas, tables, and sequences. Its default function grants can include PUBLIC
EXECUTE, which the migrations revoke.

The runner discovers `NNN_*.sql` files in numeric order and applies them under
one transaction and advisory lock. On rerun it verifies that the migration
owner still owns the schema and ledger, then checks that the recorded files
form a contiguous prefix with matching SHA-256 checksums before applying any
remaining migrations. An existing `bursar` schema without this ledger is a
name collision, so installation fails before modifying it.

The baseline requires PostgreSQL 16+, pg_partman 5.x, and pg_jsonschema 0.3+.
Both server extension packages must be available before migration; the
migration installs them when absent in the expected `partman` and `extensions`
schemas and fails loudly when their contracts are unavailable. Bursar does not
rewrite ambient ACLs for either potentially shared extension schema. Host
runtime roles receive no `partman` schema access. Only the partition owner
can use the installed pg_partman routines. Bursar does not grant access to
unrelated routines in that schema. `pg_cron`, S3, and ClickHouse remain optional.

## File boundaries

Files are organised by dependency and domain:

1. bootstrap, types, and shared helpers
2. tables and relational constraints
3. trigger functions and trigger declarations
4. indexes
5. catalog, credit, policy/lease, billing, query, and plan RPCs
6. baseline privileges and catalog documentation
7. storage lifecycle and optional-export RPCs
8. forced multitenancy security and isolated operator/partition ownership

Keep a file executable on its own through `psycopg`/`psql`; do not use psql
meta-commands such as `\\ir`. Keep functions in cohesive domain groups rather
than creating one migration per function.

## Authoring and documentation

Every migration starts with one compact metadata block in this order:

```sql
-- Migration: NNN_descriptive_name.sql
-- Purpose: State the database capability established by this file.
-- Depends on: Name the earlier migrations or objects required here.
-- Security: Summarise tenant, privilege, RLS, and execution boundaries.
```

The migration filename is exact. Long field values may wrap onto aligned
`--   ...` continuation lines. Keep the four labels together at the start of
the file so the dependency and security assumptions are visible before any
executable SQL.

Use short, searchable section headings for cohesive object groups. Add a
contents list only when a long, multi-domain file is materially easier to
navigate with one; a one-object file does not need one. Comment invariants and
non-obvious locking, lifecycle, or privilege boundaries; do not require a
syntax-restating comment for every definition. The migration contract test
enforces only the metadata layout, leaving comment quality to review.

Implementation comments live beside their definitions. Durable catalog
documentation for schemas, tables, columns, and public RPCs is collected in
`025_documentation.sql` when those objects already exist. Later definitions and
ownership-sensitive functions attach their catalog comments in their owning
migration. Keep both forms aligned with stable caller-visible behavior.

## Functions for the host's own SQL

Hosts can attach `bursar.provision_subject_account_on_insert('tenant-slug')`
as an `AFTER INSERT FOR EACH ROW` trigger on a principal table with a UUID
`id`. The hook binds that tenant for the duration of the call and uses the
same provisioning RPC as the SDKs to assign the default plan and apply
`account_created` grants once. A failed signup rolls back the host insert.

The host can also call `bursar.settle_job(tenant_slug, subject_id, job_key)`
to charge a completed job, `bursar.release_job(tenant_slug, subject_id, job_key)`
to release an unused hold, and `bursar.get_subject_feature(tenant_slug, subject_id, feature_key)`
to read one entitlement. The job key is the key used in the SDK's `hold_job`.
Settlement accepts an already-settled job but raises for a missing or released
job. Release returns `released`, `expired`, `settled`, or null for a missing key.
An overdue hold returns `released` unless an expiry sweep has already marked it
`expired`.

For example, lock the host row first and call Bursar last:

```sql
CREATE FUNCTION public.complete_job(p_id uuid) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    v_job public.jobs%ROWTYPE;
BEGIN
    SELECT * INTO STRICT v_job FROM public.jobs WHERE id = p_id FOR UPDATE;
    UPDATE public.jobs SET status = 'done' WHERE id = p_id;
    PERFORM bursar.settle_job('tenant-slug', v_job.subject_id, v_job.job_key);
END
$$;
```

Always lock host rows before calling Bursar and call Bursar last, so transactions
do not wait on each other in opposite order. The migration login can execute
these functions. For host functions owned by another login, grant schema usage
as the schema owner and only the needed functions as the Bursar runtime owner:

```sql
GRANT USAGE ON SCHEMA bursar TO host_login;
SET ROLE bursar_runtime;
GRANT EXECUTE ON FUNCTION bursar.provision_subject_account_on_insert() TO host_login;
GRANT EXECUTE ON FUNCTION bursar.settle_job(text, uuid, text) TO host_login;
GRANT EXECUTE ON FUNCTION bursar.release_job(text, uuid, text) TO host_login;
GRANT EXECUTE ON FUNCTION bursar.get_subject_feature(text, uuid, text) TO host_login;
RESET ROLE;
```

These callers can name any tenant. Grant access only to trusted server-side logins.

## Tenant boundary

Tenant isolation uses native PostgreSQL. The trusted host authorizes a
tenant before passing its UUID to an SDK. Each SDK binds that tenant and
its provider environment locally to the transaction. A caller with
application credentials can choose a tenant, so keep those credentials
server-side. No JWT, auth schema, or provider-specific role is required.

- Every business row has a required `tenant_id`. Composite foreign keys
  match it to the parent tenant, even on optional relationships.
- Current and historical subscription assignments reference the tenant's
  subscription. Migration 004 adds both keys once the billing tables exist.
- Forced RLS scopes each tenant table to the active tenant. The tenant
  predicate compares `tenant_id` to a scalar subquery so the planner can use
  a tenant index. Rollup markers only allow tenant inserts. Backend cutover
  receipts are operator-only.
- Migrations 027 and 028 grant column-level updates. Neither the tenant
  nor the cross-tenant operator RPC owner may rewrite `tenant_id`. Grant
  only the columns an RPC updates or needs for row locking. Catalog
  projections are insert-only for these roles.
- Payload access goes through partitioned parents. Only the partition owner
  reads children directly. pg_partman checks monthly data to plan future
  partitions, and Bursar checks the default child for misplaced rows.

### Roles and grants

All five roles are `NOLOGIN` and subject to RLS. The SDKs use just the first
two. Give each server login SET-only membership in one caller role. A tenant
application needs only `bursar_client`, even when checking its configured
slug at startup. Keep superusers, schema owners and roles with `BYPASSRLS`
out of application and operator connection pools.

| Role | Responsibility |
| --- | --- |
| `bursar_client` | Execute tenant RPCs, read approved columns and views, and submit plan migration requests |
| `bursar_operator` | Execute provisioning, storage and outbox RPCs and read queue counts and dead-letter diagnostics |
| `bursar_runtime` | Own tenant RPCs, read views and the host signup hook |
| `bursar_operator_runtime` | Own cross-tenant RPCs for provisioning, retention, exports and queues |
| `bursar_partition_runtime` | Own payload partitions and the bounded partition maintenance RPC |

The three owners supply privileges to `SECURITY DEFINER` functions. Granting
an owner to a caller would allow direct access to tables outside the RPCs.
Combining the data owners would let permissive operator policies override
tenant filters. Only the partition owner needs `CREATE` on the `bursar`
schema and the ability to alter payload tables after installation.

Keep cross-tenant policies separate from tenant predicates. Where several
commands see the same rows, one operator policy controls visibility and
grants restrict SQL commands and columns. Retention uses
`FOR UPDATE SKIP LOCKED`, which needs an update grant on one column.
On tables that cleanup only locks and deletes, `WITH CHECK (false)`
rejects rewrites. Usage receipts and rollup contributions use separate
select, delete and update policies so only the import policy admits inserts.

Identity columns allocate keys without sequence grants. Migration 024
grants the tenant owner its invoker helpers before storage functions are
defined. Migration 027 names the smaller helper set needed for cross-tenant
work. Attaching usage partitions also requires permission to attach their
projection trigger.

## Read access

The tenant is the read boundary for the server SDKs. A client can list
approved columns for every subject in the bound tenant, including balances,
ledger metadata, customer emails and invoices. The host must authorize each
end user's access before calling an SDK. Subject IDs narrow a query
and provide no separate database authorization.

`bind_tenant_context` and `require_tenant_id` run as the caller.
`bound_tenant` uses the tenant runtime's registry policy and checks status
and provider environment. It exposes the current usage backend as NULL
during cutover. Neither caller can query the registry itself.

- Migration 027 grants the client named columns before creating shared
  tenant policies. Billing rows also match the validated environment.
  Subscription changes inherit that filter from their parent records.
  Billing grants and refund allocations stay private to the posting RPCs.
- `catalog_history`, `catalog_offer_context` and `subscription_details`
  project SDK fields under the tenant runtime's forced RLS. Offer joins
  match both the offer and its revision.
- The operator reads `outbox_stats`. Its owner is the tenant runtime, so
  forced RLS scopes the rows before aggregation, even for an empty queue.
- The operator can select diagnostic columns of `event_outbox` for the
  bound tenant's dead letters. Payloads and lease tokens stay private.
  SDKs pass a timestamp and event ID directly to the ordered index scan,
  starting at `('-infinity', 0)` for the first page.

The SDKs cap history at 500 summaries and dead-letter pages at 100 items
plus one lookahead row. These limits govern pagination. A caller with SQL
access can read all rows allowed by the projection and tenant policy.

## Write access

Clients and operators have no direct table writes. Plan changes use RPCs;
`move_plan_accounts` moves a bounded batch by plan key while retaining
subscription ownership and assignment start dates.

- Current plan assignments store `subscription_id`, or NULL for an operator
  assignment. Their historical intervals retain an end timestamp.
- `preview_catalog_rollout(document, rollout)` compares effective plan terms
  without mutation. Rollout overrides map plan keys directly to strategies;
  pinned assignments are never moved automatically.
- Queued plan changes store the target key, resolving its active revision when
  due. Assignment removal or a plan-key change cancels pending changes.
- `post_usage` locks the account and checks the idempotency key and quote.
  Callers must choose `billable` or `record_only`. Only billable usage can
  consume allowances, update quotas or debit the ledger. A retry cannot
  change the original disposition.
- Allowance and quota windows belong to the account and period, not a catalog
  revision. Assignment changes adjust the allowance without resetting usage;
  quota limits always come from the assigned catalog plan. Subscription trial
  conversion anchors the paid period at the trial end.
- `change_lease` locks an existing account and lease for renewal or release.
  Admission and settlement use the wall clock after locking the account.
  An unknown estimate is stored as NULL, while zero represents free work.
  A key may renew an active hold or re-admit a released or expired hold;
  a settled key identifies completed work. `preview_operations` rolls each
  trial admission back, including account creation and quota events.
  Settlement accepts expired leases and records quota usage using the plan
  assignment anchor captured at admission.
  A settled lease references its account's usage receipt for the final amount,
  idempotency key and ledger entry. A billable charge with no debit stores
  the original balance on the receipt so a retry can reproduce it.
- `grant_billing_credit` locks the payment or subscription, posts the credit
  and inserts an immutable receipt with its ledger entry. A retry returns
  the original entry even if the subscription has since changed offers.
- `upsert_billing_refund` resolves the payment and applies a successful
  top-up refund to its original grant in the same call. The refund owns the
  amount in minor units. Its allocation records credits reversed. Even an
  allocation that rounds to zero contributes to the next partial refund.
- `upsert_billing_dispute` records provider outcomes and reverses the remaining
  top-up grant on loss, or refunds its clawback on a later win. The original
  lots retain their expiry and restored expired credits are expired again.
  Subscription payments only record the dispute. Grace deadlines are assigned
  by the subscription RPC and are unchanged until the subscription recovers.
- `credit_source_clawback_available` expires due lots and subtracts expiry,
  revocation and net clawbacks from the source amount. Lot allocations prefer
  the source lot, then spend order, before creating debt. Refunds repay debt
  before restoring lots. Each purchase retains its own lot; refresh extends
  earlier purchase expiries in the same bucket without shortening them.
- The tenant outbox entry points validate a required tenant before using
  the operator's shared claim, completion and failure functions. Each
  claim gets its own token. `available_at` is the next retry time while
  pending and the lease deadline while processing. Renewal, completion and
  failure check the token and the current wall clock.

## Function conventions

Use invoker functions for shared queries and calculations. Checkout recovery
and provider resolution keep session links and payment evidence behind
keyed checks. Usage listings and analytics check the backend under a
transaction lock before reading payloads. The reports share one guarded
aggregate query. Cross-tenant resolution, cutover and exports remain
operator operations. The host SQL functions are definers outside the two
caller interfaces.

Public RPCs must document their purpose, idempotency key, locking assumptions,
and stable error codes. `SECURITY DEFINER` functions must keep an empty
`search_path` and schema-qualify every object reference. Internal mutation
functions must use the `bursar.mutation_context` trigger contract.

The internal mutation trigger protects financial posting and retention paths.
Timestamp triggers maintain `updated_at` where an SDK or maintenance task
reads it. Neither trigger implements tenant isolation.

Charges and leases share admission checks under the account lock. Their RPCs
return the receipt needed by the caller. Checkout creation likewise returns
the winning intent so the SDK can compare the stored digest before contacting
the provider. Catalog history lists summaries. A caller that needs the full
document can fetch it by revision.

Plan credit lines and concurrency limits are resolved by the database. An
operation-specific concurrency pool is separate from the shared pool. Completed
lease settlement posts its full usage even when it exceeds available credit.

Recharge decisions use spendable credits and remaining allowance, policy
limits and the current attempt state. Claims lock the account and close expired
attempts before admission. Workers use the attempt ID as the provider
idempotency key; verified webhooks identify attempts by subject and ID. Success
requires a posted payment grant, failures count once, and late non-success
updates cannot reverse a terminal outcome.
Subscription changes return the saved row for both creation and replay.

Catalog publication must accept every omission documented as a model default.
Defaults must be applied consistently by every SQL projection and reader
before the source document is digested.

Externally meaningful, independently generated, and cross-system identifiers
use RFC 9562 UUIDv7. This preserves the UUID API while giving primary and
unique B-tree indexes time-local insert patterns. Internal-only append and
history rows use `bigint GENERATED ALWAYS AS IDENTITY` for narrower primary
and foreign-key indexes. Relationship, singleton, and aggregate tables use
natural or composite keys when those keys are stable. Opaque claim tokens
remain UUIDv4 because they are credentials, not row keys.

Business and provider keys are stored as `text`, trimmed/non-empty where
required, and bounded to 255 characters before they can reach an index.
The default bound for `is_nonempty_bounded_text(value)` is 255. Pass the
explicit limit for URLs, object keys and diagnostic text.
Currency codes use `text` plus an uppercase ISO-4217-shape check rather than
blank-padded `char(3)`. Closed internal state machines use enums; provider
states and workflows expected to evolve use `text` with a named allowlist
check. Provider-owned records and uniqueness rules must include
`provider_environment`; relationships between provider records include the
provider and environment as part of the foreign key, not only in application
validation. Subject-scoped billing state uses `(subject_id,
provider_environment)`.

Define foreign keys and their target keys beside the table columns. Catalog
projections that callers address by business key use the tenant, revision, and
business key as their primary key. Tenant-leading query indexes also cover
foreign keys when the child columns form the index prefix. Optional references
can use a partial index that excludes rows with a null reference. Global
retention and queue scans have their own time-leading indexes.

## Change policy

This is a greenfield baseline. Fold pre-production behavior into the owning
definitions instead of appending compatibility migrations. The migration runner
checks applied filenames and checksums and rejects drift. Use a fresh database;
there is no in-place upgrade path from earlier baselines.

## Checks

From the Bursar package root:

```bash
gmake test-integration
uvx --from sqlfluff==4.5.0 sqlfluff lint python/src/bursar/sql --config .sqlfluff
```

The SQL regression programs executed by `test_redesign_integration.py` and
`test_plan_evolution_integration.py` must pass against a clean PostgreSQL
instance with pg_partman 5 and pg_jsonschema after every baseline change.

## PostgreSQL-first storage lifecycle

Bursar keeps accounting, idempotency, current quota state, and billing claim
state in PostgreSQL permanently.

The PostgreSQL mode is complete on its own. S3 and ClickHouse are optional
delivery targets, never prerequisites for ingest or accounting correctness.
Time-local identifiers, time-leading indexes, monthly payload partitions,
sharded rollups, and bounded maintenance let PostgreSQL absorb a continuously
growing event stream without relying on either external system.

High-cardinality or opaque payloads are kept in bounded tables:

- `credit_usage_charges` retains the compact accounting receipt and idempotency
  evidence. Exports derive the pricing snapshot from that receipt. Reverse
  imports check it against the same amounts. PostgreSQL mode stores dimensions
  and metadata in `usage_charge_payloads` and maintains `usage_daily_rollups`.
  ClickHouse mode carries those details in the transactional outbox.
- `billing_event_payloads` stores raw provider webhook envelopes when
  PostgreSQL owns payload storage. S3 mode keeps the envelope in the
  transactional outbox until archival succeeds.
- `event_outbox` provides asynchronous delivery to optional external sinks.
- `usage_daily_rollups` groups charges by UTC day, account and model.
  Each group uses up to 32 shards to reduce contention during concurrent
  writes. Reports sum the shards. Operation and region stay in the detail
  records so the index fits even when all three text fields are full of
  four-byte characters.

`bursar.storage_settings` contains retention and quota-lateness policy.
`bursar.run_storage_maintenance()` performs one bounded row-cleanup pass:

- every non-partitioned retention class is capped by
  `maintenance_batch_size`;
- expiry scans use time-leading indexes and `SKIP LOCKED`;
- an advisory lock prevents concurrent maintenance passes; and
- it does not itself perform partition DDL.

pg_partman owns the two monthly partition sets. Bursar standardises each set as
declarative range partitioning with four future partitions, a default safety
partition, UTC month boundaries, and pg_partman's global automatic maintenance
disabled. The default partition prevents ingestion failures if scheduling is
temporarily delayed; it is an alert condition, not a steady-state destination.

`bursar.run_storage_partition_maintenance()` is the supported operator entry
point for one payload table. It calls pg_partman to create the configured
horizon and retire fully expired partitions with a short lock timeout, then
forces RLS, removes direct runtime access, and documents every new child. A
whole-partition drop avoids row-delete WAL and dead-table bloat. The unified
maintenance pass performs partition work last because PostgreSQL holds DDL
locks until transaction commit.

Bursar intentionally leaves `partman.part_config.retention` unset. Retention is
passed explicitly by the maintenance RPC so `bursar.storage_settings` remains the one
public policy surface and tests/operators can supply a deterministic `p_now`.
Do not schedule pg_partman's global maintenance procedure as a substitute for
the Bursar maintenance RPCs.

The result field `default_partition_has_rows` must normally be false. If it is
true, investigate timestamp skew or a missed schedule and use pg_partman's
`partition_data_proc` in a separate operator session to move valid rows before
the affected range becomes current. pg_partman cannot create an overlapping
child while matching rows remain in the default partition.

This keeps retention work out of ingestion transactions. Do not call
maintenance inline from an end-user request.

### Scheduling

When `pg_cron` is available, the scheduling login needs
`GRANT bursar_operator TO <login> WITH INHERIT FALSE, SET TRUE`.

```sql
SELECT cron.schedule('bursar', '* * * * *', 'SET ROLE bursar_operator; SELECT bursar.run_maintenance()');
```

Without `pg_cron`, schedule `bursar maintenance` with
`BURSAR_OPERATOR_DATABASE_URL`, or call `runtime.maintenance.run_once()` from
a worker with an operator connection. The pass expires leases and credits,
applies due plan changes, expires grace periods for active tenants, runs due
retention, then maintains both partition sets at most daily. Successful
partition work advances `storage_settings.last_partition_maintenance_at`;
lock timeouts are retried on the next pass. Results include counts, backlog and
per-step errors. `rows_purged` excludes lease compactions and rollup-marker
deletions, whose count is not exposed by the retention RPC. Auto-recharge must
be scheduled separately via `commerce.auto_recharge.process_due()` because it
charges payment methods.

Rolling quota publication is rejected when configured event retention is
shorter than the quota window plus accepted lateness, correction, and safety
horizons.
