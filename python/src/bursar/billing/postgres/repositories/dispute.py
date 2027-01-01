from __future__ import annotations

import json

from bursar.billing.contracts import BillingDisputeUpsert
from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import require_mapping_row, validate_non_empty
from bursar.errors import StoreError


class BillingDisputeRepository:
    """Repository for billing dispute operations.

    All methods call Postgres via raw SQL queries through the query function.
    """

    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def upsert(self, input: BillingDisputeUpsert, payment_id: str) -> str:
        validate_non_empty(input.provider, "provider")
        validate_non_empty(input.provider_dispute_id, "provider_dispute_id")
        validate_non_empty(payment_id, "payment_id")
        rows = self._execute(
            "SELECT bursar.upsert_billing_dispute(%s,%s,%s::uuid,%s,%s,%s::jsonb,%s) AS outcome",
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
        outcome = require_mapping_row(rows, "BillingDisputeRepository.upsert").get("outcome")
        if outcome not in {"dispute_recorded", "dispute_clawback", "dispute_restored", "dispute_grant_not_found"}:
            raise StoreError("BillingDisputeRepository.upsert: unexpected outcome")
        return str(outcome)
