"""One public API step in the shared personal receipt contract."""

import os
from datetime import datetime
from decimal import Decimal

from bursar import Bursar, IdempotencyConflictError, InsufficientCreditsError
from bursar.credits.postgres.store import PostgresStore
from bursar.credits.service_types import ReserveOptions, SettleOptions
from bursar.credits.types import CreditMetadata
from bursar.metrics import UsageMetrics

with PostgresStore(
    os.environ["DATABASE_URL"],
    tenant_id=os.environ["BURSAR_TENANT_ID"],
    provider_environment="test",
) as store:
    sdk = Bursar(credit_store=store)
    sdk.catalog.load()
    phase = os.environ["PARITY_PHASE"]
    metrics = UsageMetrics(
        operation="completion",
        measures={
            "tokens": Decimal("1.0"),
            "large": Decimal(9007199254740993),
            "fraction": Decimal("1.24" if phase == "conflict" else "1.230"),
        },
        dimensions={"enabled": True},
    )
    user = os.environ["PERSONAL_USER_ID"]
    meta = CreditMetadata(
        trace_id="0123456789abcdef0123456789abcdef",
        span_id="0123456789abcdef",
        provider_request_id="request",
        reference_type="job",
        reference_id="42",
        nullable=None,
        nested={"value": None},
        breakdown_total="spoof",
        idempotencyKey="spoof",
    )
    if phase in ("fund", "fund_conflict"):
        # The same instant as midnight UTC in the other two SDKs.
        expiry = "2099-01-01T05:30:00+05:30" if phase == "fund" else "2099-01-02T00:00:00Z"
        try:
            grant = sdk.credits.add_credits(
                user,
                Decimal(10),
                entry_type="purchase",
                idempotency_key="personal:fund",
                metadata=CreditMetadata(reference_type="order", reference_id="42"),
                expires_at=datetime.fromisoformat(expiry),
            )
        except IdempotencyConflictError:
            assert phase == "fund_conflict"
        else:
            assert phase == "fund" and not grant.idempotent
    elif phase == "overdraw":
        try:
            sdk.credits.deduct_credits(user, Decimal(11), idempotency_key="personal:overdraw")
        except InsufficientCreditsError:
            pass
        else:
            raise AssertionError("unfunded debit accepted")
    elif phase == "reserve":
        result = sdk.credits.reserve(
            user,
            metrics,
            ReserveOptions(idempotency_key="personal:reserve", metadata=meta),
        )
        assert result.lease_id
        if os.environ.get("LEASE_ID"):
            assert result.lease_id == os.environ["LEASE_ID"]
    elif phase == "settle":
        result = sdk.credits.settle(
            user,
            os.environ["LEASE_ID"],
            metrics,
            SettleOptions(idempotency_key="personal:settle", metadata=meta),
        )
        assert result.idempotent == (os.environ["EXPECT_REPLAY"] == "1")
    elif phase == "record":
        result = sdk.credits.record_usage(user, metrics, idempotency_key="personal:record", metadata=meta)
        assert result.idempotent == (os.environ["EXPECT_REPLAY"] == "1")
    else:
        try:
            result = sdk.credits.deduct(user, metrics, idempotency_key="personal:debit", metadata=meta)
        except IdempotencyConflictError:
            assert phase == "conflict"
        else:
            assert phase != "conflict"
            assert result.idempotent == (os.environ["EXPECT_REPLAY"] == "1")
            assert result.amount == Decimal(1)
