---
name: bursar
description: Integrate or review Bursar metering, credit accounting, leases, and provider billing in Python or TypeScript. Use for the bursar CLI, @zonastery/bursar, and applications using BursarConfig or Bursar tenant stores.
---

# Integrate Bursar

Check the application's lockfile and installed SDK's types and signatures. Reuse its tenant resolution, store, and provider wiring. The standalone Go SDK is historical and incompatible with the current shared SQL schema.

## Set up a tenant

- Use the Python CLI for migrations and tenant provisioning. Use a dedicated migration owner, a separate operator login for provisioning, and the application login for tenant-scoped operations. Resolve the tenant on the trusted server and bind the store to its UUID and provider environment. Keep pooled tenant context transaction-local.
- Start with `bursar config init bursar.yaml` or `npx bursar-config init bursar.yaml`. For a multi-plan example with offers, adapt [the authoring example](assets/pricing.config.example.yaml) and replace the sample prices and provider IDs. Run `bursar config validate FILE` before publication.
- Use the tenant-bound `Bursar` facade. Route durable signup events through `accounts` for the default plan and one-time grants. A purchase can open an account before signup, so preserve the signup handler.
- Keep Bursar-owned tables and balances behind the SDK. Use the catalog service or CLI to publish and activate revisions.
- Preview changes with `bursar config plan FILE --rollout pro=immediate`. Apply the same flat plan-key override with `config set` when appropriate. `config move-plan OLD_KEY NEW_KEY` moves unpinned assignments; removing a plan does not automatically move its accounts. Unpinning alone does not catch an account up to the current revision.
- Usage comprises an operation, measures, and dimensions. Missing required declared pricing data is an error; extra observations can be recorded. Put optional metadata on command options, not `UsageMetrics`.

## Choose a credit operation

| Task                                             | Python                             | TypeScript            |
| ------------------------------------------------ | ---------------------------------- | --------------------- |
| Charge measured usage                            | `deduct`                           | `deduct`              |
| Wrap a callback with reservation and settlement  | `run_billed` or `run_billed_async` | `runBilled`           |
| Reserve estimated usage and settle final metrics | `reserve`, `settle`                | `reserve`, `settle`   |
| Reconcile an ambiguous charge or reservation     | `get_operation_receipt`            | `getOperationReceipt` |
| Add an exact grant or purchase                   | `add_credits`                      | `addCredits`          |
| Reverse a failed job’s complete usage charge     | `reverse_usage_charge`             | `reverseUsageCharge`  |
| Refund an eligible ledger debit                  | `refund_credits`                   | `refundCredits`       |

Pass credit amounts as exact decimals or accepted decimal strings. In configuration, whole decimal amounts can be integers; use strings for fractional amounts. A usage receipt can exist without a ledger debit when allowance covers the full charge. For a failed job after a committed usage charge, use the receipt’s usage charge ID and a deterministic reversal key to reverse the complete charge, including allowance consumption. For a partial credit refund, reference an eligible debit entry and specify the amount. This does not reverse allowance consumption. Check for a debit entry before refunding it.

## Keep retries safe

- Use a durable operation key for each replayable mutation. Repeat the same account, key and request, including metadata. Treat changed inputs as a conflict. Retry only transient failures on reads or replay-safe writes.
- An affordability check is advisory; only reservation authorizes work. Reserve an estimate when known and pass `None`/`null` when unknown, not zero. Admission uses plan credit line and shared or operation-specific concurrency limits. Renew before expiry and release on failure. Persist the lease, operation key and final metrics and retry settlement alone; repeating a callback can repeat external work.
- For durable fixed-cost work use `hold_job`/`holdJob`, then settle or release transactionally with delivery or failure in a narrow host-owned SECURITY DEFINER wrapper. The default TTL is 24 hours; an expired hold can still settle.
- For an ambiguous metered write, look up the original receipt before retrying. Retain the original receipt. Changed or removed pricing can cause a retry to conflict or fail before receipt lookup. A lease captures the pricing context at admission. Do not create a new reservation to resolve an unknown outcome. Reconcile the original receipt and lease first.

## Integrate payment providers

Payment providers are optional. For a provider switch, consult the subscription integration guide, installed adapters, and both providers’ official migration documentation. Existing subscriptions remain with their original provider unless a supported migration transfers them. Keep the old provider and verified webhook handling available until subscriptions and outstanding events are reconciled. Verify raw bodies and headers through the appropriate provider path. Use one fulfillment handler and avoid granting credits twice. Keep secrets, raw payloads, signatures and personal data out of logs and model prompts.

Configure auto-recharge enrollment with a top-up, quantity and threshold. Its trigger considers spendable allowance plus credits. Run the provider-aware `process_due` / `processDue` sweep; SQL maintenance alone does not call providers. An ambiguous charge can remain blocked for up to 24 hours to avoid duplicate charges.

## Consult canonical sources

Use the matching release tag for a local checkout. The public documentation tracks the main branch and may differ from the installed release.

| Task                                                          | Repository source                                                           | Live documentation                                                        |
| ------------------------------------------------------------- | --------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| Install, migrate, create a tenant, and post a first charge    | `docs/docs/quickstart.mdx`                                                  | `https://zonastery.github.io/bursar/docs/quickstart`                      |
| Understand accounts, lots, leases, and ledger entries         | `docs/docs/concepts/data-model.mdx`                                         | `https://zonastery.github.io/bursar/docs/concepts/data-model`             |
| Author configuration and pricing                              | `docs/docs/concepts/configuration.mdx` and `docs/docs/concepts/pricing.mdx` | `https://zonastery.github.io/bursar/docs/concepts/configuration`          |
| Protect idempotency, retries, refunds, and long-running work  | `docs/docs/guides/financial-safety.mdx`                                     | `https://zonastery.github.io/bursar/docs/guides/financial-safety`         |
| Integrate checkout, subscriptions, webhooks, or auto-recharge | `docs/docs/guides/subscription-integration.mdx`                             | `https://zonastery.github.io/bursar/docs/guides/subscription-integration` |
| Configure tenant isolation                                    | `docs/docs/guides/multitenancy.mdx`                                         | `https://zonastery.github.io/bursar/docs/guides/multitenancy`             |
| Look up exact Python calls                                    | `python/src/bursar/` and generated reference                                | `https://zonastery.github.io/bursar/docs/python-api`                      |
| Look up exact TypeScript calls                                | `javascript/src/` and generated reference                                   | `https://zonastery.github.io/bursar/docs/javascript-api`                  |
| Inspect the database contract                                 | `python/src/bursar/sql/`                                                    | `https://zonastery.github.io/bursar/docs/concepts/database-schema`        |

## Verify the result

Exercise the paths the change affects. Replay a successful mutation and verify there is only one receipt or posting. Change the payload under the same key and check for a conflict. Verify isolation when tenants reuse account IDs and keys.

For admission changes, test concurrent requests, insufficient funds, quotas, and entitlement denial. For leases, distinguish work failure from an unknown settlement outcome and cover renewal, expiry and repeated settlement. For webhooks, test invalid signatures, duplicate and out-of-order delivery, and unknown offers.
