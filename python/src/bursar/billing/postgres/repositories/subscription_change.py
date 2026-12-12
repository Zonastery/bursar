"""Strict persistence boundary for durable subscription offer transitions."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from bursar.billing.contracts import BillingSubscriptionChangeUpdate
from bursar.billing.postgres.repositories.schemas import ProjectedRow
from bursar.billing.types import (
    BillingOfferInterval,
    BillingSubscriptionChange,
    BillingSubscriptionChangeInput,
    BillingSubscriptionOfferContext,
)
from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import (
    optional_mapping_row,
    require_boolean_result,
    require_mapping_row,
    validate_row,
)
from bursar.errors import StoreError
from bursar.shared.diagnostics import optional_bounded_diagnostic_message

_ChangeState = Literal["awaiting_payment", "scheduled", "applied", "failed", "canceled"]
_EffectiveBehavior = Literal["immediate", "renewal"]
_ProrationBehavior = Literal["provider_default", "invoice_immediately", "none"]
_OpenError = Literal[
    "invalid_request",
    "missing_subscription",
    "invalid_target_offer",
    "offer_unavailable",
    "idempotency_conflict",
    "open_change_exists",
]


class _OpenChangeResult(ProjectedRow):
    id: int | None = Field(default=None, gt=0)
    state: _ChangeState | None = None
    error_code: _OpenError | None = None
    created: bool

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        succeeded = self.error_code is None
        if succeeded != (self.id is not None and self.state is not None):
            raise ValueError("subscription-change result has inconsistent success fields")
        return self


class _ChangeRow(ProjectedRow):
    id: int = Field(gt=0)
    subscription_id: UUID
    from_offer_id: UUID
    from_catalog_revision_id: UUID
    to_offer_id: UUID
    to_catalog_revision_id: UUID
    effective_at: AwareDatetime | None
    effective_behavior: _EffectiveBehavior
    state: _ChangeState
    proration_behavior: _ProrationBehavior
    idempotency_key: str = Field(min_length=1)
    region: str | None = None
    quote_fingerprint: str | None = None
    provider_operation_id: str | None = Field(min_length=1)
    error_message: str | None = Field(min_length=1, max_length=8192)


class _OfferContextRow(ProjectedRow):
    side: Literal["from", "to"]
    offer_id: UUID
    offer_key: str = Field(min_length=1)
    plan_id: UUID
    plan_key: str = Field(min_length=1)
    billing_unit: Literal["day", "week", "month", "year"]
    billing_count: int = Field(gt=0)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _public_context(row: _OfferContextRow) -> BillingSubscriptionOfferContext:
    return BillingSubscriptionOfferContext(
        offer_id=str(row.offer_id),
        offer_key=row.offer_key,
        plan_id=str(row.plan_id),
        plan=row.plan_key,
        interval=BillingOfferInterval(row.billing_unit),
        interval_count=row.billing_count,
    )


class BillingSubscriptionChangeRepository:
    """Persist and validate provider-neutral subscription offer changes."""

    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def create(
        self,
        subscription_id: str,
        input: BillingSubscriptionChangeInput,
    ) -> BillingSubscriptionChange:
        rows = self._execute(
            """SELECT (change_record).*, error_code, created FROM bursar.open_subscription_change(
                   %s::uuid,%s::uuid,%s::timestamptz,%s,%s,%s,%s,%s
               )""",
            [
                subscription_id,
                input.to_offer_id,
                input.effective_at,
                input.effective,
                input.idempotency_key,
                input.proration_behavior,
                input.region,
                input.quote_fingerprint,
            ],
        )
        raw = require_mapping_row(rows, "BillingSubscriptionChangeRepository.create")
        result = validate_row(
            _OpenChangeResult,
            raw,
            "BillingSubscriptionChangeRepository.create",
            indeterminate=True,
        )
        if result.error_code is not None:
            raise StoreError(
                f"subscription change rejected: {result.error_code}",
                details={"error_code": result.error_code},
            )
        change = self._parse_change(raw, "BillingSubscriptionChangeRepository.create", indeterminate=True)
        return change.model_copy(update={"created": result.created})

    def find(
        self, provider: str, provider_subscription_id: str, operation_key: str
    ) -> BillingSubscriptionChange | None:
        rows = self._execute(
            "SELECT * FROM bursar.find_billing_subscription_change(%s,%s,%s)",
            [provider, provider_subscription_id, operation_key],
        )
        return self._parse_optional(rows, "BillingSubscriptionChangeRepository.find")

    def get_open(self, provider: str, provider_subscription_id: str) -> BillingSubscriptionChange | None:
        rows = self._execute(
            "SELECT * FROM bursar.find_billing_subscription_change(%s,%s)",
            [provider, provider_subscription_id],
        )
        return self._parse_optional(rows, "BillingSubscriptionChangeRepository.get_open")

    def update(self, id: str, update: BillingSubscriptionChangeUpdate) -> None:
        if update.state is None:
            return
        rows = self._execute(
            "SELECT bursar.advance_subscription_change(%s::bigint,%s,%s,%s) AS advanced",
            [
                id,
                update.state,
                update.provider_operation_id,
                optional_bounded_diagnostic_message(update.error_message),
            ],
        )
        if not require_boolean_result(rows, "advanced", "BillingSubscriptionChangeRepository.update"):
            raise StoreError(
                f"subscription change transition rejected: {id}",
                details={"subscription_change_id": id},
            )

    def _parse_optional(self, rows: list[Any], context: str) -> BillingSubscriptionChange | None:
        raw = optional_mapping_row(rows, context)
        return None if raw is None else self._parse_change(raw, context)

    def _parse_change(
        self, raw: dict[str, Any], context: str, *, indeterminate: bool = False
    ) -> BillingSubscriptionChange:
        row = validate_row(_ChangeRow, raw, context, indeterminate=indeterminate)
        from_offer, to_offer = self._offer_contexts(row, context)
        return BillingSubscriptionChange(
            id=str(row.id),
            subscription_id=str(row.subscription_id),
            from_offer_id=str(row.from_offer_id),
            to_offer_id=str(row.to_offer_id),
            from_offer=_public_context(from_offer),
            to_offer=_public_context(to_offer),
            effective_at=_iso(row.effective_at),
            effective=row.effective_behavior,
            state=row.state,
            proration_behavior=row.proration_behavior,
            idempotency_key=row.idempotency_key,
            region=row.region,
            quote_fingerprint=row.quote_fingerprint,
            provider_operation_id=row.provider_operation_id,
            error_message=row.error_message,
        )

    def _offer_contexts(
        self,
        row: _ChangeRow,
        context: str,
    ) -> tuple[_OfferContextRow, _OfferContextRow]:
        rows = self._execute(
            """SELECT requested.side, offer.offer_id, offer.offer_key, offer.plan_id, offer.plan_key,
                      offer.billing_unit, offer.billing_count
               FROM (
                   VALUES
                       ('from', %s::uuid, %s::uuid),
                       ('to', %s::uuid, %s::uuid)
               ) AS requested(side, offer_id, catalog_revision_id)
               JOIN bursar.catalog_offer_context AS offer USING (offer_id, catalog_revision_id)""",
            [
                row.from_offer_id,
                row.from_catalog_revision_id,
                row.to_offer_id,
                row.to_catalog_revision_id,
            ],
        )
        if len(rows) != 2 or any(not isinstance(candidate, dict) for candidate in rows):
            raise StoreError(
                f"{context}: expected both subscription-change offer contexts",
                details={"subscription_change_id": str(row.id), "row_count": len(rows)},
            )
        parsed = [
            validate_row(_OfferContextRow, candidate, f"{context}.context")
            for candidate in rows
            if isinstance(candidate, dict)
        ]
        by_side = {candidate.side: candidate for candidate in parsed}
        if len(by_side) != 2 or "from" not in by_side or "to" not in by_side:
            raise StoreError(
                f"{context}: duplicate or missing subscription-change offer context",
                details={"subscription_change_id": str(row.id)},
            )
        from_offer = by_side["from"]
        to_offer = by_side["to"]
        if from_offer.offer_id != row.from_offer_id or to_offer.offer_id != row.to_offer_id:
            raise StoreError(
                f"{context}: subscription-change offer context does not match",
                details={"subscription_change_id": str(row.id)},
            )
        return from_offer, to_offer
