from __future__ import annotations

from typing import Literal

from bursar.billing.postgres.repositories.schemas import BillingTopupRow
from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import unwrap_jsonb, validate_non_empty, validate_row
from bursar.errors import StoreError


class BillingTopupRepository:
    """Resolve provider references to active catalog top-ups."""

    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def resolve_by_price(
        self,
        provider: str,
        price_id: str | None,
        product_id: str | None,
        checkout_intent_id: str | None = None,
        subject_id: str | None = None,
        provider_payment_id: str | None = None,
        recharge_attempt_id: str | None = None,
        billing_event_id: str | None = None,
        lookup_key: str | None = None,
    ) -> BillingTopupRow | None:
        lookup_type = "price_id" if price_id is not None else "product_id" if product_id is not None else "one_time"
        return self._resolve(
            provider,
            lookup_type,
            price_id or product_id or lookup_key,
            "resolve_by_price",
            checkout_intent_id,
            subject_id,
            provider_payment_id,
            recharge_attempt_id,
            billing_event_id,
        )

    def resolve_by_lookup(self, provider: str, lookup_key: str) -> BillingTopupRow | None:
        return self._resolve(provider, "one_time", lookup_key, "resolve_by_lookup")

    def _resolve(
        self,
        provider: str,
        lookup_type: Literal["price_id", "product_id", "one_time"],
        lookup_value: str | None,
        operation: str,
        checkout_intent_id: str | None = None,
        subject_id: str | None = None,
        provider_payment_id: str | None = None,
        recharge_attempt_id: str | None = None,
        billing_event_id: str | None = None,
    ) -> BillingTopupRow | None:
        validate_non_empty(provider, "provider")
        if lookup_value is None or not lookup_value.strip():
            return None

        context = f"BillingTopupRepository.{operation}"
        purchase = bool(provider_payment_id and subject_id)
        rows = self._execute(
            "SELECT * FROM bursar.resolve_catalog_topup(%s, %s, %s, %s::uuid, %s, %s::uuid, %s::uuid, %s::uuid)",
            [
                provider,
                lookup_type,
                lookup_value,
                subject_id if purchase else None,
                provider_payment_id if purchase else None,
                checkout_intent_id if purchase else None,
                recharge_attempt_id if purchase else None,
                billing_event_id if purchase else None,
            ],
        )
        if len(rows) > 1:
            raise StoreError(
                f"{context}: expected at most one top-up",
                details={"row_count": len(rows)},
            )
        raw_topup = unwrap_jsonb(rows)
        if raw_topup is None:
            return None
        return validate_row(BillingTopupRow, raw_topup, context)
