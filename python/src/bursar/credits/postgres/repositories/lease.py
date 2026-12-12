from __future__ import annotations

from decimal import Decimal

from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import (
    optional_mapping_row,
    require_mapping_row,
    require_row,
    validate_amount,
    validate_non_empty,
    validate_row,
)
from bursar.credits.postgres.repositories.schemas import (
    CreateLeaseParams,
    DeductionRow,
    LeaseAcquireRpcRow,
    LeaseMutationRpcRow,
    LeasePricingContextRow,
    LeaseRow,
    ReleaseRow,
    SettleLeaseParams,
    SettleLeaseRpcRow,
)
from bursar.errors import StoreError
from bursar.expr import quantize_money


def _lease_result(row: LeaseAcquireRpcRow, user_id: str, context: str) -> LeaseRow:
    # A replay of an already closed reservation cannot authorize new work.
    error = row.error_code
    if error is None and row.status != "active":
        error = f"{row.status}_lease"
    return validate_row(
        LeaseRow,
        {
            "lease_id": row.lease_id if error is None else None,
            "user_id": user_id,
            "amount": row.reserved_amount if error is None else None,
            "expires_at": row.expires_at if error is None else None,
            "minimum_balance": row.minimum_balance if error is None else None,
            "available": row.available if error is None else None,
            "reserved_total": row.reserved_total if error is None else None,
            "error": error,
        },
        context,
    )


class LeaseRepository:
    def __init__(self, callproc: DbQuery) -> None:
        self._callproc = callproc

    def create_lease(self, params: CreateLeaseParams) -> LeaseRow:
        validate_non_empty(params.user_id, "user_id")
        validate_amount(params.amount, "amount")
        validate_non_empty(params.operation_type, "operation_type")
        validate_non_empty(params.idempotency_key, "idempotency_key")
        rows = (
            self._callproc(
                "create_lease_for_operation",
                [
                    params.user_id,
                    params.operation_type,
                    params.amount,
                    params.idempotency_key,
                    f"{params.ttl_seconds} seconds",
                    params.metadata,
                    params.feature,
                    params.measures,
                    params.dimensions,
                    params.minimum_balance,
                    params.max_concurrent,
                    *(
                        [params.expected_plan_id, params.expected_revision_no]
                        if params.expected_revision_no is not None
                        else []
                    ),
                ],
            )
            or []
        )
        row = validate_row(
            LeaseAcquireRpcRow,
            optional_mapping_row(rows, "LeaseRepository.create_lease"),
            "LeaseRepository.create_lease",
        )
        return _lease_result(row, params.user_id, "LeaseRepository.create_lease")

    def settle_lease(self, params: SettleLeaseParams) -> DeductionRow:
        validate_non_empty(params.user_id, "user_id")
        validate_non_empty(params.lease_id, "lease_id")
        validate_non_empty(params.idempotency_key, "idempotency_key")
        rows = (
            self._callproc(
                "settle_lease",
                [
                    params.user_id,
                    params.lease_id,
                    params.amount,
                    params.idempotency_key,
                    params.feature,
                    params.model,
                    params.region,
                    params.measures,
                    params.dimensions,
                    params.metadata,
                ],
            )
            or []
        )
        row = validate_row(
            SettleLeaseRpcRow,
            optional_mapping_row(rows, "LeaseRepository.settle_lease"),
            "LeaseRepository.settle_lease",
        )
        net_amount = params.amount
        if row.error_code is None:
            if row.settled_amount != quantize_money(Decimal(params.amount)):
                raise StoreError("LeaseRepository.settle_lease: amount differs from the request")
            if row.allowance_covered is None or not 0 <= row.allowance_covered <= row.settled_amount:
                raise StoreError("LeaseRepository.settle_lease: invalid allowance")
            net_amount = str(row.settled_amount - row.allowance_covered)
        return validate_row(
            DeductionRow,
            {
                "user_id": params.user_id,
                "charge_id": row.charge_id,
                "entry_id": row.ledger_entry_id,
                "amount": net_amount,
                "allowance_consumed": str(row.allowance_covered) if row.error_code is None else "0",
                "balance_after": row.balance_after,
                "bucket_breakdown": row.bucket_breakdown,
                "idempotent": row.replayed,
                "error": row.error_code,
            },
            "LeaseRepository.settle_lease",
        )

    def get_pricing_context(self, user_id: str, lease_id: str) -> LeasePricingContextRow | None:
        """Return the immutable catalog and plan references captured by a lease."""
        validate_non_empty(user_id, "user_id")
        validate_non_empty(lease_id, "lease_id")
        rows = self._callproc("get_credit_lease_pricing_context", [user_id, lease_id]) or []
        row = optional_mapping_row(rows, "LeaseRepository.get_pricing_context")
        if row is None:
            return None
        return validate_row(LeasePricingContextRow, row, "LeaseRepository.get_pricing_context")

    def release_lease(self, user_id: str, lease_id: str) -> ReleaseRow:
        validate_non_empty(user_id, "user_id")
        validate_non_empty(lease_id, "lease_id")
        rows = self._callproc("change_lease", [user_id, lease_id, "release"])
        row = require_mapping_row(rows, "LeaseRepository.release_lease")
        if row.get("error_code") not in (None, "missing_lease"):
            raise StoreError("LeaseRepository.release_lease: returned an invalid lease status")
        result = row.get("error_code") or row.get("status")
        return validate_row(
            ReleaseRow,
            {
                "released": result == "released",
                "reason": None if result == "released" else result,
            },
            "LeaseRepository.release_lease",
        )

    def renew_lease(self, user_id: str, lease_id: str, ttl_seconds: int) -> LeaseRow:
        validate_non_empty(user_id, "user_id")
        validate_non_empty(lease_id, "lease_id")
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be a positive integer")
        rows = self._callproc("change_lease", [user_id, lease_id, "renew", f"{ttl_seconds} seconds"])
        row = validate_row(
            LeaseMutationRpcRow,
            optional_mapping_row(rows, "LeaseRepository.renew_lease"),
            "LeaseRepository.renew_lease",
        )
        return _lease_result(row, user_id, "LeaseRepository.renew_lease")

    def expire_leases(self, limit: int) -> int:
        """Expire a bounded lease batch and release its reservations."""
        expired = require_row(
            self._callproc("expire_leases", [limit]),
            "LeaseRepository.expire_leases",
        )
        if isinstance(expired, bool) or not isinstance(expired, int) or expired < 0:
            raise StoreError("LeaseRepository.expire_leases: expected a non-negative integer")
        return expired
