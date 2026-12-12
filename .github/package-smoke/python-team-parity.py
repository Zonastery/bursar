"""One step in the mixed-runtime team receipt contract."""

import os
from decimal import Decimal

from bursar import Bursar, IdempotencyConflictError, OperationNotAllowedError
from bursar.credits.postgres.store import PostgresStore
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
        operation="completion_alternate"
        if phase == "conflict_operation"
        else "completion",
        measures={
            "tokens": Decimal(phase == "paid"),
            "large": Decimal(9007199254740993),
            "fraction": Decimal("1.24" if phase == "conflict" else "1.23"),
        },
        dimensions={"enabled": True},
    )
    key = (
        "parity:paid"
        if phase == "paid"
        else "parity:denied"
        if phase == "denied"
        else "parity:js-free"
        if phase == "jsfree"
        else "parity:free"
    )
    try:
        result = sdk.credits.deduct_team(
            os.environ["TEAM_ID"],
            os.environ["OTHER_MEMBER_ID"]
            if phase == "conflict_member"
            else os.environ["MEMBER_ID"],
            metrics,
            idempotency_key=key,
            metadata=CreditMetadata(
                trace_id="0123456789abcdef0123456789abcdef",
                span_id="0123456789abcdef",
                provider_request_id="request",
                reference_type="job",
                reference_id="42",
                nullable=None,
                nested={"value": None},
                breakdown_total="spoof",
                idempotencyKey="spoof",
            ),
        )
    except (IdempotencyConflictError, OperationNotAllowedError) as error:
        assert isinstance(
            error,
            IdempotencyConflictError
            if phase.startswith("conflict")
            else OperationNotAllowedError
            if phase == "denied"
            else (),
        )
    else:
        assert not phase.startswith("conflict") and phase != "denied"
        assert result.idempotent == (os.environ["EXPECT_REPLAY"] == "1")
        assert result.amount == Decimal(1 if phase == "paid" else 0)
        assert result.team_balance_after == Decimal(4 if phase == "paid" else 5)
