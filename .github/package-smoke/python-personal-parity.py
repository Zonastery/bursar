"""One public API step in the shared personal receipt contract."""

import os
from decimal import Decimal

from bursar import Bursar, IdempotencyConflictError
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
    sdk.load_catalog()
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
    if phase == "reserve":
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
        result = sdk.credits.record_usage(
            user, metrics, idempotency_key="personal:record", metadata=meta
        )
        assert result.idempotent == (os.environ["EXPECT_REPLAY"] == "1")
    else:
        try:
            result = sdk.credits.deduct(
                user, metrics, idempotency_key="personal:debit", metadata=meta
            )
        except IdempotencyConflictError:
            assert phase == "conflict"
        else:
            assert phase != "conflict"
            assert result.idempotent == (os.environ["EXPECT_REPLAY"] == "1")
            assert result.amount == Decimal(1)
