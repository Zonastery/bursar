from __future__ import annotations

from typing import Literal

from bursar.billing.postgres.repositories.schemas import BillingOfferRow
from bursar.billing.types import BillingGrantResult, BillingOfferResult
from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import unwrap_jsonb, validate_non_empty, validate_row
from bursar.errors import StoreError


class BillingOfferRepository:
    """Resolve provider references to revision-pinned catalog offers."""

    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def resolve_by_price(
        self,
        provider: str,
        price_id: str | None,
        product_id: str | None,
        account_id: str | None = None,
        intent_id: str | None = None,
        lookup_key: str | None = None,
    ) -> BillingOfferResult | None:
        lookup_type = "price_id" if price_id else "product_id" if product_id else "subscription"
        return self._resolve(
            provider, lookup_type, price_id or product_id or lookup_key, "resolve_by_price", account_id, intent_id
        )

    def resolve_by_lookup(self, provider: str, lookup_key: str) -> BillingOfferResult | None:
        return self._resolve(provider, "subscription", lookup_key, "resolve_by_lookup")

    def _resolve(
        self,
        provider: str,
        lookup_type: Literal["price_id", "product_id", "subscription"],
        lookup_value: str | None,
        operation: str,
        account_id: str | None = None,
        intent_id: str | None = None,
    ) -> BillingOfferResult | None:
        validate_non_empty(provider, "provider")
        if lookup_value is None or not lookup_value.strip():
            return None

        context = f"BillingOfferRepository.{operation}"
        rows = self._execute(
            "SELECT * FROM bursar.resolve_catalog_offer(%s, %s, %s, %s::uuid, %s::uuid)",
            [provider, lookup_type, lookup_value, account_id, intent_id],
        )
        if len(rows) > 1:
            raise StoreError(
                f"{context}: expected at most one offer",
                details={"row_count": len(rows)},
            )
        raw_offer = unwrap_jsonb(rows)
        if raw_offer is None:
            return None
        result = validate_row(BillingOfferRow, raw_offer, context)
        grant = None
        if result.cycle_grant_amount is not None and result.cycle_grant_bucket_key is not None:
            grant = BillingGrantResult(
                mode="cycle_grant",
                credits=result.cycle_grant_amount,
                bucket=result.cycle_grant_bucket_key,
                replace_prior=result.cycle_grant_renewal == "replace_previous",
            )
        return BillingOfferResult(
            offer_id=str(result.id),
            offer_key=result.offer_key,
            plan_id=str(result.plan_id),
            plan=result.plan_key,
            interval=result.billing_unit,
            interval_count=result.billing_count,
            grant=grant,
        )
