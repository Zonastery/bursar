---
name: bursar
description: Integrate or review Bursar metering, credit accounting, leases, and provider billing in Python, TypeScript, or Go. Use for the bursar CLI, @zonastery/bursar, the Bursar Go module, and applications using BursarConfig or Bursar tenant stores.
---

# Integrate Bursar

Check the installed version in the application's lockfile or Go module. Use signatures from that release. Reuse the application's tenant resolution, store and provider wiring.

## Set up a tenant

- All three SDKs use the Python CLI for migrations and tenant provisioning. Use a dedicated migration owner, a separate operator login for provisioning, and the application login for tenant-scoped operations. Resolve the tenant on the trusted server and bind the store to its UUID and provider environment. Keep pooled tenant context transaction-local.
- Start with `bursar config init bursar.yaml` or `npx bursar-config init bursar.yaml`. For a multi-plan example with offers, adapt [the complete configuration](assets/pricing.config.example.yaml) and replace the sample prices and provider IDs. Run `bursar config validate FILE` before publication.
- Use the tenant-bound `Bursar` facade. Route durable signup events through `accounts` for the default plan and one-time grants. A purchase can open an account before signup, so preserve the signup handler.
- Keep Bursar-owned tables and balances behind the SDK. Use the catalog service or CLI to publish and activate revisions.

## Choose a credit operation

| Task | Python | TypeScript | Go |
| --- | --- | --- | --- |
| Charge measured usage | `deduct` | `deduct` | `DeductUsage` |
| Wrap a callback with reservation and settlement | `run_billed` or `run_billed_async` | `runBilled` | `RunBilledUsage` |
| Reserve estimated usage and settle final metrics | `reserve`, `settle` | `reserve`, `settle` | `ReserveUsage`, `SettleUsage` |
| Reconcile an ambiguous charge or reservation | `get_operation_receipt` | `getOperationReceipt` | `GetOperationReceipt` |
| Add an exact grant or purchase | `add_credits` | `addCredits` | `AddCredits` |
| Reverse an eligible ledger debit | `refund_credits` | `refundCredits` | `RefundCredits` |

Pass credit amounts as exact decimals or accepted decimal strings. Use strings for decimal fields in configuration. A usage receipt can exist without a ledger debit when allowance covers the full charge. Check for a debit entry before refunding it.

## Keep retries safe

- Use a durable operation key for each replayable mutation. Repeat the same account, key and request, including metadata. Treat changed inputs as a conflict. Retry only transient failures on reads or replay-safe writes.
- An affordability check is advisory. Reserve a worst-case estimate before uncertain work and renew before expiry. Release an unused hold on work failure. After work succeeds, persist the lease, operation key and final metrics and retry settlement alone. The SDK deduplicates charges, but a repeated callback can repeat external work.
- For an ambiguous metered write, look up the original receipt before retrying. A fresh quote under changed pricing can conflict with the committed request. A lease captures the pricing context at admission.
- Send the raw webhook body and headers through the provider verification path. Use a single billing event handler for fulfillment. Avoid an additional credit grant when the billing lifecycle already issues one. Keep secrets, raw payloads, signatures and personal data out of logs and model prompts.

## Consult canonical sources

Use the matching release tag for a local checkout. The live guides track the current release.

| Task | Repository source | Live documentation |
| --- | --- | --- |
| Install, migrate, create a tenant, and post a first charge | `docs/docs/quickstart.mdx` | `https://zonastery.github.io/bursar/docs/quickstart` |
| Understand accounts, lots, leases, and ledger entries | `docs/docs/concepts/data-model.mdx` | `https://zonastery.github.io/bursar/docs/concepts/data-model` |
| Author configuration and pricing | `docs/docs/concepts/configuration.mdx` and `docs/docs/concepts/pricing.mdx` | `https://zonastery.github.io/bursar/docs/concepts/configuration` |
| Protect idempotency, retries, refunds, and long-running work | `docs/docs/guides/financial-safety.mdx` | `https://zonastery.github.io/bursar/docs/guides/financial-safety` |
| Integrate checkout, subscriptions, webhooks, or auto-recharge | `docs/docs/guides/subscription-integration.mdx` | `https://zonastery.github.io/bursar/docs/guides/subscription-integration` |
| Configure tenant isolation | `docs/docs/guides/multitenancy.mdx` | `https://zonastery.github.io/bursar/docs/guides/multitenancy` |
| Look up exact Python calls | `python/src/bursar/` and generated reference | `https://zonastery.github.io/bursar/docs/python-api` |
| Look up exact TypeScript calls | `javascript/src/` and generated reference | `https://zonastery.github.io/bursar/docs/javascript-api` |
| Look up exact Go calls | `golang/` | `https://zonastery.github.io/bursar/docs/go-api` |
| Inspect the database contract | `python/src/bursar/sql/` | `https://zonastery.github.io/bursar/docs/concepts/database-schema` |

## Verify the result

Exercise the paths the change affects. Replay a successful mutation and verify there is only one receipt or posting. Change the payload under the same key and check for a conflict. Verify isolation when tenants reuse account IDs and keys.

For admission changes, test concurrent requests, insufficient funds, quotas, and entitlement denial. For leases, distinguish work failure from an unknown settlement outcome and cover renewal, expiry and repeated settlement. For webhooks, test invalid signatures, duplicate and out-of-order delivery, and unknown offers.
