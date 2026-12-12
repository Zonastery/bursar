from __future__ import annotations

import json

from bursar.billing.contracts import BillingPaymentUpsert
from bursar.billing.postgres.repositories.schemas import BillingPaymentRow
from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import (
    optional_mapping_row,
    require_identifier_result,
    validate_non_empty,
    validate_row,
)


class BillingPaymentRepository:
    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def upsert(self, input: BillingPaymentUpsert) -> str:
        validate_non_empty(input.provider, "provider")
        validate_non_empty(input.provider_payment_id, "provider_payment_id")
        if not input.user_id:
            raise ValueError("billing payment requires a subject")
        if input.purpose not in {"subscription", "credit_topup"}:
            raise ValueError("billing payment requires a known purpose")
        rows = self._execute(
            "SELECT bursar.upsert_billing_payment("
            "%s::uuid,%s,%s,%s,%s,%s,%s,%s::bursar.billing_payment_status,%s,%s,%s::jsonb,%s::uuid,%s::uuid"
            ") AS id",
            [
                input.user_id,
                input.provider,
                input.provider_payment_id,
                input.amount_minor,
                input.tax_minor,
                input.currency,
                input.purpose,
                input.status,
                input.provider_updated_at,
                input.provider_invoice_id,
                json.dumps(input.metadata or {}),
                input.topup_id,
                input.billing_event_id,
            ],
        )
        return require_identifier_result(rows, "id", "BillingPaymentRepository.upsert")

    def get_for_refund(self, provider: str, provider_payment_id: str) -> BillingPaymentRow | None:
        rows = self._execute(
            "SELECT * FROM bursar.get_billing_payment_by_provider(%s,%s)",
            [provider, provider_payment_id],
        )
        row = optional_mapping_row(rows, "BillingPaymentRepository.get_for_refund")
        if row is None:
            return None
        return validate_row(BillingPaymentRow, row, "BillingPaymentRepository.get_for_refund")
