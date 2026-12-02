from __future__ import annotations

from decimal import Decimal

from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import (
    optional_mapping_row,
    require_mapping_row,
    validate_non_empty,
    validate_row,
)
from bursar.credits.postgres.repositories.schemas import (
    AddCreditsRow,
    AvailableRow,
    BalanceRow,
    GrantProgramAwardRow,
)
from bursar.errors import CatalogNotLoadedError, ConfigError, StoreError
from bursar.expr import quantize_money


class BalanceRepository:
    def __init__(self, callproc: DbQuery) -> None:
        self._callproc = callproc

    def provision_subject_account(
        self, subject_id: str, event_key: str, region: str | None, metadata: str
    ) -> tuple[str, bool, list[GrantProgramAwardRow]]:
        row = require_mapping_row(
            self._callproc("provision_subject_account", [subject_id, event_key, region, metadata]) or [],
            "BalanceRepository.provision_subject_account",
        )
        error = row.get("error_code")
        if error == "missing_active_catalog":
            raise CatalogNotLoadedError("no active Bursar catalog is available")
        if error == "missing_default_plan":
            raise ConfigError("The active catalog has no default account plan")
        if error is not None:
            raise StoreError(f"account provisioning failed: {error}")
        plan, assigned, grants = row.get("plan_key"), row.get("plan_assigned"), row.get("grants")
        if not isinstance(plan, str) or not plan or not isinstance(assigned, bool) or not isinstance(grants, list):
            raise StoreError("account provisioning returned a malformed result")
        return (
            plan,
            assigned,
            [
                validate_row(GrantProgramAwardRow, grant, "BalanceRepository.provision_subject_account")
                for grant in grants
            ],
        )

    def get_balance(self, user_id: str) -> BalanceRow | None:
        validate_non_empty(user_id, "user_id")
        # get_credit_state yields balance (net of expired lots), reserved,
        # available, and lifetime_purchased. get_credit_bucket_balances has no
        # lifetime_purchased column, so the fresh-grant/replace-prior logic in the
        # service layer used to read a field that was always 0 (JS parity).
        rows = self._callproc("get_credit_state", [user_id]) or []
        row = optional_mapping_row(rows, "BalanceRepository.get_balance")
        if row is None:
            return None
        return validate_row(
            BalanceRow,
            {
                "user_id": user_id,
                "balance": row.get("balance"),
                "lifetime_purchased": row.get("lifetime_purchased"),
            },
            "BalanceRepository.get_balance",
        )

    def add_credits(
        self,
        user_id: str,
        amount: str,
        type_: str,
        metadata: str,
        expires_at: str | None,
        bucket: str | None,
        idempotency_key: str,
    ) -> AddCreditsRow:
        validate_non_empty(user_id, "user_id")
        amount_dec = Decimal(amount)
        entry_kind = "adjustment" if amount_dec < 0 else "purchase" if type_ == "purchase" else "grant"
        rows = (
            self._callproc(
                "post_credit",
                [
                    user_id,
                    entry_kind,
                    amount,
                    type_,
                    idempotency_key,
                    metadata,
                    bucket,
                    None,
                    expires_at,
                    "0",
                ],
            )
            or []
        )
        row = require_mapping_row(rows, "BalanceRepository.add_credits")
        error_code = row.get("error_code")
        return validate_row(
            AddCreditsRow,
            {
                "entry_id": row.get("entry_id"),
                "user_id": user_id,
                "amount": str(quantize_money(amount_dec)) if error_code is None else amount,
                "new_balance": row.get("balance_after") if error_code is None else None,
                "lifetime_purchased": row.get("lifetime_purchased"),
                "bucket": row.get("resolved_bucket_key"),
                "idempotent": row.get("replayed"),
                "error": error_code,
            },
            "BalanceRepository.add_credits",
        )

    def get_available(self, user_id: str) -> AvailableRow | None:
        validate_non_empty(user_id, "user_id")
        # Route through get_credit_state so reserved/available reflect active
        # lease holds (get_credit_bucket_balances reported reserved=0 always).
        rows = self._callproc("get_credit_state", [user_id]) or []
        row = optional_mapping_row(rows, "BalanceRepository.get_available")
        if row is None:
            return None
        return validate_row(
            AvailableRow,
            {
                "balance": row.get("balance"),
                "reserved": row.get("reserved"),
                "available": row.get("available"),
            },
            "BalanceRepository.get_available",
        )

    def execute_grant_program(
        self,
        trigger: str,
        program_key: str,
        subject_id: str,
        event_key: str,
        referrer_subject_id: str | None,
        region: str | None,
        metadata: str,
    ) -> list[GrantProgramAwardRow]:
        """Execute a configured grant-program event and return every award row."""
        validate_non_empty(program_key, "program_key")
        validate_non_empty(subject_id, "subject_id")
        validate_non_empty(event_key, "event_key")
        rows = self._callproc(
            "execute_grant_program",
            [trigger, program_key, subject_id, event_key, referrer_subject_id, region, metadata],
        )
        return [
            validate_row(GrantProgramAwardRow, row, "BalanceRepository.execute_grant_program") for row in rows or []
        ]
