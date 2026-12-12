from __future__ import annotations

import json
from datetime import datetime
from typing import Any, cast

from bursar.billing.postgres.repositories.schemas import (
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
        "LEFT JOIN bursar.catalog_offer_context AS offer USING (offer_id, catalog_revision_id)"
    )


class BillingSubscriptionRepository:
    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def upsert(self, state: BillingSubscriptionState) -> None:
        if not state.user_id or not state.provider or not state.provider_subscription_id:
            raise ValueError("subscription.upsert: subject, provider and subscription are required")

        rows = self._execute(
            "SELECT bursar.upsert_billing_subscription("
            "%s::uuid,%s,%s,%s,%s::uuid,%s::bursar.billing_subscription_status,"
            "%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s::uuid,%s) AS id",
            [
                state.user_id,
                state.provider,
                state.provider_subscription_id,
                state.provider_customer_id,
                state.offer_id,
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
                state.offer_key,
            ],
        )
        if len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get("id", object()) is None:
            raise StoreError(
                "A blocking subscription already exists", details={"reason": "blocking_subscription_conflict"}
            )
        require_identifier_result(rows, "id", "BillingSubscriptionRepository.upsert")

    @staticmethod
    def _parse(row: dict[str, Any]) -> SubscriptionRow:
        # A failed LEFT JOIN must not make a persisted subscription disappear.
        if row.get("offer_key") is None:
            persisted = validate_row(PersistedSubscriptionRow, row, "BillingSubscriptionRepository")
            raise StoreError(
                "billing subscription offer context is missing",
                details={
                    "offer_id": str(persisted.offer_id),
                    "catalog_revision_id": str(persisted.catalog_revision_id),
                },
            )
        return validate_row(SubscriptionRow, row, "BillingSubscriptionRepository")

    def get(self, provider: str, provider_subscription_id: str) -> SubscriptionRow | None:
        rows = self._execute(
            _subscription_with_offer("bursar.list_billing_subscriptions(NULL::uuid, %s,%s)"),
            [provider, provider_subscription_id],
        )
        row = optional_mapping_row(rows, "BillingSubscriptionRepository.get")
        return None if row is None else self._parse(row)

    def get_user_subscription(self, user_id: str, statuses: list[str] | None = None) -> SubscriptionRow | None:
        rows = self._execute(
            _subscription_with_offer("bursar.list_billing_subscriptions(%s::uuid)")
            + " WHERE s.status::text = ANY(%s::text[]) ORDER BY CASE WHEN s.status::text IN "
            "('canceled','expired','incomplete_expired') THEN 1 ELSE 0 END, "
            "s.provider_updated_at DESC, s.id DESC LIMIT 1",
            [user_id, statuses if statuses is not None else ["active", "trialing"]],
        )
        row = optional_mapping_row(rows, "BillingSubscriptionRepository.get_user_subscription")
        return None if row is None else self._parse(row)

    def get_user_subscriptions(self, user_id: str) -> list[SubscriptionRow]:
        rows = self._execute(
            _subscription_with_offer("bursar.list_billing_subscriptions(%s::uuid)") + " ORDER BY s.created_at, s.id",
            [user_id],
        )
        if any(not isinstance(row, dict) for row in rows):
            raise StoreError("BillingSubscriptionRepository.get_user_subscriptions: expected object rows")
        return [self._parse(row) for row in rows]

    def list_expired_grace_subscriptions(self, now: datetime, limit: int = 100) -> list[SubscriptionRow]:
        rows = self._execute(
            _subscription_with_offer("bursar.list_expired_grace_subscriptions(%s::timestamptz,%s)")
            + " ORDER BY s.grace_ends_at, s.id",
            [now, limit],
        )
        if any(not isinstance(row, dict) for row in rows):
            raise StoreError("BillingSubscriptionRepository.list_expired_grace_subscriptions: expected object rows")
        return [self._parse(row) for row in rows]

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
