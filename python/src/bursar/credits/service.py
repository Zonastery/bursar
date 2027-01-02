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
    CanAffordRequest,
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
    LeaseSettledError,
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
        if value is not None
        and key not in {"idempotency_key", "idempotencyKey"}
        and (not rated or key not in _RATED_SYSTEM_KEYS)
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
    metadata: CreditMetadata | None = None

    def settle(
        self,
        actual: MetricsOrAmount | None = None,
        metadata: CreditMetadata | None = None,
    ) -> DeductionResult:
        return self._service.settle(
            self.user_id,
            self.lease_id,
            actual,
            SettleOptions(
                idempotency_key=scope_stable_key(self.operation_key, "settle", field="operation_key"),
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
        self._default_ttl = options.default_ttl_seconds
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

    def get_balance(self, user_id: str) -> BalanceResult:
        """Get a user's current credit balance."""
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

    def move_plan_accounts(self, from_plan: str, to_plan: str, *, limit: int = 1000) -> int:
        return self._store.move_plan_accounts(from_plan, to_plan, limit=limit)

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

    def _settlement_cost(
        self, user_id: str, lease_id: str, actual: MetricsOrAmount
    ) -> tuple[Decimal, str | None, dict[str, Any]]:
        """Price leased work using the revision and rate card captured at admission."""
        if not isinstance(actual, UsageMetrics):
            return self._non_negative_amount(actual), None, {}
        context = self._store.get_lease_pricing_context(user_id, lease_id)
        if context is None:
            raise LeaseNotFoundError(f"Lease not found. User={user_id}")
        if context.operation is not None and context.operation != actual.operation:
            raise ValueError("usage metrics operation must match the reserved operation")
        engine = self.catalog._engine_for_version(context.catalog_version)
        rate_card = context.rate_card or engine.get_rate_card_for_plan(context.plan_key)
        breakdown = engine.calculate(actual, rate_card=rate_card)
        model = actual.dimensions.get("model")
        return breakdown.total, model if isinstance(model, str) else None, breakdown.breakdown["measures"]

    def _raise_operation_error(self, error: str, user_id: str, amount: Decimal | None) -> None:
        """Map a store business code to the corresponding typed exception."""
        if error == "concurrency_limit":
            raise ConcurrencyLimitError(f"Concurrency limit reached. User={user_id}")
        if error == "idempotency_conflict":
            raise IdempotencyConflictError(f"Idempotency key conflicts with a prior request. User={user_id}")
        if error == "quota_exceeded":
            raise QuotaExceededError(f"Usage quota exceeded. User={user_id}")
        if error == "feature_not_entitled":
            raise FeatureNotEntitledError(f"Feature not entitled. User={user_id}")
        if error == "operation_not_allowed":
            raise OperationNotAllowedError(f"Operation is not allowed. User={user_id}")
        if error == "insufficient_credits":
            raise InsufficientCreditsError(f"Insufficient credits. User={user_id}, requested={amount}")
        if error == "expired_lease":
            raise LeaseExpiredError(f"Lease expired. User={user_id}")
        if error == "missing_lease":
            raise LeaseNotFoundError(f"Lease not found. User={user_id}")
        if error == "released_lease":
            raise LeaseNotFoundError(f"Lease is already finalized. User={user_id}")
        if error == "settled_lease":
            raise LeaseSettledError(f"Lease already settled. User={user_id}")
        if error == "missing_quota_measure":
            raise ConfigError(f"Invalid operation policy for user {user_id}: {error}")
        if error == "invalid_request":
            raise ValueError(f"Invalid amount: {amount}")
        raise CreditError(f"Operation failed: {error}. User={user_id}")

    def reserve(
        self,
        user_id: str,
        metrics_or_amount: MetricsOrAmount | None,
        options: ReserveOptions,
    ) -> LeaseResult:
        """Atomically reserve a known estimate or an unknown cost.

        An unknown estimate requires ``operation_type``. A key that is already
        settled raises ``LeaseSettledError``.
        """
        return self._instrumentation.run(
            "credits.reserve",
            None,
            lambda: self._with_fresh_quote(lambda: self._reserve_uninstrumented(user_id, metrics_or_amount, options)),
        )

    def _reserve_uninstrumented(
        self,
        user_id: str,
        metrics_or_amount: MetricsOrAmount | None,
        options: ReserveOptions,
        *,
        allow_settled: bool = False,
    ) -> LeaseResult:
        """Atomically acquire a lease — the only authoritative admission control.

        Prices known estimates and delegates policy enforcement to the store.
        Unknown estimates require an operation type. On success emits
        ``credits.reserved`` and returns the :class:`LeaseResult`.
        """
        if metrics_or_amount is None and not options.operation_type:
            raise ValueError("operation_type is required for an unknown estimate")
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
        measures: dict[str, Any] = {}
        if isinstance(metrics_or_amount, UsageMetrics):
            plan, engine, expected_version = self._pricing_snapshot(user_id)
            breakdown = engine.calculate(metrics_or_amount, rate_card=plan.rate_card)
            amount = breakdown.total
            measures = breakdown.breakdown["measures"]
        else:
            amount = self._non_negative_amount(metrics_or_amount) if metrics_or_amount is not None else None
        ttl_seconds = options.ttl if options.ttl is not None else self._default_ttl
        dimensions = _rated_dimensions(metrics_or_amount) if isinstance(metrics_or_amount, UsageMetrics) else {}
        lease_idempotency_key = options.idempotency_key

        result = self._store.create_lease(
            user_id,
            amount,
            effective_operation,
            CreateLeaseOptions(
                expected_plan_id=plan.plan_id if plan is not None else None,
                expected_revision_no=expected_version,
                ttl_seconds=ttl_seconds,
                metadata=CreditMetadata(
                    **_caller_metadata(options.metadata, rated=isinstance(metrics_or_amount, UsageMetrics))
                ),
                feature=options.feature,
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
            self._raise_operation_error(result.error, user_id, amount)

        if result.status == "settled" and not allow_settled:
            raise LeaseSettledError(f"Lease already settled. User={user_id}")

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
        metrics_or_amount: MetricsOrAmount | None = None,
        options: SettleOptions | None = None,
    ) -> DeductionResult:
        """Settle even after expiry; omit actual usage to charge the held amount."""
        return self._instrumentation.run(
            "credits.settle",
            None,
            lambda: self._settle_uninstrumented(user_id, lease_id, metrics_or_amount, options),
        )

    def _settle_uninstrumented(
        self,
        user_id: str,
        lease_id: str,
        metrics_or_amount: MetricsOrAmount | None = None,
        options: SettleOptions | None = None,
    ) -> DeductionResult:
        """Charge the actual cost against a lease and finalize it.

        Bills the full actual cost even if it exceeds the hold or available
        credit. Emits ``credits.deducted``, then low-balance and overdraft
        signals as applicable. None charges the held amount; an expired lease
        can still be settled.
        """
        options = options or SettleOptions()
        amount, model, completed_measures = (
            self._settlement_cost(user_id, lease_id, metrics_or_amount)
            if metrics_or_amount is not None
            else (None, None, {})
        )
        effective_idempotency_key = options.idempotency_key or f"lease:{lease_id}:settle"

        if isinstance(metrics_or_amount, UsageMetrics):
            if amount is None:
                raise StoreError("priced settlement is missing its amount")
            tx_meta = self._build_tx_metadata(
                metrics_or_amount,
                amount,
                options.metadata,
                measures=completed_measures,
            )
            measures = tx_meta.measures or {}
            dimensions = tx_meta.dimensions or {}
        else:
            base: dict[str, Any] = _caller_metadata(options.metadata)
            tx_meta = CreditMetadata(**base)
            measures = {}
            dimensions = {}

        settle_options = SettleLeaseOptions(
            idempotency_key=effective_idempotency_key,
            model=model,
            metadata=tx_meta,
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
            self._raise_operation_error(result.error, user_id, amount)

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
            if result.error == "expired_lease":
                self._emit("credits.lease_expired", user_id, {"lease_id": lease_id})
            self._raise_operation_error(result.error, user_id, Decimal(0))
        return result

    def can_afford(
        self,
        user_id: str,
        metrics_or_amount: MetricsOrAmount | None,
        options: CanAffordOptions | None = None,
    ) -> CanAffordResult:
        """Preview one admission for display; only reservation authorizes work.

        The result can become stale. An unknown estimate requires an operation type.
        """
        options = options or CanAffordOptions()
        return self.can_afford_many(
            user_id,
            [
                CanAffordRequest(
                    estimate=metrics_or_amount, operation_type=options.operation_type, feature=options.feature
                )
            ],
        )[0]

    def can_afford_many(self, user_id: str, requests: list[CanAffordRequest]) -> list[CanAffordResult]:
        """Preview 1–100 independent admissions for display, not authorization."""
        if not 1 <= len(requests) <= 100:
            raise ValueError("requests must contain between 1 and 100 items")

        def preview() -> list[CanAffordResult]:
            plan, engine, version = self._pricing_snapshot(user_id)
            return self._preview_for_plan(user_id, requests, plan, engine, version)

        return self._with_fresh_quote(preview)

    def _preview_for_plan(
        self,
        user_id: str,
        requests: list[CanAffordRequest],
        plan: GetUserPlanResult,
        engine: PricingEngine,
        version: int | None,
    ) -> list[CanAffordResult]:
        """Preview against a previously captured plan and immutable pricing revision."""
        if not 1 <= len(requests) <= 100:
            raise ValueError("requests must contain between 1 and 100 items")
        payload: list[dict[str, Any]] = []
        costs: list[Decimal | None] = []
        for request in requests:
            estimate = request.estimate
            if estimate is None and not request.operation_type:
                raise ValueError("operation_type is required for an unknown estimate")
            if isinstance(estimate, UsageMetrics):
                if request.operation_type is not None and request.operation_type != estimate.operation:
                    raise ValueError("operation_type must match the usage metrics operation")
                operation = estimate.operation
                breakdown = engine.calculate(estimate, rate_card=plan.rate_card)
                cost = breakdown.total
                measures = breakdown.breakdown["measures"]
            else:
                operation = request.operation_type or "usage"
                cost = self._non_negative_amount(estimate) if estimate is not None else None
                measures = {}
            costs.append(cost)
            payload.append({"operation": operation, "estimate": cost, "feature": request.feature, "measures": measures})
        rows = self._store.preview_operations(user_id, payload, plan.plan_id, version)
        if sorted(row["request_index"] for row in rows) != list(range(len(requests))):
            raise StoreError("preview_operations returned an unexpected set of rows")
        return [
            CanAffordResult(
                affordable=row["error_code"] is None,
                spendable=row["spendable"],
                cost=costs[row["request_index"]],
                reason=row["error_code"],
            )
            for row in sorted(rows, key=lambda row: row["request_index"])
        ]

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
            metadata=options.metadata,
        )

    def resume_billed_operation(
        self,
        user_id: str,
        lease_id: str,
        operation_key: str,
        *,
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
            metadata=metadata,
        )

    # ── Low-balance and overdraft signals ───────────────────────────────

    def _post_charge_signals(self, user_id: str, result: DeductionResult) -> None:
        """Emit overdraft and multi-level low_balance after a charge.

        Overdraft (balance < 0) is always signalled. Explicit low-balance
        thresholds are non-blocking operational signals.

        Idempotent replays are skipped to avoid duplicate events for the
        original balance.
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
        metadata: CreditMetadata | None,
        *,
        measures: dict[str, Any],
    ) -> CreditMetadata:
        """Build ledger metadata: caller fields first, system fields last.

        System-owned fields are applied after caller metadata so they always win.
        """
        base: dict[str, Any] = _caller_metadata(metadata, rated=True)
        # Protected system fields come last so callers cannot overwrite them.
        base["operation"] = metrics.operation
        base["measures"] = measures
        base["dimensions"] = _rated_dimensions(metrics)
        base["breakdownTotal"] = format(breakdown_total, ".6f")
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
        self._raise_operation_error(error, user_id, cost)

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
        # 1) Calculate cost as an exact Decimal with no truncation.
        plan, engine, expected_version = self._pricing_snapshot(user_id)
        breakdown = engine.calculate(metrics, rate_card=plan.rate_card)
        cost = breakdown.total

        # 2) One atomic transaction records zero-cost usage too, so
        # authorization, quotas, and usage history cannot be bypassed by a free
        # rate.
        effective_idempotency_key = require_stable_key(idempotency_key, "deduct idempotency_key")
        tx_meta = self._build_tx_metadata(
            metrics,
            breakdown.total,
            metadata,
            measures=breakdown.breakdown["measures"],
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
            metadata,
            measures=breakdown.breakdown["measures"],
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
                )
            ),
        )

    def hold_job(
        self,
        user_id: str,
        job_name: str,
        *,
        job_key: str,
        ttl: int = 86_400,
        feature: str | None = None,
        metadata: CreditMetadata | None = None,
    ) -> LeaseResult:
        """Hold the configured price for one job, identified by its stable key.

        Repeating an active key returns the same hold; released or expired keys
        can be held again. A settled key returns status ``settled`` rather than
        raising. Holds last 24 hours by default. The key does not deduplicate work.
        """

        def reserve_job() -> LeaseResult:
            key = require_stable_key(job_key, "job_key")
            return self._reserve_uninstrumented(
                user_id,
                UsageMetrics(operation=job_name),
                ReserveOptions(idempotency_key=key, ttl=ttl, feature=feature, metadata=metadata),
                allow_settled=True,
            )

        return self._instrumentation.run("credits.reserve", None, lambda: self._with_fresh_quote(reserve_job))

    def settle_job(
        self,
        user_id: str,
        job_key: str,
        actual: MetricsOrAmount | None = None,
        *,
        metadata: CreditMetadata | None = None,
    ) -> DeductionResult:
        """Settle a job by key, even after expiry; omit actual to charge the hold."""
        receipt = self.get_operation_receipt(user_id, job_key, "lease")
        if receipt is None:
            raise LeaseNotFoundError(f"Job lease not found. User={user_id}")
        return self.settle(user_id, receipt.receipt_id, actual, SettleOptions(metadata=metadata))

    def release_job(self, user_id: str, job_key: str) -> ReleaseResult | None:
        """Release a failed job by key; return None if the key is unknown."""
        receipt = self.get_operation_receipt(user_id, job_key, "lease")
        return self.release(user_id, receipt.receipt_id) if receipt is not None else None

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
