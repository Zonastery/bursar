from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from bursar.billing.contracts import AutoRechargeAttemptUpdate
from bursar.billing.types import AutoRechargeDecision, BillingAutoRechargeAttempt, BillingAutoRechargeStatus
from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import (
    optional_mapping_row,
    require_boolean_result,
    require_mapping_row,
)
from bursar.errors import StoreError
from bursar.shared.diagnostics import optional_bounded_diagnostic_message


class BillingAutoRechargeRepository:
    def __init__(self, execute: DbQuery) -> None:
        self._execute = execute

    def decision(self, user_id: str) -> AutoRechargeDecision:
        row = require_mapping_row(
            self._execute("SELECT bursar.auto_recharge_decision(%s::uuid) AS decision", [user_id]),
            "BillingAutoRechargeRepository.decision",
        )
        value = row.get("decision")
        if value not in {
            "disabled",
            "paused",
            "terms_changed",
            "already_processing",
            "above_threshold",
            "cooling_down",
            "limit_reached",
            "due",
        }:
            raise StoreError("invalid auto-recharge decision")
        return cast(AutoRechargeDecision, value)

    def status(self, user_id: str, provider: str | None) -> BillingAutoRechargeStatus | None:
        row = optional_mapping_row(
            self._execute("SELECT * FROM bursar.get_auto_recharge_status(%s::uuid,%s)", [user_id, provider]),
            "BillingAutoRechargeRepository.status",
        )
        if row is None:
            return None
        reason = row.pop("paused_reason")
        row["suspended_reason"] = reason or ("terms_changed" if row["decision"] == "terms_changed" else None)
        row["threshold_credits"] = row.pop("threshold")
        row["window_start"] = cast(datetime, row["window_start"]).isoformat()
        row["window_end"] = cast(datetime, row["window_end"]).isoformat()
        if row["pending_attempt_id"] is not None:
            row["pending_attempt_id"] = str(row["pending_attempt_id"])
        return BillingAutoRechargeStatus.model_validate(row)

    def enable(
        self, user_id: str, provider: str, topup_key: str | None, quantity: int | None, threshold: Decimal | None
    ) -> str:
        row = require_mapping_row(
            self._execute(
                "SELECT bursar.enable_auto_recharge(%s::uuid,%s,%s,%s,%s) AS outcome",
                [user_id, provider, topup_key, quantity, threshold],
            ),
            "BillingAutoRechargeRepository.enable",
        )
        outcome = row.get("outcome")
        if outcome not in {"enabled", "not_configured", "out_of_range"}:
            raise StoreError("invalid auto-recharge enrollment outcome")
        return cast(str, outcome)

    def _boolean(self, sql: str, args: list[Any]) -> bool:
        return require_boolean_result(self._execute(sql, args), "updated", "BillingAutoRechargeRepository")

    def disable(self, user_id: str) -> bool:
        return self._boolean("SELECT bursar.disable_auto_recharge(%s::uuid) AS updated", [user_id])

    def pause(self, user_id: str, reason: str) -> bool:
        return self._boolean("SELECT bursar.pause_auto_recharge(%s::uuid,%s) AS updated", [user_id, reason])

    def resume(self, user_id: str) -> bool:
        return self._boolean("SELECT bursar.resume_auto_recharge(%s::uuid) AS updated", [user_id])

    def list_due(self, after: str | None, limit: int) -> list[str]:
        rows = self._execute("SELECT * FROM bursar.list_due_auto_recharges(%s::uuid,%s)", [after, limit])
        return [str(row["subject_id"]) for row in rows]

    def claim_attempt(self, user_id: str) -> BillingAutoRechargeAttempt | None:
        row = optional_mapping_row(
            self._execute("SELECT * FROM bursar.claim_auto_recharge_attempt(%s::uuid)", [user_id]),
            "BillingAutoRechargeRepository.claim_attempt",
        )
        if row is None:
            return None
        row["id"] = str(row["id"])
        row["user_id"] = str(row.pop("subject_id"))
        return BillingAutoRechargeAttempt.model_validate(row)

    def update_attempt(self, input: AutoRechargeAttemptUpdate) -> bool:
        rows = self._execute(
            """SELECT bursar.advance_auto_recharge_attempt(
                   %s::uuid,%s::uuid,%s::bursar.recharge_attempt_status,%s,%s,%s
               ) AS updated""",
            [
                input.user_id,
                input.id,
                input.state,
                input.provider_attempt_id,
                input.failure_code,
                optional_bounded_diagnostic_message(input.failure_message),
            ],
        )
        return require_boolean_result(rows, "updated", "BillingAutoRechargeRepository.update_attempt")
