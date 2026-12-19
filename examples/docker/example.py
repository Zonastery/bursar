"""Replayable signup and export against the disposable Compose database."""

import os
from decimal import Decimal

from bursar import Bursar, PostgresStore, UsageMetrics

with PostgresStore(
    os.environ["DATABASE_URL"],
    tenant_id=os.environ["BURSAR_TENANT_ID"],
    provider_environment="test",
) as store:
    sdk = Bursar(credit_store=store)
    account = "11111111-1111-4111-8111-111111111111"
    sdk.accounts.on_account_created(account, event_key="signup:11111111")
    before = sdk.credits.get_balance(account).balance
    charge = sdk.credits.deduct(
        account, UsageMetrics(operation="export_report"), idempotency_key="export:42"
    )
    assert charge.balance_after == Decimal(18)
    assert sdk.credits.get_balance(account).balance == Decimal(18)
    print(f"Balance before export: {before}; after export: {charge.balance_after}")
