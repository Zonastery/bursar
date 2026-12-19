---
name: bursar
description: Integrate or review Bursar metering, credit accounting, leases, and provider billing in Python, TypeScript, or Go. Use for the bursar CLI, @zonastery/bursar, the Bursar Go module, and applications using BursarConfig or Bursar tenant stores.
---

# Integrate Bursar

Check the application's lockfile or Go module and use the installed SDK's types, signatures, and release-specific migration guidance. Reuse its tenant resolution, store, and provider wiring. A greenfield baseline does not establish an upgrade path from an earlier version.

## Set up a tenant

- All three SDKs use the Python CLI for migrations and tenant provisioning. Use a dedicated migration owner, a separate operator login for provisioning, and the application login for tenant-scoped operations. Resolve the tenant on the trusted server and bind the store to its UUID and provider environment. Keep pooled tenant context transaction-local.
- Start with `bursar config init bursar.yaml` or `npx bursar-config init bursar.yaml`. For a multi-plan example with offers, adapt [the complete configuration](assets/pricing.config.example.yaml) and replace the sample prices and provider IDs. Run `bursar config validate FILE` before publication.
- Use the tenant-bound `Bursar` facade. Route durable signup events through `accounts` for the default plan and one-time grants. A purchase can open an account before signup, so preserve the signup handler.
- Keep Bursar-owned tables and balances behind the SDK. Use the catalog service or CLI to publish and activate revisions.

## Choose a credit operation

| Task                                             | Python                             | TypeScript            | Go                            |
| ------------------------------------------------ | ---------------------------------- | --------------------- | ----------------------------- |
| Charge measured usage                            | `deduct`                           | `deduct`              | `DeductUsage`                 |
| Wrap a callback with reservation and settlement  | `run_billed` or `run_billed_async` | `runBilled`           | `RunBilledUsage`              |
| Reserve estimated usage and settle final metrics | `reserve`, `settle`                | `reserve`, `settle`   | `ReserveUsage`, `SettleUsage` |
| Reconcile an ambiguous charge or reservation     | `get_operation_receipt`            | `getOperationReceipt` | `GetOperationReceipt`         |
| Add an exact grant or purchase                   | `add_credits`                      | `addCredits`          | `AddCredits`                  |
| Reverse a failed job’s complete usage charge     | `reverse_usage_charge`             | `reverseUsageCharge`  | `ReverseUsageCharge`          |
| Refund an eligible ledger debit                  | `refund_credits`                   | `refundCredits`       | `RefundCredits`               |

Pass credit amounts as exact decimals or accepted decimal strings. Use strings for decimal fields in configuration. A usage receipt can exist without a ledger debit when allowance covers the full charge. For a failed job after a committed usage charge, use the receipt’s usage charge ID and a deterministic reversal key to reverse the complete charge, including allowance consumption. For a partial credit refund, reference an eligible debit entry and specify the amount. This does not reverse allowance consumption. Check for a debit entry before refunding it.

## Keep retries safe

- Use a durable operation key for each replayable mutation. Repeat the same account, key and request, including metadata. Treat changed inputs as a conflict. Retry only transient failures on reads or replay-safe writes.
- An affordability check is advisory. Reserve a worst-case estimate before uncertain work and renew before expiry. Release an unused hold on work failure. After work succeeds, persist the lease, operation key and final metrics and retry settlement alone. The SDK deduplicates charges, but a repeated callback can repeat external work.
- When token estimates price to zero pending a provider receipt, set a minimum hold with `estimated_amount` (Python), `estimatedAmount` (TypeScript), or `EstimatedAmount` (Go). Admission holds the greater of this floor and the catalog estimate. The floor is an admission hold, not a charge. Settle actual measured usage only and reconcile missing provider costs before settlement.
- For an ambiguous metered write, look up the original receipt before retrying. Retain the original receipt. Changed or removed pricing can cause a retry to conflict or fail before receipt lookup. A lease captures the pricing context at admission. Do not create a new reservation to resolve an unknown outcome. Reconcile the original receipt and lease first.

## Integrate payment providers

Payment providers are optional. For a provider switch, consult the subscription integration guide, installed adapters, and both providers’ official migration documentation. Existing subscriptions remain with their original provider unless a supported migration transfers them. Keep the old provider and verified webhook handling available until subscriptions and outstanding events are reconciled. Verify raw bodies and headers through the appropriate provider path. Use one fulfillment handler and avoid granting credits twice. Keep secrets, raw payloads, signatures and personal data out of logs and model prompts.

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
| Look up exact Go calls                                        | `golang/`                                                                   | `https://zonastery.github.io/bursar/docs/go-api`                          |
| Inspect the database contract                                 | `python/src/bursar/sql/`                                                    | `https://zonastery.github.io/bursar/docs/concepts/database-schema`        |

## Verify the result

Exercise the paths the change affects. Replay a successful mutation and verify there is only one receipt or posting. Change the payload under the same key and check for a conflict. Verify isolation when tenants reuse account IDs and keys.

For admission changes, test concurrent requests, insufficient funds, quotas, and entitlement denial. For leases, distinguish work failure from an unknown settlement outcome and cover renewal, expiry and repeated settlement. For webhooks, test invalid signatures, duplicate and out-of-order delivery, and unknown offers.
