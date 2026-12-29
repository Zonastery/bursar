# Bursar — Open-source AI credits and usage billing

[![CI](https://github.com/Zonastery/bursar/actions/workflows/ci.yml/badge.svg)](https://github.com/Zonastery/bursar/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/github/deployments/Zonastery/bursar/github-pages?label=docs)](https://zonastery.github.io/bursar/)
[![PyPI](https://img.shields.io/pypi/v/bursar.svg)](https://pypi.org/project/bursar/)
[![PyPI downloads](https://img.shields.io/pypi/dm/bursar.svg)](https://pypi.org/project/bursar/)
[![npm](https://img.shields.io/npm/v/@zonastery/bursar.svg)](https://www.npmjs.com/package/@zonastery/bursar)
[![npm downloads](https://img.shields.io/npm/dm/@zonastery/bursar.svg)](https://www.npmjs.com/package/@zonastery/bursar)
[![Go Reference](https://pkg.go.dev/badge/github.com/Zonastery/bursar/golang/v3.svg)](https://pkg.go.dev/github.com/Zonastery/bursar/golang/v3)
[![License](https://img.shields.io/github/license/Zonastery/bursar.svg)](https://github.com/Zonastery/bursar/blob/main/LICENSE)

<p align="center">
  <img
    src="https://raw.githubusercontent.com/zonastery/bursar/main/docs/static/img/logo.png"
    alt="Bursar logo"
    width="192"
    height="192"
  />
</p>

Bursar is Zonastery's open-source credit-ledger and billing SDK for AI SaaS
platforms. It meters usage, prices operations, and manages credits and
entitlements in your PostgreSQL database using one versioned configuration. The
Python, TypeScript, and Go SDKs share the same accounting model. Your application
owns account identities and provider integration. Payment providers collect
payments and own subscriptions and official invoices.

## Highlights

- **Canonical accounting** — each balance change posts to the ledger.
  Usage receipts also cover free and allowance-funded operations.
- **Declarative configuration** — operations, rate cards, plans, allowances,
  and billing live in one strict, versioned document, published through the
  SDK and readable by billing and auto-recharge.
- **Financial safety by default** — reserve-then-settle leases with
  idempotency keys, expiry, and strict-prepaid or overdraft policies. Reserve an
  estimated hold before uncertain work and settle the actual measured cost.
- **Simple pricing** — use flat or per-unit prices for common operations. A
  restricted expression language handles more complex pricing.
- **Identical behavior in Python, JavaScript, and Go** — same config, same
  rounding, same results.

## Quick start

### Try it with Docker

From a repository checkout, run this command to build a disposable PostgreSQL
with the required extensions and the packaged Python CLI. It creates separate
local setup and limited application logins, runs the starter example twice,
and removes the isolated database on exit. Docker is the only prerequisite.

```bash
./examples/docker/run.sh
```

The first run prints a balance of 20 before the export and 18 afterward. The
second run leaves the balance at 18. Each invocation starts a fresh database.
The example uses local demo passwords and exposes no database port.

### Connect your application

All three SDKs use the Python CLI (Python 3.12–3.15) to manage the schema
and tenants. Use PostgreSQL 16 or 17 with pg_partman 5.x and pg_jsonschema
0.3+ available to a dedicated migration owner.

```bash
python -m pip install "bursar[postgres]"
export BURSAR_MIGRATION_DATABASE_URL=postgresql://bursar_migrator@db.example.com/bursar
bursar migrate
```

Follow the [CLI guide](https://zonastery.github.io/bursar/docs/cli) to
provision separate operator and application logins. In a development database,
create a test tenant and publish the packaged starter in one step.

```bash
export BURSAR_OPERATOR_DATABASE_URL=postgresql://bursar_ops@db.example.com/bursar
export DATABASE_URL=postgresql://bursar_app@db.example.com/bursar
export BURSAR_TENANT_ID=018f7f5f-7b4a-7000-8000-000000000001
export BURSAR_PROVIDER_ENVIRONMENT=test
bursar config init bursar.yaml
bursar tenant bootstrap acme bursar.yaml
```

Keep the operator and migration credentials out of the application. The
starter grants 20 credits on signup and charges 2 for an export. Choose one
SDK below. A fresh account ends with 18 credits. Replaying the same events
leaves that balance unchanged.

### Python

```python
import os
from bursar import Bursar, PostgresStore, UsageMetrics

with PostgresStore(
    os.environ["DATABASE_URL"],
    tenant_id=os.environ["BURSAR_TENANT_ID"],
    provider_environment="test",
) as store:
    sdk = Bursar(credit_store=store)
    account_id = "11111111-1111-4111-8111-111111111111"
    sdk.accounts.on_account_created(account_id, event_key="signup:11111111")
    charge = sdk.credits.deduct(
        account_id, UsageMetrics(operation="export_report"), idempotency_key="export:42"
    )
    print(charge.balance_after)
```

### TypeScript

On Node.js 22 or newer, run `npm install @zonastery/bursar pg`.

```ts
import { Bursar, PostgresStore } from "@zonastery/bursar";

const store = new PostgresStore({
  postgres: process.env.DATABASE_URL!,
  tenantId: process.env.BURSAR_TENANT_ID!,
  providerEnvironment: "test",
});
try {
  const sdk = new Bursar({ creditStore: store });
  const accountId = "11111111-1111-4111-8111-111111111111";
  await sdk.accounts.onAccountCreated({
    accountId,
    eventKey: "signup:11111111",
  });
  const charge = await sdk.credits.deduct(
    accountId,
    { operation: "export_report" },
    { idempotencyKey: "export:42" },
  );
  console.log(charge.balanceAfter.toString());
} finally {
  await store.close();
}
```

### Go

On Go 1.27.4 or newer, install the versioned module.

```bash
go get github.com/Zonastery/bursar/golang/v3
```

```go
package main

import (
	"context"
	"log"
	"os"

	bursar "github.com/Zonastery/bursar/golang/v3"
)

func main() {
	ctx := context.Background()
	store, err := bursar.NewPostgresStore(ctx, os.Getenv("DATABASE_URL"), bursar.PostgresStoreOptions{
		TenantID:            os.Getenv("BURSAR_TENANT_ID"),
		ProviderEnvironment: bursar.ProviderEnvironmentTest,
	})
	if err != nil {
		log.Fatal(err)
	}
	defer store.Close()
	sdk, err := bursar.New(bursar.Options{CreditStore: store})
	if err != nil {
		log.Fatal(err)
	}
	accountID := "11111111-1111-4111-8111-111111111111"
	_, err = sdk.Accounts.OnAccountCreated(ctx, bursar.AccountCreatedInput{
		AccountID: accountID, EventKey: "signup:11111111",
	})
	if err != nil {
		log.Fatal(err)
	}
	charge, err := sdk.Credits.DeductUsage(ctx, accountID,
		bursar.UsageMetrics{Operation: "export_report"},
		bursar.PricedUsageOptions{IdempotencyKey: "export:42"},
	)
	if err != nil {
		log.Fatal(err)
	}
	log.Println(charge.BalanceAfter)
}
```

See the [quickstart](https://zonastery.github.io/bursar/docs/quickstart) for
ledger verification and the [Google ADK guide](https://zonastery.github.io/bursar/docs/guides/google-adk)
for the optional adapter.

## SDK structure

The three SDKs group operations by responsibility. Start with the tenant-bound
`Bursar` facade. Use the runtime when the application also needs startup checks,
outbox delivery or managed storage connections.

| Service    | Responsibility                                                     |
| ---------- | ------------------------------------------------------------------ |
| `accounts` | Apply the default plan and eligible signup grants once per account |
| `catalog`  | Read revisions, publish pricing and manage rollouts                |
| `credits`  | Post adjustments, charge usage, manage leases and read receipts    |
| `billing`  | Process verified provider events and manage financial records      |
| `commerce` | Handle checkout, subscription changes and auto-recharge            |

Bursar includes Stripe, Dodo Payments and [Paddle Billing](https://zonastery.github.io/bursar/docs/guides/subscription-integration#use-paddle-billing) adapters for all three SDKs.

Billing requires a billing store. Commerce also requires provider configuration.
Use `require_billing()` and `require_commerce()` in Python, `requireBilling()`
and `requireCommerce()` in TypeScript, or `RequireBilling()` and
`RequireCommerce()` in Go to check these optional services.

## Pricing

Here is the starter configuration used above. Add measures, rate cards,
allowances and offers as needed, then validate and publish the revision
with the [catalog commands](https://zonastery.github.io/bursar/docs/cli).

```yaml
version: 1
catalog: { default_plan: free }
credits: { on_signup: "20" }
pricing:
  operations:
    export_report:
      charge: { type: flat, amount: "2" }
plans:
  free:
    display_name: Free
    allowed_operations: [export_report]
```

## Documentation

The full documentation — concepts, guides, CLI, and API references — is at
[https://zonastery.github.io/bursar/](https://zonastery.github.io/bursar/).

- [Python package](python/README.md) — `bursar` on PyPI
- [TypeScript and JavaScript package](javascript/README.md) — `@zonastery/bursar` on npm
- [Go package](docs/docs/go-api/index.mdx) — core SDK plus the optional Google ADK module
- [Build a prepaid credit system for AI SaaS](https://zonastery.github.io/bursar/docs/guides/ai-saas-credits)
- [Show Google ADK run and session costs in assistant-ui](https://zonastery.github.io/bursar/docs/guides/google-adk#show-costs-in-assistant-ui)
- [Changelog](CHANGELOG.md)
- [Citation metadata](CITATION.cff)
- [Contributing](CONTRIBUTING.md)

## Agent-readable documentation

Bursar publishes the same maintained documentation in formats designed for
coding agents and retrieval systems:

- [`llms.txt`](https://zonastery.github.io/bursar/llms.txt) — ordered map of the canonical documentation
- [`llms-full.txt`](https://zonastery.github.io/bursar/llms-full.txt) — complete documentation corpus
- [Bursar Agent Skill](https://zonastery.github.io/bursar/docs/agent-skills) — install with `npx skills add zonastery/bursar@bursar`
- [Context7](https://context7.com/zonastery/bursar) and [DeepWiki](https://deepwiki.com/Zonastery/bursar) — external indexes

When an indexed answer and an installed package disagree, use the documentation
for the installed version or the matching release tag as the source of truth.

## License

AGPL-3.0. See [LICENSE](LICENSE).
