from __future__ import annotations

import json

from bursar.billing.contracts import BillingDisputeUpsert
from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import require_identifier_result, validate_non_empty


class BillingDisputeRepository:
    """Repository for billing dispute operations.

    All methods call Postgres via raw SQL queries through the query function.
    """

    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def upsert(self, input: BillingDisputeUpsert, payment_id: str) -> None:
        validate_non_empty(input.provider, "provider")
        validate_non_empty(input.provider_dispute_id, "provider_dispute_id")
        validate_non_empty(payment_id, "payment_id")
        rows = self._execute(
            "SELECT bursar.upsert_billing_dispute(%s,%s,%s::uuid,%s,%s,%s::jsonb,%s) AS id",
            [
                input.provider,
                input.provider_dispute_id,
                payment_id,
                input.status,
                input.reason,
                json.dumps(input.metadata or {}),
                input.provider_updated_at,
            ],
        )
        require_identifier_result(rows, "id", "BillingDisputeRepository.upsert")
