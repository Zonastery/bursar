from __future__ import annotations

import json
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from bursar.billing.postgres.repositories.schemas import (
    CatalogOfferContextRow,
    PersistedSubscriptionRow,
    SubscriptionRow,
)
from bursar.billing.types import (
    BillingSubscriptionState,
    BillingSubscriptionStatus,
    SubscriptionEntitlementOutcome,
)
from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import (
    optional_mapping_row,
    require_boolean_result,
    require_identifier_result,
    require_mapping_row,
    validate_row,
)
from bursar.errors import StoreError


def _subscription_with_offer(source: str) -> str:
    # Sources are fixed internal RPC expressions, never caller input.
    return (
        "SELECT s.*, offer.offer_key, offer.plan_id, offer.plan_key, offer.billing_unit, "  # noqa: S608
        "offer.billing_count, offer.cycle_grant_amount FROM " + source + " s "
        "LEFT JOIN LATERAL bursar.get_catalog_offer_context(s.offer_id, s.catalog_revision_id) offer ON true"
    )


class BillingSubscriptionRepository:
    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def upsert(self, state: BillingSubscriptionState) -> None:
        provider = state.provider
        provider_subscription_id = state.provider_subscription_id
        user_id = state.user_id
        provider_customer_id = state.provider_customer_id
        offer_id = state.offer_id

        existing = self._execute(
            "SELECT * FROM bursar.get_billing_subscription_by_provider(%s,%s)",
            [provider, provider_subscription_id],
        )
        existing_row = optional_mapping_row(existing, "BillingSubscriptionRepository.upsert.existing")
        existing_subscription = (
            self._persisted(existing_row, "BillingSubscriptionRepository.upsert.existing")
            if existing_row is not None
            else None
        )
        if provider_customer_id is None and existing_subscription is not None:
            provider_customer_id = existing_subscription.provider_customer_id
        if offer_id is None and existing_subscription is not None:
            offer_id = str(existing_subscription.offer_id)

        offer_key = state.offer_key
        if offer_id is None and offer_key is not None:
            offer_rows = self._execute(
                "SELECT * FROM bursar.resolve_active_catalog_offer(%s)",
                [offer_key],
            )
            offer_row = optional_mapping_row(offer_rows, "BillingSubscriptionRepository.upsert.offer")
            if offer_row is not None:
                try:
                    offer_id = str(UUID(str(offer_row.get("id"))))
                except (AttributeError, TypeError, ValueError) as error:
                    raise StoreError(
                        "BillingSubscriptionRepository.upsert.offer: malformed offer identifier",
                        cause=error,
                    ) from error

        if not user_id or not offer_id:
            raise ValueError("subscription.upsert: subject, provider, subscription, and offer are required")

        rows = self._execute(
            "SELECT bursar.upsert_billing_subscription("
            "%s::uuid,%s,%s,%s,%s::uuid,%s::bursar.billing_subscription_status,"
            "%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s::uuid) AS id",
            [
                user_id,
                provider,
                provider_subscription_id,
                provider_customer_id,
                offer_id,
                state.status,
                state.current_period_start,
                state.current_period_end,
                state.cancel_at_period_end,
                json.dumps(state.metadata or {}),
                state.trial_end,
                state.cancel_at,
                state.ended_at,
                state.provider_updated_at,
                state.grace_ends_at,
                state.billing_event_id,
            ],
        )
        if len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get("id", object()) is None:
            raise StoreError(
                "A blocking subscription already exists", details={"reason": "blocking_subscription_conflict"}
            )
        require_identifier_result(rows, "id", "BillingSubscriptionRepository.upsert")

    @staticmethod
    def _persisted(row: dict[str, Any], context: str) -> PersistedSubscriptionRow:
        return validate_row(
            PersistedSubscriptionRow,
            {
                "id": row.get("id"),
                "subject_id": row.get("subject_id"),
                "provider": row.get("provider"),
                "provider_subscription_id": row.get("provider_subscription_id"),
                "provider_customer_id": row.get("provider_customer_id"),
                "offer_id": row.get("offer_id"),
                "catalog_revision_id": row.get("catalog_revision_id"),
                "status": row.get("status"),
                "current_period_start": row.get("current_period_start"),
                "current_period_end": row.get("current_period_end"),
                "trial_end": row.get("trial_end"),
                "cancel_at": row.get("cancel_at"),
                "ended_at": row.get("ended_at"),
                "cancel_at_period_end": row.get("cancel_at_period_end"),
                "grace_ends_at": row.get("grace_ends_at"),
                "grace_expired_at": row.get("grace_expired_at"),
                "provider_updated_at": row.get("provider_updated_at"),
                "metadata": row.get("metadata"),
            },
            context,
        )

    def _offer_context(self, row: PersistedSubscriptionRow, context: dict[str, Any]) -> CatalogOfferContextRow:
        if context.get("offer_key") is None:
            raise StoreError(
                "billing subscription offer context is missing",
                details={
                    "offer_id": str(row.offer_id),
                    "catalog_revision_id": str(row.catalog_revision_id),
                },
            )
        return validate_row(
            CatalogOfferContextRow,
            {
                "offer_key": context.get("offer_key"),
                "plan_id": context.get("plan_id"),
                "plan_key": context.get("plan_key"),
                "billing_unit": context.get("billing_unit"),
                "billing_count": context.get("billing_count"),
                "cycle_grant_amount": context.get("cycle_grant_amount"),
            },
            "BillingSubscriptionRepository.offer_context",
        )

    def _map(self, row: PersistedSubscriptionRow, raw: dict[str, Any]) -> SubscriptionRow:
        context = self._offer_context(row, raw)
        return validate_row(
            SubscriptionRow,
            {
                "id": row.id,
                "user_id": row.subject_id,
                "provider": row.provider,
                "provider_subscription_id": row.provider_subscription_id,
                "provider_customer_id": row.provider_customer_id,
                "offer_id": row.offer_id,
                "offer_key": context.offer_key,
                "plan_id": context.plan_id,
                "plan": context.plan_key,
                "cycle_grant_amount": context.cycle_grant_amount,
                "status": row.status,
                "current_period_start": row.current_period_start,
                "current_period_end": row.current_period_end,
                "trial_end": row.trial_end,
                "cancel_at": row.cancel_at,
                "ended_at": row.ended_at,
                "cancel_at_period_end": row.cancel_at_period_end,
                "interval": context.billing_unit,
                "interval_count": context.billing_count,
                "grace_ends_at": row.grace_ends_at,
                "grace_expired_at": row.grace_expired_at,
                "provider_updated_at": row.provider_updated_at,
                "metadata": row.metadata,
            },
            "BillingSubscriptionRepository",
        )

    def get(self, provider: str, provider_subscription_id: str) -> SubscriptionRow | None:
        rows = self._execute(
            _subscription_with_offer("bursar.get_billing_subscription_by_provider(%s,%s)"),
            [provider, provider_subscription_id],
        )
        row = optional_mapping_row(rows, "BillingSubscriptionRepository.get")
        return None if row is None else self._map(self._persisted(row, "BillingSubscriptionRepository.get"), row)

    def get_user_subscription(self, user_id: str, statuses: list[str] | None = None) -> SubscriptionRow | None:
        rows = self._execute(
            _subscription_with_offer("bursar.list_billing_subscriptions(%s::uuid)")
            + " WHERE s.status::text = ANY(%s::text[]) ORDER BY CASE WHEN s.status::text IN "
            "('canceled','expired','incomplete_expired') THEN 1 ELSE 0 END, "
            "s.provider_updated_at DESC, s.id DESC LIMIT 1",
            [user_id, statuses if statuses is not None else ["active", "trialing"]],
        )
        row = optional_mapping_row(rows, "BillingSubscriptionRepository.get_user_subscription")
        return (
            None
            if row is None
            else self._map(self._persisted(row, "BillingSubscriptionRepository.get_user_subscription"), row)
        )

    def get_user_subscriptions(self, user_id: str) -> list[SubscriptionRow]:
        rows = self._execute(
            _subscription_with_offer("bursar.list_billing_subscriptions(%s::uuid)") + " ORDER BY s.created_at, s.id",
            [user_id],
        )
        if any(not isinstance(row, dict) for row in rows):
            raise StoreError("BillingSubscriptionRepository.get_user_subscriptions: expected object rows")
        return [
            self._map(self._persisted(row, "BillingSubscriptionRepository.get_user_subscriptions"), row)
            for row in rows
            if isinstance(row, dict)
        ]

    def list_expired_grace_subscriptions(self, now: datetime, limit: int = 100) -> list[SubscriptionRow]:
        rows = self._execute(
            _subscription_with_offer("bursar.list_expired_grace_subscriptions(%s::timestamptz,%s)")
            + " ORDER BY s.grace_ends_at, s.id",
            [now, limit],
        )
        if any(not isinstance(row, dict) for row in rows):
            raise StoreError("BillingSubscriptionRepository.list_expired_grace_subscriptions: expected object rows")
        return [
            self._map(self._persisted(row, "BillingSubscriptionRepository.list_expired_grace_subscriptions"), row)
            for row in rows
            if isinstance(row, dict)
        ]

    def reconcile_entitlement(
        self,
        subject_id: str,
        subscription_id: str,
        billing_event_id: str,
        expected_status: BillingSubscriptionStatus,
        expected_provider_updated_at: str,
        plan_assigned_at: datetime | str | None,
        apply_entitlement: bool,
        reason: str,
    ) -> SubscriptionEntitlementOutcome:
        rows = self._execute(
            "SELECT bursar.reconcile_subscription_entitlement("
            "%s::uuid,%s::uuid,%s::uuid,%s::bursar.billing_subscription_status,"
            "%s::timestamptz,%s::timestamptz,%s,%s) AS outcome",
            [
                subject_id,
                subscription_id,
                billing_event_id,
                expected_status.value,
                expected_provider_updated_at,
                plan_assigned_at,
                apply_entitlement,
                reason,
            ],
        )
        context = "BillingSubscriptionRepository.reconcile_entitlement"
        outcome = require_mapping_row(rows, context).get("outcome")
        if outcome not in {"applied", "revoked", "preserved", "stale"}:
            raise StoreError(
                f"{context}: unexpected reconciliation outcome",
                indeterminate=True,
                details={"context": context, "outcome": outcome},
            )
        return cast("SubscriptionEntitlementOutcome", outcome)

    def expire_grace_period(
        self,
        subject_id: str,
        subscription_id: str,
        expected_grace_ends_at: str,
        expired_at: str,
    ) -> bool:
        rows = self._execute(
            "SELECT bursar.expire_subscription_grace_period("
            "%s::uuid,%s::uuid,%s::timestamptz,%s::timestamptz) AS expired",
            [subject_id, subscription_id, expected_grace_ends_at, expired_at],
        )
        return require_boolean_result(rows, "expired", "BillingSubscriptionRepository.expire_grace_period")
