from __future__ import annotations

import psycopg2.extensions

from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import (
    require_row,
    validate_first_row,
    validate_non_empty,
    validate_non_negative,
    validate_row,
)
from bursar.credits.postgres.repositories.schemas import (
    AggregateStatsRow,
    DailySpendRow,
    LedgerEntry,
    SpendByModelRow,
    SpendByUserRow,
    UsageChargeRow,
)


class AnalyticsRepository:
    """Read-only analytics and canonical ledger queries."""

    def __init__(self, callproc: DbQuery) -> None:
        self._callproc = callproc

    def spend_by_user(self, start: str, end: str, limit: int | None = None) -> list[SpendByUserRow]:
        # Preserve larger SDK requests beyond the database's bounded top-N limit.
        db_limit = limit if limit is not None and limit <= 10_000 else None
        rows = self._callproc("spend_by_user", [start, end, db_limit])
        if limit is not None and len(rows) > limit:
            rows = rows[:limit]
        return [validate_row(SpendByUserRow, row, "spend_by_user") for row in rows]

    def spend_by_model(self, start: str, end: str) -> list[SpendByModelRow]:
        rows = self._callproc("spend_by_model", [start, end])
        return [validate_row(SpendByModelRow, row, "spend_by_model") for row in rows]

    def daily_spend(self, start: str, end: str) -> list[DailySpendRow]:
        rows = self._callproc("daily_spend", [start, end])
        return [validate_row(DailySpendRow, row, "daily_spend") for row in rows]

    def aggregate_stats(self, start: str, end: str) -> AggregateStatsRow:
        rows = self._callproc("aggregate_usage_stats", [start, end])
        return validate_row(AggregateStatsRow, require_row(rows, "aggregate_usage_stats"), "aggregate_usage_stats")

    def list_ledger_entries(
        self,
        user_id: str,
        entry_types: list[str] | None,
        from_date: str | None,
        to_date: str | None,
        limit: int,
        cursor_created_at: str | None,
        cursor_entry_id: str | None,
        *,
        usage_only: bool = False,
    ) -> list[LedgerEntry]:
        validate_non_empty(user_id, "user_id")
        validate_non_negative(limit, "limit")
        if (cursor_created_at is None) != (cursor_entry_id is None):
            raise ValueError("ledger cursor requires both created_at and entry_id")
        rows = self._callproc(
            "list_ledger",
            [
                user_id,
                cursor_created_at,
                cursor_entry_id,
                limit,
                psycopg2.extensions.adapt(entry_types) if entry_types is not None else None,
                from_date,
                to_date,
                usage_only,
            ],
        )
        return [validate_row(LedgerEntry, row, "list_ledger") for row in rows]

    def get_ledger_entry(self, user_id: str, entry_id: str) -> LedgerEntry | None:
        validate_non_empty(user_id, "user_id")
        validate_non_empty(entry_id, "entry_id")
        rows = self._callproc("get_ledger_entry", [user_id, entry_id])
        return validate_first_row(rows, LedgerEntry)

    def list_usage_charges(
        self,
        user_id: str,
        from_date: str | None,
        to_date: str | None,
        limit: int,
        cursor_event_at: str | None,
        cursor_usage_id: str | None,
        include_record_only: bool,
    ) -> list[UsageChargeRow]:
        validate_non_empty(user_id, "user_id")
        validate_non_negative(limit, "limit")
        if (cursor_event_at is None) != (cursor_usage_id is None):
            raise ValueError("usage charge cursor requires both event_at and usage_id")
        rows = self._callproc(
            "list_usage_charges",
            [
                user_id,
                cursor_event_at,
                cursor_usage_id,
                limit,
                from_date,
                to_date,
                include_record_only,
            ],
        )
        return [validate_row(UsageChargeRow, row, "list_usage_charges") for row in rows]

    def list_usage_charges_by_reference(
        self, user_id: str, reference_type: str, reference_ids: list[str]
    ) -> list[UsageChargeRow]:
        validate_non_empty(user_id, "user_id")
        validate_non_empty(reference_type, "reference_type")
        rows = self._callproc(
            "list_usage_charges_by_reference", [user_id, reference_type, psycopg2.extensions.adapt(reference_ids)]
        )
        return [validate_row(UsageChargeRow, row, "list_usage_charges_by_reference") for row in rows]
