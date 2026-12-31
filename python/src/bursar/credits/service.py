"""Credit operations, usage pricing and lease orchestration."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from bursar.config import ConfigError
from bursar.credits.catalog import CatalogService
from bursar.credits.events import CreditEvent, CreditEventEmitter, CreditEventType
from bursar.credits.service_types import (
    BeginBilledOperationOptions,
    CanAffordOptions,
    CreditsServiceOptions,
    ExactAmount,
    GrantSubscriptionCycleOptions,
    MetricsOrAmount,
    PostDeductionContext,
    PostDeductionSource,
    ReserveOptions,
    RunBilledAsyncOptions,
    RunBilledOptions,
    SettleOptions,
    _parse_exact_amount,
)
from bursar.credits.store import (
    CapReachedError,
    CreateLeaseOptions,
    CreditStore,
    RefundError,
    SettleLeaseOptions,
    StoreError,
)
from bursar.credits.types import (
    AddCreditsResult,
    AggregateStats,
    AllowanceResult,
    AvailableResult,
    BalanceResult,
    BillingMode,
    BucketBalancesResult,
    CanAffordResult,
    CheckFeatureResult,
    CreditMetadata,
    DailySpendRow,
    DeductionResult,
    ExecuteGrantProgramRequest,
    GetUserPlanResult,
    GrantProgramAwardResult,
    LeaseResult,
    LedgerCursor,
    LedgerEntry,
    LedgerPage,
    ListQuotaEventsOptions,
    OperationPolicy,
    OperationReceipt,
    PlanMigrationBatchResult,
    PlanMigrationStartResult,
    QuotaEvent,
    QuotaState,
    RefundResult,
    ReleaseResult,
    RevokeCreditsResult,
    SetUserPlanResult,
    SpendByModelRow,
    SpendByUserRow,
    SweepResult,
    TeamDeductionResult,
    TopUserRow,
    UnsetUserPlanResult,
    UsageCharge,
    UsageChargeCursor,
    UsageChargePage,
    UsageChargeReversal,
    UsageRecordResult,
)
from bursar.credits.types.analytics import UsageChargeReferenceStore
from bursar.engine import PricingEngine
from bursar.errors import (
    CapabilityNotSupportedError,
    ConcurrencyLimitError,
    CreditError,
    FeatureNotEntitledError,
    IdempotencyConflictError,
    InsufficientCreditsError,
    LeaseExpiredError,
    LeaseNotFoundError,
    OperationCancelledError,
    OperationNotAllowedError,
    QuotaExceededError,
    StaleQuoteError,
)
from bursar.metrics import UsageMetrics
from bursar.retry import BursarRetryOptions, retry_bursar_operation
from bursar.shared.callbacks import wait_for_callback
from bursar.shared.idempotency import require_stable_key, scope_stable_key
from bursar.shared.logger import NormalizedLogger, normalize_logger
from bursar.shared.scope import validate_scopes
from bursar.telemetry import Instrumentation, get_default_instrumentation


def _canonical_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("usage values must be finite")
    if value.is_zero():
        return "0"
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("usage values must be finite")
    # Strip insignificant coefficient zeros without consulting the ambient context.
    digits = list(digits)
    while digits[-1] == 0:
        digits.pop()
        exponent += 1
    # Reject before formatting an enormous exponent into an unbounded string.
    expanded_length = sign + max(len(digits) + exponent, 1) + max(-exponent, 0) + (exponent < 0)
    if expanded_length > 16384:
        raise ValueError("usage value exceeds the maximum encoded size")
    coefficient = "".join(str(digit) for digit in digits)
    point = len(digits) + exponent
    if exponent >= 0:
        text = coefficient + "0" * exponent
    elif point > 0:
        text = coefficient[:point] + "." + coefficient[point:]
    else:
        text = "0." + "0" * (-point) + coefficient
    return ("-" if sign else "") + text


def _rated_measures(metrics: UsageMetrics) -> dict[str, Any]:
    return {key: _canonical_decimal(value) for key, value in metrics.measures.items()}


def _rated_dimensions(metrics: UsageMetrics) -> dict[str, Any]:
    return {
        key: _canonical_decimal(value) if isinstance(value, Decimal) else value
        for key, value in metrics.dimensions.items()
    }


_RATED_SYSTEM_KEYS = frozenset(
    {"operation", "measures", "dimensions", "breakdownTotal", "breakdown_total", "idempotencyKey", "idempotency_key"}
)


def _caller_metadata(metadata: CreditMetadata | None, *, rated: bool = False) -> dict[str, Any]:
    if metadata is None:
        return {}
    return {
        key: value
        for key, value in metadata.model_dump(by_alias=True).items()
        if value is not None and (not rated or key not in _RATED_SYSTEM_KEYS)
    }


class RunBilledResult(BaseModel):
    """Typed result from :meth:`run_billed`."""

    model_config = ConfigDict(extra="forbid")

    result: Any
    deduction: DeductionResult


@dataclass(frozen=True, slots=True)
class BilledOperation:
    """A replay-safe reserve/settle handle for work spanning callbacks."""

    _service: CreditsService
    user_id: str
    lease_id: str
    operation_key: str
    feature: str | None = None
    metadata: CreditMetadata | None = None

    def settle(
        self,
        actual: MetricsOrAmount,
        metadata: CreditMetadata | None = None,
    ) -> DeductionResult:
        return self._service.settle(
            self.user_id,
            self.lease_id,
            actual,
            SettleOptions(
                idempotency_key=scope_stable_key(self.operation_key, "settle", field="operation_key"),
                feature=self.feature,
                metadata=metadata or self.metadata,
            ),
        )

    def renew(self, ttl: int | None = None) -> LeaseResult:
        return self._service.renew(self.user_id, self.lease_id, ttl)

    def release(self) -> ReleaseResult:
        return self._service.release(self.user_id, self.lease_id)


class CreditsService:
    """Price usage and coordinate atomic credit operations for one tenant."""

    def reverse_usage_charge(
        self,
        user_id: str,
        charge_id: str,
        idempotency_key: str,
        *,
        reason: str | None = None,
        metadata: CreditMetadata | None = None,
    ) -> UsageChargeReversal:
        """Reverse a charge and its associated allowance and quota usage."""
        result = self._store.reverse_usage_charge(
            user_id, charge_id, require_stable_key(idempotency_key, "idempotency_key"), reason, metadata
        )
        if result.error_code == "idempotency_conflict":
            raise IdempotencyConflictError("Usage charge reversal idempotency_conflict")
        if result.error_code:
            raise RefundError(f"Usage charge reversal rejected: {result.error_code}")
        if not result.reversal_id or result.refunded_amount is None or result.allowance_restored is None:
            raise StoreError("successful usage reversal is missing committed fields")
        return result

    def cancel_missing_charge(self, user_id: str, key: str) -> str:
        """Atomically cancel a missing charge or report that its receipt exists."""
        return self._store.cancel_missing_charge(user_id, require_stable_key(key))

    def refund_fixed_job(
        self, user_id: str, charge_id: str, *, reason: str, metadata: CreditMetadata | None = None
    ) -> UsageChargeReversal:
        """Reverse a fixed-job receipt using its deterministic shared refund key."""
        key = require_stable_key(f"fixed-job:{charge_id}:refund")
        return self.reverse_usage_charge(user_id, charge_id, key, reason=reason, metadata=metadata)

    def recover_fixed_job(
        self, user_id: str, key: str, expected_operations: set[str], *, reason: str = "orphaned_fixed_job"
    ) -> str:
        """Fence a missing debit or reverse an undelivered recorded fixed charge."""
        if self.cancel_missing_charge(user_id, key) == "cancelled":
            return "cancelled"
        receipt = self.get_operation_receipt(user_id, key, "charge")
        if receipt is None or receipt.operation not in expected_operations or not receipt.usage_charge_id:
            raise StoreError("fixed charge receipt is missing or does not match the expected operation")
        if receipt.status == "reversed":
            return "reversed"
        if receipt.status != "recorded":
            raise StoreError("invalid fixed charge receipt status")
        self.refund_fixed_job(user_id, receipt.usage_charge_id, reason=reason)
        return "reversed"

    def get_operation_receipt(
        self, user_id: str, key: str, kind: Literal["charge", "lease"]
    ) -> OperationReceipt | None:
        """Find a durable receipt after an ambiguous charge or reservation."""
        return self._store.get_operation_receipt(user_id, require_stable_key(key, "idempotency_key"), kind)

    def __init__(
        self,
        store: CreditStore,
        *,
        engine: PricingEngine | None = None,
        emitter: CreditEventEmitter | None = None,
        options: CreditsServiceOptions | None = None,
    ) -> None:
        if store is None:
            raise ConfigError("CreditsService requires a credit store")
        options = options or CreditsServiceOptions()
        if options.analytics is not None or options.usage_store is not None:
            validate_scopes(store, options.analytics, options.usage_store)
        self._store = store
        self._instrumentation: Instrumentation = options.instrumentation or get_default_instrumentation()
        self._analytics = options.analytics if options.analytics is not None else store
        self._usage_store = options.usage_store if options.usage_store is not None else store
        self.catalog = CatalogService(store, cache_ttl_ms=options.catalog_cache_ttl_ms, engine=engine)
        self._emitter = emitter
        self._logger: NormalizedLogger = normalize_logger(options.logger)
        self._policy = options.policy
        self._overdraft_floor = Decimal(options.overdraft_floor) if options.overdraft_floor is not None else None
        self._default_max_concurrent = options.max_concurrent
        self._default_ttl = options.default_ttl_seconds
        self._lazy_expiry = options.lazy_expiry
        low_balance = options.low_balance
        thresholds = low_balance.thresholds if low_balance is not None else None
        self._low_balance_thresholds = sorted({Decimal(value) for value in thresholds or [0]})
        self._on_low_balance = low_balance.on_trigger if low_balance is not None else None
        self._post_deduction_hooks: set[Callable[[PostDeductionContext], None | Awaitable[None]]] = set()
        if options.post_deduction is not None:
            self._post_deduction_hooks.add(options.post_deduction)

    def _add_post_deduction_hook(
        self,
        hook: Callable[[PostDeductionContext], None | Awaitable[None]],
    ) -> Callable[[], None]:
        """Register an awaited, failure-isolated post-commit deduction hook."""
        self._post_deduction_hooks.add(hook)

        def remove() -> None:
            self._post_deduction_hooks.discard(hook)

        return remove

    def _after_deduction(
        self,
        user_id: str,
        source: PostDeductionSource,
        deduction: DeductionResult,
    ) -> None:
        if not self._post_deduction_hooks:
            return
        context = PostDeductionContext(
            user_id=user_id,
            source=source,
            deduction=deduction,
        )
        for hook in tuple(self._post_deduction_hooks):
            try:
                result = hook(context)
                if inspect.isawaitable(result):
                    wait_for_callback(result)
            except Exception as exc:
                self._logger.warn(
                    "post-deduction hook failed",
                    {
                        "user_id": user_id,
                        "source": source,
                        "error": str(exc),
                    },
                )

    def _pricing_snapshot(self, user_id: str) -> tuple[GetUserPlanResult, PricingEngine, int | None]:
        """Select pricing and its guard from a single assignment read."""
        plan = self._store.get_user_plan(user_id)
        if plan.catalog_version is not None:
            return plan, self.catalog._engine_for_version(plan.catalog_version), plan.catalog_version
        engine, version = self.catalog._snapshot()
        return plan, engine, version

    def _with_fresh_quote[T](self, action: Callable[[], T]) -> T:
        for attempt in range(2):
            try:
                return action()
            except StoreError as error:
                if not error.details or error.details.get("sql_state") != "PZ003":
                    raise
                if attempt:
                    raise StaleQuoteError("Pricing changed before admission", cause=error) from error
                if callable(getattr(self._store, "get_active_catalog", None)):
                    self.catalog.load()
        raise RuntimeError("unreachable")

    def _emit(self, type_: CreditEventType, user_id: str, data: dict[str, Any] | None = None) -> None:
        """Emit a credit lifecycle event. No-op if no emitter is configured."""
        if self._emitter:
            self._emitter.emit(
                CreditEvent(
                    type=type_,
                    timestamp=datetime.now(UTC),
                    user_id=user_id,
                    data=data,
                )
            )

    def _emit_quota_events(self, user_id: str, idempotency_key: str) -> None:
        if self._emitter is None or not self._emitter.has_listeners("credits.quota_blocked", "credits.quota_threshold"):
            return
        try:
            events = self._store.list_quota_events(
                user_id,
                ListQuotaEventsOptions(idempotency_key=idempotency_key, limit=100),
            )
        except Exception as error:
            self._logger.warn("failed to fetch quota events", {"user_id": user_id, "error": str(error)})
            return
        for event in events:
            data = {
                "quota_key": event.quota_key,
                "operation": event.operation,
                "measure": event.measure,
                "threshold_percent": event.threshold_percent,
                "usage_charge_id": event.usage_charge_id,
                "idempotency_key": event.idempotency_key,
            }
            if event.event_type == "blocked":
                self._emit("credits.quota_blocked", user_id, data)
            elif event.event_type == "threshold":
                self._emit("credits.quota_threshold", user_id, data)

    @staticmethod
    def _positive_amount(value: ExactAmount, operation: str) -> Decimal:
        amount = _parse_exact_amount(value, "amount")
        if not amount.is_finite() or amount <= 0:
            raise ValueError(f"{operation} amount must be finite and greater than zero")
        return amount

    @staticmethod
    def _non_negative_amount(value: ExactAmount) -> Decimal:
        amount = _parse_exact_amount(value, "amount")
        if not amount.is_finite() or amount < 0:
            raise ValueError("amount must be finite and non-negative")
        return amount

    def _maybe_lazy_expire(self, user_id: str) -> None:
        if self._lazy_expiry:
            self._run_sweep(False, user_id)

    def get_balance(self, user_id: str) -> BalanceResult:
        """Get a user's current credit balance."""
        self._maybe_lazy_expire(user_id)
        return self._store.get_balance(user_id)

    def add_credits(
        self,
        user_id: str,
        amount: ExactAmount,
        *,
        idempotency_key: str,
        entry_type: str = "adjustment",
        metadata: CreditMetadata | None = None,
        expires_at: datetime | None = None,
        bucket: str | None = None,
    ) -> AddCreditsResult:
        """Add credits and instrument the complete grant boundary."""
        return self._instrumentation.run(
            "credits.grant",
            None,
            lambda: self._add_credits_uninstrumented(
                user_id,
                amount,
                idempotency_key=idempotency_key,
                entry_type=entry_type,
                metadata=metadata,
                expires_at=expires_at,
                bucket=bucket,
            ),
        )

    def _add_credits_uninstrumented(
        self,
        user_id: str,
        amount: ExactAmount,
        *,
        idempotency_key: str,
        entry_type: str = "adjustment",
        metadata: CreditMetadata | None = None,
        expires_at: datetime | None = None,
        bucket: str | None = None,
    ) -> AddCreditsResult:
        """Add credits to a user's account (``amount`` is a ``Decimal``).

        ``bucket`` is an optional bucket key to grant into (see
        :meth:`get_bucket_balances`); omitted resolves to the configured
        ``is_default`` bucket, or ``"default"`` when no buckets are configured.
        """
        effective_idempotency_key = require_stable_key(idempotency_key, "add_credits idempotency_key")
        result = self._store.add_credits(
            user_id,
            self._positive_amount(amount, "add_credits"),
            entry_type,
            metadata,
            expires_at,
            bucket,
            idempotency_key=effective_idempotency_key,
        )
        self._emit(
            "credits.added",
            user_id,
            {
                "entry_id": result.entry_id,
                "amount": result.amount,
                "new_balance": result.new_balance,
                "type": entry_type,
                "idempotent": result.idempotent,
            },
        )
        return result

    def deduct_credits(
        self,
        user_id: str,
        amount: ExactAmount,
        *,
        idempotency_key: str,
        entry_type: str = "adjustment",
        bucket: str | None = None,
        metadata: CreditMetadata | None = None,
    ) -> AddCreditsResult:
        """Deduct a raw credit amount from a user's account.

        Uses the store's ``add_credits`` with the given ``entry_type`` and a
        negative amount. Use this for refund clawbacks and other administrative
        deductions that bypass the usage-based ``deduct()`` flow.

        Args:
            user_id: The user to deduct from.
            amount: The positive amount to deduct (internally negated).
            entry_type: Semantic label (e.g. ``"adjustment"``, ``"refund"``). Must be
                in the SQL allow-list for negative amounts (currently ``adjustment``, ``refund``).
            bucket: The bucket to deduct from.
            metadata: Extra metadata (Pydantic model, passed through to the store).
            idempotency_key: Stable replay key for the ledger mutation.
        """
        effective_idempotency_key = require_stable_key(idempotency_key, "deduct_credits idempotency_key")
        result = self._store.add_credits(
            user_id,
            -self._positive_amount(amount, "deduct_credits"),
            entry_type,
            metadata,
            None,
            bucket,
            idempotency_key=effective_idempotency_key,
        )
        self._emit(
            "credits.deducted",
            user_id,
            {
                "entry_id": result.entry_id,
                "amount": result.amount,
                "new_balance": result.new_balance,
                "entry_type": entry_type,
                "idempotent": result.idempotent,
            },
        )
        if not result.idempotent:
            self._emit_low_balance(user_id, result.new_balance + abs(result.amount), result.new_balance)
            self._after_deduction(
                user_id,
                "raw",
                DeductionResult(
                    entry_id=result.entry_id,
                    user_id=user_id,
                    amount=abs(result.amount),
                    allowance_consumed=Decimal(0),
                    balance_after=result.new_balance,
                    idempotent=False,
                ),
            )
        return result

    def grant_subscription_cycle(
        self,
        user_id: str,
        amount: ExactAmount,
        options: GrantSubscriptionCycleOptions,
    ) -> AddCreditsResult:
        """Grant a subscription cycle and instrument the complete boundary."""
        return self._instrumentation.run(
            "credits.grant_subscription_cycle",
            None,
            lambda: self._grant_subscription_cycle_uninstrumented(user_id, amount, options),
        )

    def _grant_subscription_cycle_uninstrumented(
        self,
        user_id: str,
        amount: ExactAmount,
        options: GrantSubscriptionCycleOptions,
    ) -> AddCreditsResult:
        """Grant a subscription cycle's credits idempotently (safe for webhook redelivery).

        Typical use: a payment-provider webhook (renewal, signup) calls this once
        per cycle. ``idempotency_key`` should be the provider's event id so a
        redelivered webhook is a no-op rather than a double-grant.

        Args:
            user_id: The user whose subscription cycle is renewing.
            amount: The cycle's credit grant (coerced to ``Decimal``).
            options: Typed grant configuration. ``bucket`` is the credit bucket
                to grant into. Requires a store with that bucket configured
                (see :meth:`get_bucket_balances`) — this is deliberate: buckets are
                what let a subscription grant coexist with, and not clobber,
                credits from other sources (purchases, gifts, ...).
                Use the same absolute ``expires_at`` across retries.
                Existing bucket credits are never removed here. Subscription
                renewal policies that replace prior lots run atomically through
                the billing service.
                Plan assignment is a separate operation managed by the caller.
                ``idempotency_key`` should be the provider event id and is passed to the
                store's replay-safe ``add_credits`` so a redelivered webhook
                does not double-grant.

        Returns:
            The ``AddCreditsResult`` for the new cycle's grant.

        """
        expires_at = options.expires_at

        amount_dec = self._positive_amount(amount, "grant_subscription_cycle")

        result = self._store.add_credits(
            user_id,
            amount_dec,
            type="purchase",
            bucket=options.bucket,
            expires_at=expires_at,
            metadata=options.metadata,
            idempotency_key=options.idempotency_key,
        )

        self._emit(
            "credits.cycle_renewed",
            user_id,
            {
                "entry_id": result.entry_id,
                "amount": amount_dec,
                "new_balance": result.new_balance,
                "bucket": options.bucket,
                "idempotency_key": options.idempotency_key,
                "idempotent": result.idempotent,
            },
        )
        return result

    # -- Plan management ------------------------------------------------

    def set_user_plan(
        self,
        user_id: str,
        plan_key: str,
        *,
        plan_assigned_at: datetime | None = None,
    ) -> SetUserPlanResult:
        """Assign a plan to a user and emit a ``credits.plan_changed`` event.

        Args:
            user_id: The user to assign the plan to.
            plan_key: The plan key to assign (e.g. ``"pro"``).
            plan_assigned_at: Anchor for plan-assignment policy windows. When
                omitted, the store uses the current time.

        Returns:
            ``SetUserPlanResult`` confirming the assignment.
        """
        result = self._store.set_user_plan(user_id, plan_key, plan_assigned_at=plan_assigned_at)
        self._emit(
            "credits.plan_changed",
            user_id,
            {
                "user_id": user_id,
                "plan_key": plan_key,
                "plan_assigned_at": result.plan_assigned_at,
                "assignment_state": result.assignment_state,
                "timestamp": datetime.now(UTC),
            },
        )
        return result

    def unset_user_plan(self, user_id: str) -> UnsetUserPlanResult:
        """Clear a user's plan (pauses the allowance period).

        Re-assign a plan via :meth:`set_user_plan` to re-anchor the allowance
        window.

        Args:
            user_id: The user whose plan to clear.
        """
        result = self._store.unset_user_plan(user_id)
        self._emit(
            "credits.plan_changed",
            user_id,
            {
                "user_id": user_id,
                "plan_key": None,
                "timestamp": datetime.now(UTC),
            },
        )
        return result

    def start_plan_migration(
        self,
        from_plan_id: str | None,
        to_plan_id: str,
    ) -> PlanMigrationStartResult:
        """Start a resumable migration between catalog plans."""
        return self._store.start_plan_migration(from_plan_id, to_plan_id)

    def migrate_plan_batch(
        self,
        migration_id: str,
        batch_size: int = 100,
    ) -> PlanMigrationBatchResult:
        """Advance a plan migration by one bounded batch."""
        return self._store.migrate_plan_batch(migration_id, batch_size)

    def get_user_plan(self, user_id: str) -> GetUserPlanResult:
        """Fetch user's current plan (including feature entitlements)."""
        return self._store.get_user_plan(user_id)

    def get_quota_state(
        self,
        user_id: str,
        quota_key: str | None = None,
    ) -> list[QuotaState]:
        """Return current quota windows for a user."""
        return self._store.get_quota_state(user_id, quota_key)

    def list_quota_events(
        self,
        user_id: str,
        options: ListQuotaEventsOptions | None = None,
    ) -> list[QuotaEvent]:
        """List persisted quota threshold and blocking events."""
        return self._store.list_quota_events(user_id, options)

    def check_feature(self, user_id: str, feature: str) -> CheckFeatureResult:
        """Check whether a user's plan has a specific feature entitlement.

        Convenience wrapper around the store's ``check_feature()`` — inspect the
        features dict on a user's plan to gate functionality.

        Presence is distinguished from truthiness: a feature is
        present when its key exists and the value is not ``None``/``False``.
        Numeric ``0`` and empty string ``""`` are therefore *present*.
        - absent / ``None`` / ``False`` => ``has_feature=False``
        - ``True`` / numeric (incl. ``0``) / string (incl. ``""``) => ``has_feature=True``
        """
        return self._store.check_feature(user_id, feature)

    def revoke_credits_by_entry_type(self, user_id: str, entry_type: str) -> RevokeCreditsResult:
        """Revoke all credits of a given transaction type for a user (LIFO across tiers).

        Used by the subscription lifecycle to replace cycle-grant credits on renewal.
        Returns the revoked amount and resulting committed balance. Both SDKs
        emit ``credits.revoked`` when the command removes any credits.
        """
        result = self._store.revoke_credits_by_entry_type(user_id, entry_type)
        if result.revoked > 0:
            self._emit(
                "credits.revoked",
                user_id,
                {
                    "user_id": user_id,
                    "amount": result.revoked,
                    "entry_type": entry_type,
                    "balance_after": result.balance_after,
                },
            )
            self._emit_low_balance(user_id, result.balance_after + result.revoked, result.balance_after)
        return result

    def execute_grant_program(
        self,
        request: ExecuteGrantProgramRequest,
    ) -> list[GrantProgramAwardResult]:
        """Execute an application-driven catalog grant program."""
        return self._instrumentation.run(
            "credits.grant_program",
            None,
            lambda: self._store.execute_grant_program(request),
        )

    # ── Lease lifecycle: atomic admission ───────────────────────────────

    def _preset_policy(self) -> OperationPolicy:
        """Build the default operation policy from the constructor preset."""
        if self._policy == "overdraft":
            return OperationPolicy(
                billing_mode="overdraft",
                max_concurrent=self._default_max_concurrent,
                overdraft_floor=self._overdraft_floor if self._overdraft_floor is not None else Decimal(0),
            )
        return OperationPolicy(
            billing_mode="strict",
            max_concurrent=self._default_max_concurrent,
            overdraft_floor=None,
        )

    def _resolve_policy(
        self,
        user_id: str,
        operation_type: str,
        billing_mode_override: BillingMode | None = None,
        *,
        plan_snapshot: GetUserPlanResult | None = None,
    ) -> OperationPolicy:
        """Resolve policy in precedence order: per-call override, plan, preset.

        A **planless** user (``plan_id`` is ``None``) always gets the constructor
        preset, never silently unlimited. A user *with* a plan gets
        its canonical credit and admission policies, then the explicit per-call
        ``billing_mode``.
        """
        policy = self._preset_policy()

        # Intentionally not catching exceptions: a store outage at plan-fetch time
        # must surface to the caller rather than silently demoting the user to the
        # constructor preset (which can flip a paid/overdraft user to strict_prepaid
        # and block legitimate requests without any signal.
        plan = plan_snapshot if plan_snapshot is not None else self._store.get_user_plan(user_id)

        if plan is not None and plan.plan_id:
            credit_policy = plan.credit_policy
            billing_mode: BillingMode = (
                "overdraft" if credit_policy is not None and credit_policy.type == "credit_line" else "strict"
            )
            overdraft_floor = (
                -credit_policy.credit_limit
                if credit_policy is not None
                and credit_policy.type == "credit_line"
                and credit_policy.credit_limit is not None
                else None
            )
            admission = plan.admission
            max_concurrent = (
                admission.max_in_flight
                if admission is not None and admission.max_in_flight is not None
                else policy.max_concurrent
            )
            operation_admission = admission.operations.get(operation_type) if admission is not None else None
            if operation_admission is not None and operation_admission.max_in_flight is not None:
                max_concurrent = operation_admission.max_in_flight
            policy = OperationPolicy(
                billing_mode=billing_mode,
                max_concurrent=max_concurrent,
                overdraft_floor=overdraft_floor,
            )

        if billing_mode_override is not None:
            policy = policy.model_copy(update={"billing_mode": billing_mode_override})
        return policy

    def _resolve_floor(self, policy: OperationPolicy) -> Decimal:
        """Admission floor for a policy: its credit-line floor, otherwise zero."""
        if policy.billing_mode == "overdraft":
            return policy.overdraft_floor if policy.overdraft_floor is not None else Decimal(0)
        return Decimal(0)

    def _settlement_cost(self, user_id: str, lease_id: str, actual: MetricsOrAmount) -> tuple[Decimal, str | None]:
        """Price leased work using the revision and rate card captured at admission."""
        if not isinstance(actual, UsageMetrics):
            return self._non_negative_amount(actual), None
        context = self._store.get_lease_pricing_context(user_id, lease_id)
        if context is None:
            raise LeaseNotFoundError(f"Lease not found. User={user_id}")
        if context.operation is not None and context.operation != actual.operation:
            raise ValueError("usage metrics operation must match the reserved operation")
        engine = self.catalog._engine_for_version(context.catalog_version)
        rate_card = context.rate_card or engine.get_rate_card_for_plan(context.plan_key)
        breakdown = engine.calculate(actual, rate_card=rate_card)
        model = actual.dimensions.get("model")
        return breakdown.total, model if isinstance(model, str) else None

    def _raise_lease_error(self, error: str, user_id: str, amount: Decimal) -> None:
        """Map a store business code to the corresponding typed exception."""
        if error in ("concurrency_limit", "max_concurrent_reached"):
            raise ConcurrencyLimitError(f"Concurrency limit reached. User={user_id}")
        if error == "idempotency_conflict":
            raise IdempotencyConflictError(f"Idempotency key conflicts with a prior request. User={user_id}")
        if error == "quota_exceeded":
            raise QuotaExceededError(f"Usage quota exceeded. User={user_id}")
        if error == "feature_not_entitled":
            raise FeatureNotEntitledError(f"Feature not entitled. User={user_id}")
        if error == "operation_cancelled":
            raise OperationCancelledError(f"Operation was cancelled. User={user_id}")
        if error == "operation_not_allowed":
            raise OperationNotAllowedError(f"Operation is not allowed. User={user_id}")
        if error in ("insufficient_credits", "insufficient_headroom"):
            raise InsufficientCreditsError(f"Insufficient credits. User={user_id}, requested={amount}")
        if error in ("lease_expired", "expired_lease"):
            raise LeaseExpiredError(f"Lease expired. User={user_id}")
        if error in ("lease_not_found", "not_found", "missing_lease"):
            raise LeaseNotFoundError(f"Lease not found. User={user_id}")
        if error in ("released_lease", "settled_lease"):
            raise LeaseNotFoundError(f"Lease is already finalized. User={user_id}")
        if error == "settlement_conflict":
            raise StoreError(f"Lease operation failed: {error}. User={user_id}")
        if error in ("missing_quota_measure", "invalid_measure", "policy_mismatch"):
            raise ConfigError(f"Invalid operation policy for user {user_id}: {error}")
        if error in ("invalid_amount", "invalid_request"):
            raise ValueError(f"Invalid amount: {amount}")
        raise CreditError(f"Operation failed: {error}. User={user_id}")

    def reserve(
        self,
        user_id: str,
        metrics_or_amount: MetricsOrAmount,
        options: ReserveOptions,
    ) -> LeaseResult:
        """Reserve credits and instrument the complete admission boundary."""
        return self._instrumentation.run(
            "credits.reserve",
            None,
            lambda: self._with_fresh_quote(lambda: self._reserve_uninstrumented(user_id, metrics_or_amount, options)),
        )

    def _reserve_uninstrumented(
        self,
        user_id: str,
        metrics_or_amount: MetricsOrAmount,
        options: ReserveOptions,
    ) -> LeaseResult:
        """Atomically acquire a lease — the only authoritative admission control.

        Resolves the effective policy, enforces ``feature``, sizes the hold
        from ``metrics_or_amount`` (worst-case in strict, estimate in overdraft — the
        caller chooses what to pass), and calls the store's atomic ``create_lease``.

        The store's ``create_lease`` is allowance-aware: remaining free allowance is
        added to the effective headroom so free-tier users are not falsely rejected
        for worst-case holds they can cover with allowance.

        ``model`` is inferred from ``UsageMetrics`` when passed; for raw
        ``Decimal``/``int`` amounts use ``options.model`` so quota checks and
        analytics remain accurate.

        ``feature`` is the canonical entitlement key checked at admission.

        On any business failure raises the coherent typed exception; on success emits
        ``credits.reserved`` and returns the :class:`LeaseResult`.
        """
        effective_operation = (
            options.operation_type
            if options.operation_type is not None
            else metrics_or_amount.operation
            if isinstance(metrics_or_amount, UsageMetrics)
            else "usage"
        )
        if isinstance(metrics_or_amount, UsageMetrics) and effective_operation != metrics_or_amount.operation:
            raise ValueError("operation_type must match the usage metrics operation")
        plan = None
        expected_version = None
        if isinstance(metrics_or_amount, UsageMetrics):
            plan, engine, expected_version = self._pricing_snapshot(user_id)
            amount = engine.calculate(metrics_or_amount, rate_card=plan.rate_card).total
            dimension_model = metrics_or_amount.dimensions.get("model")
            derived_model = dimension_model if isinstance(dimension_model, str) else None
        else:
            amount, derived_model = self._non_negative_amount(metrics_or_amount), None
        if options.estimated_amount is not None:
            amount = max(amount, self._non_negative_amount(options.estimated_amount))
        policy = self._resolve_policy(
            user_id,
            effective_operation,
            options.billing_mode,
            plan_snapshot=plan,
        )
        floor = self._resolve_floor(policy)
        # When caller passes a raw Decimal/int (no model in metrics), fall back to
        # the explicit ``model`` kwarg so cap checks and analytics are not blind.
        effective_model = derived_model if derived_model is not None else options.model
        ttl_seconds = options.ttl if options.ttl is not None else self._default_ttl
        measures = _rated_measures(metrics_or_amount) if isinstance(metrics_or_amount, UsageMetrics) else {}
        dimensions = _rated_dimensions(metrics_or_amount) if isinstance(metrics_or_amount, UsageMetrics) else {}
        lease_idempotency_key = options.idempotency_key

        result = self._store.create_lease(
            user_id,
            amount,
            effective_operation,
            CreateLeaseOptions(
                expected_plan_id=plan.plan_id if plan is not None else None,
                expected_revision_no=expected_version,
                billing_mode=policy.billing_mode,
                floor=floor,
                max_concurrent=policy.max_concurrent,
                ttl_seconds=ttl_seconds,
                model=effective_model,
                overdraft_floor=policy.overdraft_floor,
                metadata=CreditMetadata(
                    **_caller_metadata(options.metadata, rated=isinstance(metrics_or_amount, UsageMetrics))
                ),
                feature=options.feature,
                region=region if isinstance(region := dimensions.get("region"), str) else None,
                idempotency_key=lease_idempotency_key,
                measures=measures,
                dimensions=dimensions,
            ),
        )

        if result.error is not None:
            self._emit(
                "credits.deduct_failed",
                user_id,
                {
                    "error": result.error,
                    "amount": amount,
                    "stage": "reserve",
                    "operation_type": effective_operation,
                },
            )
            if result.error == "quota_exceeded":
                self._emit_quota_events(user_id, lease_idempotency_key)
            self._raise_lease_error(result.error, user_id, amount)

        if (
            result.lease_id is None
            or result.amount is None
            or result.minimum_balance is None
            or result.expires_at is None
        ):
            raise StoreError("successful lease result is missing committed fields")

        self._emit(
            "credits.reserved",
            user_id,
            {
                "lease_id": result.lease_id,
                "amount": result.amount,
                "available": result.available,
                "billing_mode": result.billing_mode,
                "operation_type": effective_operation,
                "expires_at": result.expires_at,
            },
        )
        self._emit_quota_events(user_id, lease_idempotency_key)
        return result

    def settle(
        self,
        user_id: str,
        lease_id: str,
        metrics_or_amount: MetricsOrAmount,
        options: SettleOptions | None = None,
    ) -> DeductionResult:
        """Settle a reservation and instrument the complete charge boundary."""
        return self._instrumentation.run(
            "credits.settle",
            None,
            lambda: self._settle_uninstrumented(user_id, lease_id, metrics_or_amount, options),
        )

    def _settle_uninstrumented(
        self,
        user_id: str,
        lease_id: str,
        metrics_or_amount: MetricsOrAmount,
        options: SettleOptions | None = None,
    ) -> DeductionResult:
        """Charge the actual cost against a lease and finalize it.

        De-clamped: bills the full actual cost even if it exceeds the lease hold
        (overdraft). Emits ``credits.deducted``, then low-balance and overdraft
        signals as applicable. ``feature`` re-supplies the entitlement key passed
        to :meth:`reserve`.
        """
        options = options or SettleOptions()
        amount, model = self._settlement_cost(user_id, lease_id, metrics_or_amount)
        effective_idempotency_key = options.idempotency_key or f"lease:{lease_id}:settle"

        if isinstance(metrics_or_amount, UsageMetrics):
            tx_meta = self._build_tx_metadata(
                metrics_or_amount,
                amount,
                effective_idempotency_key,
                options.metadata,
            )
            measures = tx_meta.measures or {}
            dimensions = tx_meta.dimensions or {}
        else:
            base: dict[str, Any] = _caller_metadata(options.metadata)
            base["idempotency_key"] = effective_idempotency_key
            tx_meta = CreditMetadata(**base)
            measures = {}
            dimensions = {}

        settle_options = SettleLeaseOptions(
            idempotency_key=effective_idempotency_key,
            model=model,
            metadata=tx_meta,
            feature=options.feature,
            region=region if isinstance(region := dimensions.get("region"), str) else None,
            measures=measures,
            dimensions=dimensions,
        )
        result = self._store.settle_lease(
            user_id,
            lease_id,
            amount,
            settle_options,
        )
        if result.error:
            self._emit(
                "credits.deduct_failed",
                user_id,
                {"error": result.error, "amount": amount, "stage": "settle", "lease_id": lease_id},
            )
            if result.error == "quota_exceeded":
                self._emit_quota_events(user_id, effective_idempotency_key)
            if result.error in ("lease_expired", "expired_lease"):
                self._emit("credits.lease_expired", user_id, {"lease_id": lease_id})
            self._raise_lease_error(result.error, user_id, amount)

        if result.balance_after is None:
            raise StoreError("settle_lease succeeded without a committed balance")

        self._emit(
            "credits.deducted",
            user_id,
            {
                "entry_id": result.entry_id,
                "amount": result.amount,
                "allowance_consumed": result.allowance_consumed,
                "balance_after": result.balance_after,
                "model": model,
                "lease_id": lease_id,
                "idempotent": result.idempotent,
            },
        )

        self._post_charge_signals(user_id, result)
        if not result.idempotent:
            self._emit_quota_events(user_id, effective_idempotency_key)
            self._after_deduction(user_id, "settle", result)
        return result

    def release(self, user_id: str, lease_id: str) -> ReleaseResult:
        """Release a lease without charging; safe to repeat after failed or aborted work."""
        return self._instrumentation.run(
            "credits.release",
            None,
            lambda: self._release_uninstrumented(user_id, lease_id),
        )

    def _release_uninstrumented(self, user_id: str, lease_id: str) -> ReleaseResult:
        result = self._store.release_lease(user_id, lease_id)
        if result.released:
            self._emit(
                "credits.reservation_released",
                user_id,
                {"lease_id": lease_id, "reason": result.reason},
            )
        return result

    def renew(self, user_id: str, lease_id: str, ttl: int | None = None) -> LeaseResult:
        """Extend an active lease without changing its captured policy snapshot."""
        ttl_seconds = ttl if ttl is not None else self._default_ttl
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1:
            raise ValueError("ttl must be a positive integer")
        result = self._store.renew_lease(user_id, lease_id, ttl_seconds)
        if result.error:
            if result.error in ("lease_expired", "expired_lease"):
                self._emit("credits.lease_expired", user_id, {"lease_id": lease_id})
            self._raise_lease_error(result.error, user_id, Decimal(0))
        return result

    def can_afford(
        self,
        user_id: str,
        metrics_or_amount: MetricsOrAmount,
        options: CanAffordOptions | None = None,
    ) -> CanAffordResult:
        """Advisory affordability check — UI only, non-locking, and potentially stale.

        ``spendable`` in the result reflects the user's effective spending power:
        ``balance − active holds + allowance_remaining − protected_floor``.
        This matches the headroom
        ``reserve`` uses so the Send-button check agrees with the admission gate
        Never use this as an admission gate; only ``reserve`` is authoritative.
        """
        options = options or CanAffordOptions()
        feature = options.feature
        if (
            isinstance(metrics_or_amount, UsageMetrics)
            and options.operation_type is not None
            and options.operation_type != metrics_or_amount.operation
        ):
            raise ValueError("operation_type must match the usage metrics operation")
        plan = None
        if isinstance(metrics_or_amount, UsageMetrics):
            plan, engine, _ = self._pricing_snapshot(user_id)
            worst_case = engine.calculate(metrics_or_amount, rate_card=plan.rate_card).total
        else:
            worst_case = self._non_negative_amount(metrics_or_amount)
        avail = self._store.get_available(user_id)

        operation = options.operation_type or (
            metrics_or_amount.operation if isinstance(metrics_or_amount, UsageMetrics) else "usage"
        )
        try:
            if plan is None:
                plan = self._store.get_user_plan(user_id)
            policy = self._resolve_policy(
                user_id,
                operation,
                options.billing_mode,
                plan_snapshot=plan,
            )
        except Exception:
            return CanAffordResult(
                affordable=False,
                spendable=avail.available,
                worst_case=worst_case,
                reason="policy_unavailable",
            )
        floor = self._resolve_floor(policy)

        # Include remaining free allowance in the effective spendable amount so the
        # advisory check agrees with what create_lease will actually admit.
        allowance_credit = Decimal(0)
        try:
            ar = self._store.check_allowance(user_id)
            allowance_credit = ar.allowance_remaining if ar is not None else Decimal(0)
        except Exception as exc:
            self._logger.debug(
                "allowance fetch failed in can_afford",
                {"error": str(exc)},
            )  # advisory: fail open

        spendable = avail.available + allowance_credit - floor

        affordable = True
        reason: str | None = None
        if feature is not None:
            check = self._store.check_feature(user_id, feature)
            if not check.has_feature:
                affordable = False
                reason = "feature_not_entitled"
        deferred_mapping = plan.admission.deferred_settlement if plan and plan.plan_id and plan.admission else {}
        mapped_feature = deferred_mapping.get(operation)
        deferred = worst_case == 0 and feature is not None and mapped_feature == feature
        net = avail.available + allowance_credit
        deferred_without_headroom = deferred and net <= 0
        free_unmapped = worst_case == 0 and bool(deferred_mapping) and mapped_feature is None
        ordinary_without_headroom = not deferred and not free_unmapped and spendable < worst_case
        insufficient = deferred_without_headroom or ordinary_without_headroom
        if affordable and insufficient:
            affordable = False
            reason = "insufficient_credits"

        return CanAffordResult(
            affordable=affordable,
            spendable=spendable,
            worst_case=worst_case,
            reason=reason,
        )

    def get_available(self, user_id: str) -> AvailableResult:
        """Return advisory ``available = balance − Σ active holds`` for UI display."""
        return self._store.get_available(user_id)

    def get_bucket_balances(self, user_id: str) -> BucketBalancesResult:
        """Per-bucket balance breakdown for a user (pure read, no event — matches
        :meth:`get_balance`/:meth:`get_available`)."""
        return self._store.get_bucket_balances(user_id)

    def check_allowance(self, user_id: str) -> AllowanceResult | None:
        """Get the database-owned current allowance window."""
        return self._store.check_allowance(user_id)

    def run_billed(
        self,
        user_id: str,
        options: RunBilledOptions,
    ) -> RunBilledResult:
        """One-call shortcut wiring reserve → do_work → settle.

        ``options.do_work`` runs the operation and returns ``(result, actual)`` where
        ``actual`` is the real usage metrics (or amount) to settle. On any exception
        from ``do_work`` the lease is released and the error re-raised. For long jobs
        ``do_work`` may call :meth:`renew`. A crash between reserve and settle is
        covered by the lease TTL (and the store's reaper).

        ``feature`` names an entitlement required by both admission and
        settlement. The database remains the authoritative policy gate.
        """
        operation = self.begin_billed_operation(user_id, options)
        try:
            work_result, actual = options.do_work()
        except Exception:
            try:
                operation.release()
            except Exception as cleanup_error:
                self._logger.warn("failed to release lease after work failure", {"error": str(cleanup_error)})
            raise

        # Never release after successful work: a failed settle may have an
        # unknown commit outcome and is replay-safe through operation_key.
        deduction = retry_bursar_operation(
            operation.settle,
            actual,
            retry_options=BursarRetryOptions(max_attempts=options.settlement_attempts),
        )
        return RunBilledResult(result=work_result, deduction=deduction)

    async def run_billed_async(
        self,
        user_id: str,
        options: RunBilledAsyncOptions,
    ) -> RunBilledResult:
        """Async counterpart to :meth:`run_billed`."""

        # Cancelling the caller cannot interrupt a synchronous reservation already
        # running in a worker. Keep its result available so we can release the hold.
        reservation = asyncio.create_task(asyncio.to_thread(self.begin_billed_operation, user_id, options))
        try:
            operation = await asyncio.shield(reservation)
            work_result, actual = await options.do_work()
        except (Exception, asyncio.CancelledError):
            if reservation.done() and (reservation.cancelled() or reservation.exception() is not None):
                raise
            try:
                operation = await reservation
                await asyncio.to_thread(operation.release)
            except Exception as cleanup_error:
                self._logger.warn("failed to release lease after work failure", {"error": str(cleanup_error)})
            raise
        deduction = await asyncio.to_thread(
            retry_bursar_operation,
            operation.settle,
            actual,
            retry_options=BursarRetryOptions(max_attempts=options.settlement_attempts),
        )
        return RunBilledResult(result=work_result, deduction=deduction)

    def begin_billed_operation(
        self,
        user_id: str,
        options: BeginBilledOperationOptions,
    ) -> BilledOperation:
        """Acquire a replay-safe lease for a complete billable operation."""

        lease = self.reserve(
            user_id,
            options.estimate,
            ReserveOptions(
                operation_type=options.operation_type,
                estimated_amount=options.estimated_amount,
                billing_mode=options.billing_mode,
                ttl=options.ttl,
                feature=options.feature,
                metadata=options.metadata,
                idempotency_key=scope_stable_key(options.operation_key, "reserve", field="operation_key"),
            ),
        )
        if lease.lease_id is None:
            raise StoreError("successful lease result is missing lease_id")
        return BilledOperation(
            _service=self,
            user_id=user_id,
            lease_id=lease.lease_id,
            operation_key=options.operation_key,
            feature=options.feature,
            metadata=options.metadata,
        )

    def resume_billed_operation(
        self,
        user_id: str,
        lease_id: str,
        operation_key: str,
        *,
        feature: str | None = None,
        metadata: CreditMetadata | None = None,
    ) -> BilledOperation:
        """Recreate a handle from durable callback/job state."""

        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string")
        if not isinstance(lease_id, str) or not lease_id.strip():
            raise ValueError("lease_id must be a non-empty string")
        operation_key = require_stable_key(operation_key, "operation_key")
        return BilledOperation(
            _service=self,
            user_id=user_id,
            lease_id=lease_id,
            operation_key=operation_key,
            feature=feature,
            metadata=metadata,
        )

    # ── Low-balance and overdraft signals ───────────────────────────────

    def _post_charge_signals(self, user_id: str, result: DeductionResult) -> None:
        """Emit overdraft, floor-breach, and multi-level low_balance after a charge.

        Overdraft (balance < 0) is always signalled. Explicit low-balance
        thresholds are non-blocking operational signals.

        Idempotent replays are skipped entirely at the top: re-emitting overdraft
        or floor_breach with the *original* balance figures against the *current*
        live balance would produce spurious duplicate events.
        """
        if result.idempotent:
            return

        if result.balance_after is None:
            raise StoreError("credit deduction succeeded without a committed balance")

        if result.balance_after < 0:
            self._emit("credits.overdraft", user_id, {"balance": result.balance_after, "amount": result.amount})

        # balance_before must account for BOTH the net charge (result.amount) AND any
        # free-allowance consumption (result.allowance_consumed).  result.amount is the
        # net debit to the balance; allowance does not touch the balance, so:
        #   balance_before = balance_after + net  (always correct, unchanged)
        # This comment exists to document that allowance_consumed is intentionally
        # excluded: balance only moves by the net debit.
        balance_after = result.balance_after
        balance_before = balance_after + result.amount
        self._emit_low_balance(user_id, balance_before, balance_after)

    def _emit_low_balance(
        self, user_id: str, balance_before: Decimal, balance_after: Decimal, context: dict[str, Any] | None = None
    ) -> None:
        """Emit an edge-triggered low-balance event at the deepest crossed level."""
        for threshold in self._low_balance_thresholds:
            if balance_before > threshold >= balance_after:
                self._fire_low_balance(user_id, balance_after, threshold, context)
                break

    def _fire_low_balance(
        self, user_id: str, balance: Decimal, threshold: Decimal, context: dict[str, Any] | None = None
    ) -> None:
        """Emit ``credits.low_balance`` and invoke the non-blocking ``on_low_balance``."""
        data = {**(context or {}), "balance": balance, "threshold": threshold}
        self._emit("credits.low_balance", user_id, data)
        if self._on_low_balance is not None:
            event = CreditEvent(type="credits.low_balance", timestamp=datetime.now(UTC), user_id=user_id, data=data)
            try:
                result = self._on_low_balance(event)
                if inspect.isawaitable(result):
                    wait_for_callback(result)
            except Exception as exc:  # never fail a committed operation because of a handler
                self._logger.error(
                    "on_low_balance handler failed",
                    {"user_id": user_id, "error": str(exc)},
                )

    def _build_tx_metadata(
        self,
        metrics: UsageMetrics,
        breakdown_total: Decimal,
        idempotency_key: str,
        metadata: CreditMetadata | None,
    ) -> CreditMetadata:
        """Build ledger metadata: caller fields first, system fields last.

        System-owned keys (``idempotency_key``, ``model``, ``breakdown_total``)
        are applied after caller metadata so they always win.
        """
        base: dict[str, Any] = _caller_metadata(metadata, rated=True)
        # Protected system fields come last so callers cannot overwrite them.
        base["operation"] = metrics.operation
        base["measures"] = _rated_measures(metrics)
        base["dimensions"] = _rated_dimensions(metrics)
        base["breakdownTotal"] = format(breakdown_total, ".6f")
        base["idempotency_key"] = idempotency_key
        return CreditMetadata(**base)

    def _raise_deduct_error(
        self,
        error: str,
        user_id: str,
        cost: Decimal,
        metrics: UsageMetrics,
        feature: str | None = None,
    ) -> None:
        self._emit(
            "credits.deduct_failed",
            user_id,
            {
                "amount": cost,
                "model": metrics.dimensions.get("model"),
                "error": error,
                "feature": feature,
            },
        )
        if error == "idempotency_conflict":
            raise IdempotencyConflictError(f"Idempotency key conflicts with a prior request. User={user_id}")
        if error == "quota_exceeded":
            raise QuotaExceededError(f"Usage quota exceeded. User={user_id}")
        if error == "feature_not_entitled":
            raise FeatureNotEntitledError(f"Feature not entitled. User={user_id}")
        if error == "operation_cancelled":
            raise OperationCancelledError(f"Operation was cancelled. User={user_id}")
        if error == "operation_not_allowed":
            raise OperationNotAllowedError(f"Operation is not allowed. User={user_id}")
        if error in {"missing_quota_measure", "invalid_measure", "policy_mismatch"}:
            raise ConfigError(f"Deduction configuration is invalid: {error}. User={user_id}")
        if error in {"insufficient_credits", "insufficient_headroom"}:
            raise InsufficientCreditsError(f"Insufficient credits. User={user_id}, requested={cost}")
        if error in {"invalid_amount", "invalid_request"}:
            raise ValueError(f"Invalid deduction amount: {cost}")
        raise StoreError(f"Credit deduction failed: {error}. User={user_id}, requested={cost}")

    def deduct(
        self,
        user_id: str,
        metrics: UsageMetrics,
        *,
        idempotency_key: str,
        metadata: CreditMetadata | None = None,
        feature: str | None = None,
    ) -> DeductionResult:
        """Deduct priced usage and instrument the complete charge boundary."""
        return self._instrumentation.run(
            "credits.deduct",
            None,
            lambda: self._with_fresh_quote(
                lambda: self._deduct_uninstrumented(
                    user_id,
                    metrics,
                    idempotency_key=idempotency_key,
                    metadata=metadata,
                    feature=feature,
                )
            ),
        )

    def _deduct_uninstrumented(
        self,
        user_id: str,
        metrics: UsageMetrics,
        *,
        idempotency_key: str,
        metadata: CreditMetadata | None = None,
        feature: str | None = None,
        flat_job: bool = False,
    ) -> DeductionResult:
        """Calculate the cost and charge it in one atomic store transaction.

        The flow is thin: ``breakdown = engine.calculate(metrics)`` →
        ``cost = breakdown.total`` (a ``Decimal``, charged exactly with **no**
        truncation) → ``store.deduct_with_allowance(...)``. Usage recording,
        allowance consumption,
        entitlement, quota enforcement, and the debit all commit (or
        roll back) together inside the store. The manager only
        maps the returned ``error`` code to a typed exception and emits events.

        Args:
            user_id: The user to charge.
            metrics: Usage metrics (model, tokens, tool calls, etc.).
            idempotency_key: Stable user-scoped key for idempotent replay.
            metadata: Extra metadata to attach to the transaction.
            feature: Optional entitlement key checked by the store.

        Returns:
            ``DeductionResult`` whose ``amount`` is the net (positive) charge to
            the balance after free allowance.

        Raises:
            CatalogNotLoadedError: If the catalog has not been loaded.
            InsufficientCreditsError: If the balance floor would be breached.
        """
        self._maybe_lazy_expire(user_id)
        # 1) Calculate cost as an exact Decimal with no truncation.
        plan, engine, expected_version = self._pricing_snapshot(user_id)
        if flat_job:
            pricing = engine._config.pricing
            operation = pricing.operations.get(metrics.operation) if pricing is not None else None
            measures = {"jobs": Decimal(1)} if operation is not None and "jobs" in operation.measures else {}
            metrics = UsageMetrics(operation=metrics.operation, measures=measures)
        breakdown = engine.calculate(metrics, rate_card=plan.rate_card)
        cost = breakdown.total

        # 2) One atomic transaction records zero-cost usage too, so
        # authorization, quotas, and usage history cannot be bypassed by a free
        # rate.
        effective_idempotency_key = require_stable_key(idempotency_key, "deduct idempotency_key")
        tx_meta = self._build_tx_metadata(
            metrics,
            breakdown.total,
            effective_idempotency_key,
            metadata,
        )
        model_dimension = metrics.dimensions.get("model")
        region_dimension = metrics.dimensions.get("region")
        result = self._store.deduct_with_allowance(
            user_id,
            cost,
            idempotency_key=effective_idempotency_key,
            expected_plan_id=plan.plan_id,
            expected_revision_no=expected_version,
            operation=metrics.operation,
            feature=feature,
            model=model_dimension if isinstance(model_dimension, str) else None,
            region=region_dimension if isinstance(region_dimension, str) else None,
            measures=tx_meta.measures,
            dimensions=tx_meta.dimensions,
            metadata=tx_meta,
        )

        # 4) Error path: emit a failure event and raise the typed exception.
        #    Never emit a success event here.
        if result.error is not None:
            if result.error == "quota_exceeded":
                self._emit_quota_events(user_id, effective_idempotency_key)
            self._raise_deduct_error(result.error, user_id, cost, metrics, feature)

        if result.balance_after is None:
            raise StoreError("credit deduction succeeded without a committed balance")

        # 5) Success path.
        self._emit(
            "credits.deducted",
            user_id,
            {
                "entry_id": result.entry_id,
                "amount": result.amount,
                "allowance_consumed": result.allowance_consumed,
                "balance_after": result.balance_after,
                "model": metrics.dimensions.get("model"),
                "idempotent": result.idempotent,
            },
        )

        # Edge-triggered low balance: multi-level if configured, otherwise
        # single-threshold — see _emit_low_balance for the shared logic used by
        # both the direct-deduct path and the lease/settle path.
        if not result.idempotent:
            balance_before = result.balance_after + result.amount
            self._emit_low_balance(user_id, balance_before, result.balance_after)
            self._emit_quota_events(user_id, effective_idempotency_key)
            self._after_deduction(user_id, "deduct", result)

        return result

    def record_usage(
        self,
        user_id: str,
        metrics: UsageMetrics,
        *,
        idempotency_key: str,
        metadata: CreditMetadata | None = None,
    ) -> UsageRecordResult:
        return self._with_fresh_quote(
            lambda: self._record_usage_quoted(user_id, metrics, idempotency_key=idempotency_key, metadata=metadata)
        )

    def _record_usage_quoted(
        self,
        user_id: str,
        metrics: UsageMetrics,
        *,
        idempotency_key: str,
        metadata: CreditMetadata | None = None,
    ) -> UsageRecordResult:
        """Record priced usage without debiting the account again.

        This supports priced usage receipts that should be retained without
        affecting the account balance, such as externally billed usage.
        """
        plan, engine, expected_version = self._pricing_snapshot(user_id)
        effective_idempotency_key = require_stable_key(idempotency_key, "record_usage idempotency_key")
        breakdown = engine.calculate(metrics, rate_card=plan.rate_card)
        tx_meta = self._build_tx_metadata(
            metrics,
            breakdown.total,
            effective_idempotency_key,
            metadata,
        )
        model_dimension = metrics.dimensions.get("model")
        region_dimension = metrics.dimensions.get("region")
        result = self._store.record_usage(
            user_id,
            metrics.operation,
            breakdown.total,
            idempotency_key=effective_idempotency_key,
            expected_plan_id=plan.plan_id,
            expected_revision_no=expected_version,
            model=model_dimension if isinstance(model_dimension, str) else None,
            region=region_dimension if isinstance(region_dimension, str) else None,
            measures=tx_meta.measures,
            dimensions=tx_meta.dimensions,
            metadata=tx_meta,
        )
        if result.error is not None:
            if result.error == "idempotency_conflict":
                raise IdempotencyConflictError(f"Idempotency key conflicts with a prior request. User={user_id}")
            raise StoreError(f"Usage record failed: {result.error}")
        if result.usage_id is None:
            raise StoreError("successful usage record is missing usage_id")
        return result

    def deduct_flat_job(
        self,
        user_id: str,
        job_name: str,
        *,
        idempotency_key: str,
        metadata: CreditMetadata | None = None,
        feature: str | None = None,
    ) -> DeductionResult:
        """Deduct the configured fixed cost for one named job."""
        return self._instrumentation.run(
            "credits.deduct",
            None,
            lambda: self._with_fresh_quote(
                lambda: self._deduct_uninstrumented(
                    user_id,
                    UsageMetrics(operation=job_name),
                    idempotency_key=idempotency_key,
                    metadata=metadata,
                    feature=feature,
                    flat_job=True,
                )
            ),
        )

    def refund_credits(
        self,
        entry_id: str,
        *,
        idempotency_key: str,
        amount: ExactAmount | None = None,
        reason: str | None = None,
        metadata: CreditMetadata | None = None,
    ) -> RefundResult:
        """Refund a credit charge and instrument the complete boundary."""
        return self._instrumentation.run(
            "credits.refund",
            None,
            lambda: self._refund_credits_uninstrumented(
                entry_id,
                idempotency_key=idempotency_key,
                amount=amount,
                reason=reason,
                metadata=metadata,
            ),
        )

    def _refund_credits_uninstrumented(
        self,
        entry_id: str,
        *,
        idempotency_key: str,
        amount: ExactAmount | None = None,
        reason: str | None = None,
        metadata: CreditMetadata | None = None,
    ) -> RefundResult:
        """Refund a previous credit deduction.

        Args:
            entry_id: The transaction to refund.
            amount: Optional partial refund amount. Full refund if omitted.
            reason: Optional reason for the refund.
            metadata: Extra metadata to attach to the refund entry.
            idempotency_key: Stable replay key for the refund mutation.

        Returns:
            ``RefundResult`` with the refund ledger entry details.

        Raises:
            RefundError: On over-refund, duplicate, wrong-type, or missing-entry
                failures. ``credits.refund_failed`` is emitted and no success
                event fires.
        """
        effective_idempotency_key = require_stable_key(idempotency_key, "refund_credits idempotency_key")
        refund_amount = self._positive_amount(amount, "refund_credits") if amount is not None else None
        result = self._store.refund_credits(
            entry_id,
            idempotency_key=effective_idempotency_key,
            amount=refund_amount,
            reason=reason,
            metadata=metadata,
        )

        # Check the error before emitting: a failed, duplicate, or over-refund
        # must never fire a success event.
        if result.error is not None:
            if result.user_id is not None:
                self._emit(
                    "credits.refund_failed",
                    result.user_id,
                    {
                        "entry_id": entry_id,
                        "error": result.error,
                        "reason": reason,
                    },
                )
            raise RefundError(f"Refund rejected: {result.error}")

        if (
            result.user_id is None
            or result.refund_entry_id is None
            or result.amount is None
            or result.new_balance is None
        ):
            raise StoreError("successful refund result is missing committed fields")

        self._emit(
            "credits.refunded",
            result.user_id,
            {
                "entry_id": entry_id,
                "refund_entry_id": result.refund_entry_id,
                "amount": result.amount,
                "new_balance": result.new_balance,
                "reason": reason,
            },
        )
        return result

    def deduct_team(
        self,
        team_id: str,
        user_id: str,
        metrics: UsageMetrics,
        *,
        idempotency_key: str,
        metadata: CreditMetadata | None = None,
    ) -> TeamDeductionResult:
        return self._with_fresh_quote(
            lambda: self._deduct_team_quoted(
                team_id, user_id, metrics, idempotency_key=idempotency_key, metadata=metadata
            )
        )

    def _deduct_team_quoted(
        self,
        team_id: str,
        user_id: str,
        metrics: UsageMetrics,
        *,
        idempotency_key: str,
        metadata: CreditMetadata | None = None,
    ) -> TeamDeductionResult:
        """Deduct from a team's shared balance pool.

        Calculates cost via the pricing engine, then debits the team pool.

        Args:
            team_id: The team's UUID.
            user_id: The user to attribute the deduction to.
            metrics: Usage metrics (model, tokens, etc.).
            idempotency_key: Stable replay key for the team debit.
            metadata: Extra metadata.

        Returns:
            ``TeamDeductionResult`` with ledger entry details.
        """
        effective_idempotency_key = require_stable_key(idempotency_key, "deduct_team idempotency_key")
        self._maybe_lazy_expire(user_id)
        plan, engine, expected_version = self._pricing_snapshot(user_id)
        breakdown = engine.calculate(metrics, rate_card=plan.rate_card)
        cost = breakdown.total  # exact Decimal, no truncation

        team_metadata = self._build_tx_metadata(metrics, cost, effective_idempotency_key, metadata)
        result = self._store.deduct_team(
            team_id,
            user_id,
            cost,
            team_metadata,
            idempotency_key=effective_idempotency_key,
            expected_plan_id=plan.plan_id,
            expected_revision_no=expected_version,
        )

        # Consistent with deduct(): on error emit a failure event and raise
        # rather than returning a silent error result.
        if result.error:
            self._emit(
                "credits.deduct_failed",
                user_id,
                {
                    "error": result.error,
                    "amount": cost,
                    "team_id": team_id,
                    "deduct_type": "team",
                },
            )
            if result.error == "member_spend_cap_exceeded":
                raise CapReachedError(
                    f"Team member spend cap exceeded. Team={team_id}, user={user_id}, requested={cost}"
                )
            if result.error == "idempotency_conflict":
                raise IdempotencyConflictError(f"Team idempotency key conflicts with a prior request. Team={team_id}")
            if result.error == "not_team_member":
                raise OperationNotAllowedError(f"Active team membership is required. Team={team_id}, user={user_id}")
            if result.error in ("insufficient_credits", "insufficient_headroom"):
                raise InsufficientCreditsError(f"Insufficient team credits. Team={team_id}, user={user_id}")
            raise StoreError(f"Team deduction failed: {result.error}. Team={team_id}, user={user_id}")

        if result.team_balance_after is None:
            raise StoreError("team deduction succeeded without a committed balance")

        self._emit(
            "credits.deducted",
            user_id,
            {
                "entry_id": result.entry_id,
                "amount": result.amount,
                "team_balance_after": result.team_balance_after,
                "team_id": team_id,
                "deduct_type": "team",
            },
        )
        if not result.idempotent:
            self._emit_low_balance(
                user_id, result.team_balance_after + result.amount, result.team_balance_after, {"team_id": team_id}
            )
        return result

    def _run_sweep(self, dry_run: bool, user_id: str | None = None) -> SweepResult:
        """Run one bounded expiry-worker batch."""
        result = self._store.sweep_expired_credits(dry_run=dry_run, user_id=user_id)
        if not dry_run and result.expired_count > 0:
            self._emit(
                "credits.expired",
                user_id or "system",
                {
                    "expired_count": result.expired_count,
                    "expired_amount": result.expired_amount,
                    "expired_by_bucket": result.expired_by_bucket,
                },
            )
        return result

    def sweep_expired_credits(
        self,
        dry_run: bool = False,
    ) -> SweepResult:
        """Inspect or expire eligible credit lots."""
        return self._run_sweep(dry_run)

    # ── Usage analytics ─────────────────────────────────────────────────

    def spend_by_user(self, start: datetime, end: datetime) -> list[SpendByUserRow]:
        """Aggregate spend by user in a time window."""
        return self._analytics.spend_by_user(start, end)

    def spend_by_model(self, start: datetime, end: datetime) -> list[SpendByModelRow]:
        """Aggregate spend by model in a time window."""
        return self._analytics.spend_by_model(start, end)

    def top_users(self, limit: int, start: datetime, end: datetime) -> list[TopUserRow]:
        """Top users by spend in a time window."""
        return self._analytics.top_users(limit, start, end)

    def daily_spend(self, start: datetime, end: datetime) -> list[DailySpendRow]:
        """Daily spend aggregation in a time window."""
        return self._analytics.daily_spend(start, end)

    def list_ledger_entries(
        self,
        user_id: str,
        *,
        entry_types: list[str] | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = 50,
        cursor: LedgerCursor | None = None,
    ) -> LedgerPage:
        """List account ledger history with a stable cursor."""
        return self._store.list_ledger_entries(user_id, entry_types, from_date, to_date, limit, cursor)

    def list_usage_entries(
        self,
        user_id: str,
        *,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = 50,
        cursor: LedgerCursor | None = None,
    ) -> LedgerPage:
        """List usage entries with the canonical ledger cursor."""
        return self._store.list_usage_entries(user_id, from_date, to_date, limit, cursor)

    def list_usage_charges(
        self,
        user_id: str,
        *,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = 50,
        cursor: UsageChargeCursor | None = None,
        include_record_only: bool = True,
    ) -> UsageChargePage:
        """List metered usage charges, including allowance-covered events."""
        return self._usage_store.list_usage_charges(
            user_id,
            from_date,
            to_date,
            limit,
            cursor,
            include_record_only,
        )

    def list_usage_charges_by_reference(
        self, user_id: str, *, reference_type: str, reference_ids: list[str]
    ) -> list[UsageCharge]:
        """Return all retained billable charges for these references, newest first."""
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string")
        if not isinstance(reference_type, str) or not reference_type.strip():
            raise ValueError("reference_type must be a non-empty string")
        if not isinstance(reference_ids, list) or any(
            not isinstance(ref, str) or not ref.strip() for ref in reference_ids
        ):
            raise ValueError("reference_ids must be a list of non-empty strings")
        if not reference_ids:
            return []
        if not isinstance(self._usage_store, UsageChargeReferenceStore):
            raise CapabilityNotSupportedError("list_usage_charges_by_reference not supported by this store")
        return self._usage_store.list_usage_charges_by_reference(
            user_id, reference_type=reference_type, reference_ids=list(dict.fromkeys(reference_ids))
        )

    def get_ledger_entry(self, user_id: str, entry_id: str) -> LedgerEntry | None:
        """Return one ledger entry for a user account."""
        return self._store.get_ledger_entry(user_id, entry_id)

    def aggregate_stats(self, start: datetime, end: datetime) -> AggregateStats:
        """Aggregate statistics across all users in a time window."""
        return self._analytics.aggregate_stats(start, end)
