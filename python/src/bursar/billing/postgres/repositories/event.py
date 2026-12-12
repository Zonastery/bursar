from __future__ import annotations

from bursar.billing.postgres.repositories.schemas import BillingEventRow
from bursar.billing.types import BillingEventClaim
from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import (
    require_boolean_result,
    require_mapping_row,
    validate_non_empty,
    validate_row,
)


class BillingEventRepository:
    """Repository for billing event lifecycle operations.

    All methods call Postgres via raw SQL queries through the query function.
    Mutation RPCs are fail-closed: a missing or malformed result raises
    :class:`~bursar.errors.StoreError`.
    """

    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def claim(
        self,
        provider: str,
        event_id: str,
        event_type: str,
        metadata: str,
    ) -> BillingEventClaim:
        """Claim a billing event for processing (idempotent).

        Args:
            provider: The billing provider identifier.
            event_id: The provider event ID.
            event_type: The event type string.
            metadata: JSON metadata string.

        Returns:
            The explicit lifecycle result returned by Postgres.
        """
        validate_non_empty(provider, "provider")
        validate_non_empty(event_id, "event_id")
        rows = self._execute(
            "SELECT * FROM bursar.claim_billing_event(%s, %s, %s, %s::jsonb)",
            [provider, event_id, event_type, metadata],
        )
        context = "BillingEventRepository.claim"
        result = validate_row(BillingEventRow, require_mapping_row(rows, context), context, indeterminate=True)
        return BillingEventClaim(
            status=result.status,
            claim_token=str(result.claim_token) if result.claim_token is not None else None,
            billing_event_id=(
                str(result.event_id)
                if result.event_id is not None
                and result.status in {"claimed", "idempotency_conflict", "max_retries_exceeded"}
                else None
            ),
        )

    def complete(self, provider: str, event_id: str, claim_token: str) -> bool:
        """Mark a billing event as completed.

        Args:
            provider: The billing provider identifier.
            event_id: The provider event ID.
        """
        rows = self._execute(
            "SELECT bursar.finish_billing_event(%s, %s, %s::uuid, 'completed') AS completed",
            [provider, event_id, claim_token],
        )
        return require_boolean_result(rows, "completed", "BillingEventRepository.complete")

    def fail(self, provider: str, event_id: str, claim_token: str, error: str | None = None) -> bool:
        """Mark a billing event as failed.

        Args:
            provider: The billing provider identifier.
            event_id: The provider event ID.
        """
        rows = self._execute(
            "SELECT bursar.finish_billing_event(%s, %s, %s::uuid, 'failed', %s) AS failed",
            [provider, event_id, claim_token, error],
        )
        return require_boolean_result(rows, "failed", "BillingEventRepository.fail")
