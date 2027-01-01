"""Abstract credit store interface.

All credit operations happen through a ``CreditStore`` adapter. The
production adapter is ``PostgresStore``; custom stores implement this
interface to back Bursar with their own storage.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from bursar.config import PlanRolloutStrategy
from bursar.credits.types import (
    AddCreditsResult,
    AggregateStats,
    AllowanceResult,
    AvailableResult,
    BalanceResult,
    BucketBalancesResult,
    CatalogRevision,
    CatalogRevisionSummary,
    CatalogRolloutPreview,
    CheckFeatureResult,
    CreditMetadata,
    DailySpendRow,
    DeductionResult,
    ExecuteGrantProgramRequest,
    GetUserPlanResult,
    GrantProgramAwardResult,
    LeasePricingContext,
    LeaseResult,
    LedgerCursor,
    LedgerEntry,
    LedgerPage,
    ListQuotaEventsOptions,
    OperationReceipt,
    QuotaEvent,
    QuotaState,
    RefundResult,
    ReleaseResult,
    RevokeCreditsResult,
    SetUserPlanResult,
    SpendByModelRow,
    SpendByUserRow,
    SweepResult,
    TopUserRow,
    UnsetUserPlanResult,
    UsageChargeCursor,
    UsageChargePage,
    UsageChargeReversal,
    UsageRecordResult,
)
from bursar.errors import (
    CapabilityNotSupportedError,
)
from bursar.errors import (
    RefundError as RefundError,
)
from bursar.errors import (
    StoreClosedError as StoreClosedError,
)
from bursar.errors import (
    StoreError as StoreError,
)
from bursar.errors import (
    StoreTimeoutError as StoreTimeoutError,
)
from bursar.errors import (
    StoreUnavailableError as StoreUnavailableError,
)
from bursar.shared.idempotency import StableKey


class _CreditStoreOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OperationUsageOptions(_CreditStoreOptions):
    expected_plan_id: str | None = None
    expected_revision_no: int | None = None
    feature: str | None = None
    model: str | None = None
    region: str | None = None
    measures: dict[str, Any] | None = None
    dimensions: dict[str, Any] | None = None


class CreateLeaseOptions(_CreditStoreOptions):
    expected_plan_id: str | None = None
    expected_revision_no: int | None = None
    feature: str | None = None
    measures: dict[str, Any] | None = None
    dimensions: dict[str, Any] | None = None
    idempotency_key: StableKey
    ttl_seconds: int = Field(default=600, ge=1)
    metadata: CreditMetadata | None = None


class SettleLeaseOptions(_CreditStoreOptions):
    model: str | None = None
    region: str | None = None
    measures: dict[str, Any] | None = None
    dimensions: dict[str, Any] | None = None
    idempotency_key: StableKey | None = None
    metadata: CreditMetadata | None = None


class CreditStore(ABC):
    """Interface for credit storage backends.

    ``PostgresStore`` is the production adapter. Custom stores implement this
    interface to back Bursar with their own storage.
    """

    def reverse_usage_charge(
        self,
        user_id: str,
        charge_id: str,
        idempotency_key: str,
        reason: str | None = None,
        metadata: CreditMetadata | None = None,
    ) -> UsageChargeReversal:
        raise CapabilityNotSupportedError("reverse_usage_charge not supported by this store")

    def get_operation_receipt(self, user_id: str, key: str, kind: str) -> OperationReceipt | None:
        raise CapabilityNotSupportedError("get_operation_receipt not supported by this store")

    def __init__(self) -> None:
        """Initialize the store."""
        super().__init__()

    def close(self) -> None:
        """Release resources owned by the store.

        Stateless/custom stores need no cleanup. Connection-backed stores should
        override this method so applications can close them through the Bursar
        facade instead of retaining an adapter-specific reference.
        """
        return

    # ── Runtime operations ─────────────────────────────────────────────

    @abstractmethod
    def get_balance(self, user_id: str) -> BalanceResult:
        """Return current balance and lifetime purchased amount."""
        ...

    @abstractmethod
    def add_credits(
        self,
        user_id: str,
        amount: Decimal,
        type: str = "adjustment",
        metadata: CreditMetadata | None = None,
        expires_at: datetime | None = None,
        bucket: str | None = None,
        *,
        idempotency_key: str,
    ) -> AddCreditsResult:
        """Atomically add credits and log a transaction.

        Args:
            amount: Fractional credit amount (``Decimal``).
            expires_at: Optional datetime after which the credits expire.
            bucket: Optional bucket key to grant into. When no buckets are
                configured, must be ``None`` or ``"default"``. When buckets are
                configured and omitted, resolves to the bucket with
                ``is_default=True`` (raises if none is marked default).
            idempotency_key: Required user-scoped replay key. A retried grant
                with the same key (e.g. a webhook redelivered by the sender)
                returns the original entry's result rather than
                granting a second time — no double-mutation, no second
                ledger row. Follows the same replay idiom already used by
                :meth:`deduct_with_allowance` and :meth:`settle_lease`.
        """
        ...

    @abstractmethod
    def deduct_with_allowance(
        self,
        user_id: str,
        amount: Decimal,
        *,
        idempotency_key: str,
        operation: str = "usage",
        feature: str | None = None,
        model: str | None = None,
        region: str | None = None,
        measures: dict[str, Decimal | int | float | str] | None = None,
        dimensions: dict[str, Any] | None = None,
        metadata: CreditMetadata | None = None,
        expected_plan_id: str | None = None,
        expected_revision_no: int | None = None,
    ) -> DeductionResult:
        """Atomically charge a gross cost in a single server-side transaction.

        This is the canonical "calculate cost then charge now" path. Within one
        transaction the store:

        1. Locks the user's credit row.
        2. Honors ``idempotency_key`` (user-scoped) — a replay returns the
            original result with ``idempotent=True``. The replayed
            ``balance_after`` is the balance at the time of the *original* call,
            not the current balance.
        3. Consumes free allowance first (``allowance_consumed`` on the result),
            charging only the net remainder to the balance.
        4. Enforces the plan credit line and quotas server-side.
        5. Debits the balance and inserts one ``usage`` transaction.

        All-or-nothing: any failure rolls back allowance consumption and the
        balance change. Business failures are returned via
        ``DeductionResult.error`` (the manager maps codes to exceptions); the
        store does not import manager-level exceptions.

        Args:
            user_id: The user to charge.
            amount: Gross cost (``Decimal``, ``>= 0``, fractional 6dp).
            idempotency_key: Optional user-scoped replay key.
            operation: Catalog operation key used for plan-aware policy.
            feature: Optional feature key used for entitlement checks.
            model: Optional model name recorded on the transaction.
            region: Optional deployment region recorded on the transaction.
            measures: Usage measures evaluated by quota rules.
            dimensions: Usage dimensions evaluated by pricing/policy rules.
            metadata: Extra metadata merged onto the transaction.

        Returns:
            ``DeductionResult`` with net ``amount``, ``allowance_consumed``,
            ``balance_after``, ``idempotent``, and ``error``.
        """
        ...

    # ── Lease lifecycle (atomic admission) ─────────────────────────────
    #
    # The lease is the canonical admission primitive.
    # ``reserve``/``settle``/``release``/``renew`` on the manager map onto these.
    # Leases record a status (active → settled | released | expired) and the
    # admission floor.
    # ``available = balance − Σ(amount WHERE status='active' AND unexpired)``.

    @abstractmethod
    def create_lease(
        self,
        user_id: str,
        amount: Decimal | None,
        operation_type: str,
        options: CreateLeaseOptions,
    ) -> LeaseResult:
        """Atomically acquire a lease (hold) — the only authoritative admission control.

        Under the account lock the store applies the assigned plan's credit line,
        concurrency pools, entitlements and quotas before creating the hold.
        Business failures are returned via ``LeaseResult.error``.
        """
        ...

    @abstractmethod
    def settle_lease(
        self,
        user_id: str,
        lease_id: str,
        amount: Decimal | None,
        options: SettleLeaseOptions | None = None,
    ) -> DeductionResult:
        """Charge the actual cost against a lease, then mark it settled.

        Charges the full ``amount`` even if it exceeds the hold or available
        credit.
        Pipeline: idempotency replay → allowance consumption → quota accounting →
        debit (the balance may go negative) → ledger row → mark the
        lease ``settled``. A zero amount settles without charging.

        Expired leases may settle. None charges the held amount.
        """
        ...

    def preview_operations(
        self,
        user_id: str,
        requests: list[dict[str, Any]],
        expected_plan_id: str | None,
        expected_revision_no: int | None,
    ) -> list[dict[str, Any]]:
        """Preview independent admissions without persisting any changes."""
        raise CapabilityNotSupportedError("preview_operations not supported by this store")

    @abstractmethod
    def get_lease_pricing_context(self, user_id: str, lease_id: str) -> LeasePricingContext | None:
        """Return the catalog revision and rate card captured by a lease.

        Usage-metric settlement must price against this immutable context rather
        than the subject's current plan, which may have changed after admission.
        ``None`` means the lease is missing or does not belong to ``user_id``.
        """
        ...

    @abstractmethod
    def release_lease(self, user_id: str, lease_id: str) -> ReleaseResult:
        """Release a lease without charging (work failed/aborted).

        Idempotent and safe on missing or already-finalized leases:
        transitions an ``active``/``expired`` lease to ``released`` and reports
        ``released=True``; otherwise reports ``released=False`` with a ``reason``.
        """
        ...

    @abstractmethod
    def renew_lease(self, user_id: str, lease_id: str, ttl_seconds: int) -> LeaseResult:
        """Extend an active lease without changing its captured policy."""
        ...

    @abstractmethod
    def get_available(self, user_id: str) -> AvailableResult:
        """Advisory, non-locking read of ``available = balance − Σ active holds``.

        For UI only — never an admission gate; the value may be stale the
        instant it is read.
        """
        ...

    @abstractmethod
    def get_bucket_balances(self, user_id: str) -> BucketBalancesResult:
        """Return per-bucket balance breakdown for a user, ordered by priority ascending.

        When no buckets are configured, returns a single synthetic ``"default"``
        bucket entry so the shape is uniform regardless of whether buckets are
        configured.
        """
        ...

    def execute_grant_program(
        self,
        request: ExecuteGrantProgramRequest,
    ) -> list[GrantProgramAwardResult]:
        """Execute one configured grant-program event."""
        raise CapabilityNotSupportedError("execute_grant_program is not supported by this store")

    def provision_subject_account(
        self, subject_id: str, event_key: str, region: str | None, metadata: CreditMetadata | None
    ) -> tuple[str, bool, list[GrantProgramAwardResult]]:
        raise CapabilityNotSupportedError("provision_subject_account is not supported by this store")

    # ── Catalog configuration ──────────────────────────────────────────

    def preview_catalog_rollout(
        self, config: dict[str, Any], rollout: Mapping[str, PlanRolloutStrategy] | None = None
    ) -> list[CatalogRolloutPreview]:
        raise CapabilityNotSupportedError("preview_catalog_rollout is not supported by this store")

    @abstractmethod
    def get_active_catalog(self) -> CatalogRevision | None:
        """Fetch the active catalog revision from the store."""
        ...

    @abstractmethod
    def publish_and_activate_catalog(
        self,
        config: dict[str, Any],
        label: str | None = None,
        rollout: Mapping[str, PlanRolloutStrategy] | None = None,
    ) -> str:
        """Publish and activate a catalog revision.

        Deactivates the previous active config and inserts a new one.
        Returns the new config id.
        """
        ...

    @abstractmethod
    def get_catalog_history(self) -> list[CatalogRevisionSummary]:
        """List catalog revisions, newest first."""
        ...

    @abstractmethod
    def get_catalog_revision(self, version: int) -> CatalogRevision | None:
        """Fetch a catalog revision by version number."""
        ...

    @abstractmethod
    def activate_catalog_revision(
        self,
        version: int,
        rollout: Mapping[str, PlanRolloutStrategy] | None = None,
    ) -> str:
        """Activate a catalog revision (deactivates all others).

        Args:
            version: The version number to activate.

        Returns:
            The activated config id.
        """
        ...

    @abstractmethod
    def publish_catalog_draft(
        self,
        config: dict[str, Any],
        label: str | None = None,
    ) -> str:
        """Publish an inactive catalog draft without changing the live catalog."""
        ...

    # ── Plan management ────────────────────────────────────────────────

    @abstractmethod
    def get_user_plan(self, user_id: str) -> GetUserPlanResult:
        """Fetch user's current plan (including feature entitlements)."""
        ...

    def check_feature(self, user_id: str, feature: str) -> CheckFeatureResult:
        """Check whether a user's plan has a specific feature entitlement.

        Convenience method. Default implementation calls ``get_user_plan()``
        and inspects the ``features`` dict. Override in custom stores for
        optimized queries.

        Feature presence is distinguished from truthiness:
        the feature is considered present when the key exists and its value is
        not ``None``/``False``. Numeric ``0`` and empty string ``""`` are
        therefore *present* (``has_feature=True``).
        - absent / ``None`` / ``False`` → ``has_feature=False``
        - ``True`` / numeric (incl. ``0``) / string (incl. ``""``) → ``has_feature=True``

        Note: identity checks (``is None``/``is False``) are used rather than the
        contract's literal ``not in (None, False)``, because ``0 == False`` /
        ``0.0 == False`` in Python would otherwise mis-classify numeric ``0`` as
        absent even though numeric ``0`` and ``""`` are present values.
        """
        plan = self.get_user_plan(user_id)
        entitlement = plan.entitlements.get(feature)
        value = entitlement.value if entitlement else None
        has_feature = feature in plan.entitlements and value is not None and value is not False
        return CheckFeatureResult(
            user_id=user_id,
            feature=feature,
            value=value,
            has_feature=has_feature,
        )

    @abstractmethod
    def set_user_plan(
        self,
        user_id: str,
        plan_key: str,
        plan_assigned_at: datetime | None = None,
    ) -> SetUserPlanResult:
        """Assign a plan to a user.

        ``plan_assigned_at`` anchors plan-assignment policy windows. When
        omitted, the store uses the current time.
        """
        ...

    @abstractmethod
    def unset_user_plan(self, user_id: str) -> UnsetUserPlanResult:
        """Clear the user's plan assignment."""
        ...

    @abstractmethod
    def set_plan_revision_pin(self, user_id: str, pinned: bool) -> bool:
        """Pin or unpin the current assignment's catalog revision."""
        ...

    @abstractmethod
    def move_plan_accounts(self, from_plan: str, to_plan: str, *, limit: int = 1000) -> int:
        """Move a bounded batch of unpinned assignments by plan key."""
        ...

    @abstractmethod
    def get_quota_state(
        self,
        user_id: str,
        quota_key: str | None = None,
    ) -> list[QuotaState]:
        """Return current quota windows for a user."""
        ...

    @abstractmethod
    def check_allowance(self, user_id: str) -> AllowanceResult | None:
        """Get the database-owned current allowance window."""
        ...

    @abstractmethod
    def list_quota_events(
        self,
        user_id: str,
        options: ListQuotaEventsOptions | None = None,
    ) -> list[QuotaEvent]:
        """List persisted quota threshold and blocking events."""
        ...

    # ── Refunds ─────────────────────────────────────────────────────────

    @abstractmethod
    def refund_credits(
        self,
        entry_id: str,
        *,
        idempotency_key: str,
        amount: Decimal | None = None,
        reason: str | None = None,
        metadata: CreditMetadata | None = None,
    ) -> RefundResult:
        """Refund a previous credit deduction.

        Args:
            entry_id: The transaction to refund.
            amount: Optional partial refund amount. Full refund if omitted.
            reason: Optional reason for the refund.
            metadata: Extra metadata to attach to the refund entry.
            idempotency_key: Required stable replay key.

        Returns:
            ``RefundResult`` with the refund ledger entry details, or
            ``error`` set if the transaction doesn't exist or is already refunded.
        """
        ...

    # ── Credit expiry ───────────────────────────────────────────────────

    @abstractmethod
    def sweep_expired_credits(
        self,
        dry_run: bool = False,
        user_id: str | None = None,
        limit: int = 100,
    ) -> SweepResult:
        """Expire at most ``limit`` eligible credit lots."""
        ...

    @abstractmethod
    def revoke_credits_by_entry_type(
        self,
        user_id: str,
        entry_type: str,
    ) -> RevokeCreditsResult:
        """Revoke all credits of a given transaction type for a user (LIFO across tiers).

        Used by the subscription lifecycle to replace cycle-grant credits on renewal.
        Returns the revoked amount and resulting committed balance.
        """
        ...

    # ── Usage analytics (optional capability) ────────────────────────────
    #
    # These methods have a default implementation that raises
    # CapabilityNotSupportedError. Override them to support usage analytics;
    # a minimal custom store does not need to implement this group at all.

    def spend_by_user(self, start: datetime, end: datetime) -> list[SpendByUserRow]:
        """Aggregate spend by user in a time window.

        Args:
            start: Start of time window (inclusive).
            end: End of time window (inclusive).

        Returns:
            List of ``SpendByUserRow`` with totals per user.
        """
        raise CapabilityNotSupportedError("spend_by_user is not supported by this store")

    def spend_by_model(self, start: datetime, end: datetime) -> list[SpendByModelRow]:
        """Aggregate spend by model in a time window.

        Args:
            start: Start of time window (inclusive).
            end: End of time window (inclusive).

        Returns:
            List of ``SpendByModelRow`` with totals per model.
        """
        raise CapabilityNotSupportedError("spend_by_model is not supported by this store")

    def top_users(self, limit: int, start: datetime, end: datetime) -> list[TopUserRow]:
        """Top users by spend in a time window.

        Args:
            limit: Maximum number of users to return.
            start: Start of time window (inclusive).
            end: End of time window (inclusive).

        Returns:
            List of ``TopUserRow`` sorted by total_spend descending.
        """
        raise CapabilityNotSupportedError("top_users is not supported by this store")

    def daily_spend(self, start: datetime, end: datetime) -> list[DailySpendRow]:
        """Daily spend aggregation in a time window.

        Args:
            start: Start of time window (inclusive).
            end: End of time window (inclusive).

        Returns:
            List of ``DailySpendRow`` with per-day totals.
        """
        raise CapabilityNotSupportedError("daily_spend is not supported by this store")

    def aggregate_stats(self, start: datetime, end: datetime) -> AggregateStats:
        """Aggregate statistics across all users in a time window.

        Args:
            start: Start of time window (inclusive).
            end: End of time window (inclusive).

        Returns:
            ``AggregateStats`` with total credits consumed, active users,
            average daily spend, top model, and top user.
        """
        raise CapabilityNotSupportedError("aggregate_stats is not supported by this store")

    # ── Canonical ledger history ───────────────────────────────────────

    def list_ledger_entries(
        self,
        user_id: str,
        entry_types: list[str] | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = 50,
        cursor: LedgerCursor | None = None,
    ) -> LedgerPage:
        """List account ledger history with a stable timestamp-plus-entry cursor."""
        raise CapabilityNotSupportedError("list_ledger_entries not supported by this store")

    def list_usage_entries(
        self,
        user_id: str,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = 50,
        cursor: LedgerCursor | None = None,
    ) -> LedgerPage:
        """List usage ledger entries with the same cursor contract."""
        return self.list_ledger_entries(user_id, ["usage"], from_date, to_date, limit, cursor)

    def list_usage_charges(
        self,
        user_id: str,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = 50,
        cursor: UsageChargeCursor | None = None,
        include_record_only: bool = True,
    ) -> UsageChargePage:
        """List metered usage charges, including allowance-covered events."""
        raise CapabilityNotSupportedError("list_usage_charges not supported by this store")

    def record_usage(
        self,
        user_id: str,
        operation: str,
        requested: Decimal,
        *,
        idempotency_key: str,
        feature: str | None = None,
        model: str | None = None,
        region: str | None = None,
        metadata: CreditMetadata | None = None,
        measures: dict[str, Any] | None = None,
        dimensions: dict[str, Any] | None = None,
        expected_plan_id: str | None = None,
        expected_revision_no: int | None = None,
    ) -> UsageRecordResult:
        """Append priced usage telemetry without debiting the account again."""
        raise CapabilityNotSupportedError("record_usage not supported by this store")

    def get_ledger_entry(self, user_id: str, entry_id: str) -> LedgerEntry | None:
        """Return one ledger entry when it belongs to the user account."""
        raise CapabilityNotSupportedError("get_ledger_entry not supported by this store")
