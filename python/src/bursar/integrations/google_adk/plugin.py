"""Google ADK model-call admission and settlement."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from bursar.bursar import CreditsCapability
from bursar.credits.service import BilledOperation
from bursar.credits.service_types import BeginBilledOperationOptions
from bursar.credits.types import CreditMetadata
from bursar.errors import BursarError, ConfigError, bursar_error_public_message
from bursar.integrations.ai import ProviderCall, ProviderReceipt, ProviderReceiptSource
from bursar.integrations.google_adk.costs import COST_RECEIPT_PREFIX, LATEST_COST_KEY, CostReceipt, make_cost_receipt
from bursar.metrics import UsageMetrics
from bursar.retry import BursarRetryOptions, retry_bursar_operation
from bursar.shared.logger import Logger, normalize_logger

try:
    from google.adk.plugins import BasePlugin
    from google.genai import types as genai_types
except ImportError as error:  # pragma: no cover
    from bursar.errors import BursarImportError

    raise BursarImportError("Google ADK support requires 'bursar[google-adk]'") from error

if TYPE_CHECKING:
    from google.adk.models.llm_response import LlmResponse

SubjectResolver = Callable[[Any], str | None]
BillingSelector = Callable[[Any, Any], bool]
Estimate = Callable[[Any, Any], UsageMetrics | Decimal | None]
AdmissionMessageFactory = Callable[[BaseException | None], str]
MetadataFactory = Callable[[Any], CreditMetadata | None]
CallKey = tuple[str, str, str]

_GENERIC_BILLING_FAILURE = "Billing service is temporarily unavailable. Please try again."


def _default_subject_resolver(context: Any) -> str | None:
    user_id = getattr(context, "user_id", None) or getattr(getattr(context, "session", None), "user_id", None)
    return str(user_id) if user_id else None


def _call_key(context: Any) -> CallKey:
    return (str(context.invocation_id), str(context.branch or ""), str(context.agent_name))


def _number(raw: Any, name: str) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"invalid {name}: {raw!r}")
    result = Decimal(str(raw))
    if not result.is_finite() or result < 0:
        raise ValueError(f"invalid {name}: {raw!r}")
    return result


@dataclass
class _Call:
    key: CallKey
    user_id: str
    operation: BilledOperation
    metadata: CreditMetadata
    requested_model: str | None
    provider_call: ProviderCall | None
    started: float
    usage: Any = None
    served_model: str | None = None
    cache_write: Any = None


class BursarPlugin(BasePlugin):
    """Bill each provider call using a separately owned, cancellation-safe lease."""

    def __init__(
        self,
        credits: CreditsCapability,
        *,
        operation: str = "completion",
        estimate: Estimate | None = None,
        feature: str | None = None,
        provider: str | None = None,
        ttl: int | None = None,
        receipt_source: ProviderReceiptSource | None = None,
        subject_resolver: SubjectResolver | None = None,
        should_bill: BillingSelector | None = None,
        admission_message: AdmissionMessageFactory | None = None,
        metadata_factory: MetadataFactory | None = None,
        reference_type: str = "adk_invocation",
        publish_costs: bool = False,
        retry_options: BursarRetryOptions | None = None,
        logger: Logger | None = None,
        name: str = "bursar",
    ) -> None:
        super().__init__(name=name)
        self._credits = credits
        self._operation = operation
        self._estimate = estimate
        self._feature = feature
        self._provider = provider
        self._ttl = ttl
        self._receipt_source = receipt_source
        self._subject_resolver = subject_resolver or _default_subject_resolver
        self._should_bill = should_bill or (lambda _context, _request: True)
        self._admission_message = admission_message or (
            lambda error: (
                bursar_error_public_message(error) if isinstance(error, BursarError) else _GENERIC_BILLING_FAILURE
            )
        )
        self._metadata_factory = metadata_factory
        self._reference_type = reference_type
        self._publish_costs = publish_costs
        self._retry_options = retry_options or BursarRetryOptions(
            max_attempts=1000, max_delay_seconds=10, max_elapsed_seconds=600
        )
        if self._retry_options.max_elapsed_seconds > 600:
            self._retry_options = replace(self._retry_options, max_elapsed_seconds=600)
        self._logger = normalize_logger(logger)
        self._calls: dict[CallKey, _Call] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    def _start(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def close(self) -> None:
        while self._tasks:
            await asyncio.wait(self._tasks)

    def _reserve(self, user_id: str, options: BeginBilledOperationOptions) -> BilledOperation:
        def reserve() -> BilledOperation:
            if not self._credits.catalog.has_operation(self._operation):
                raise ConfigError(f"unknown usage operation '{self._operation}'")
            return self._credits.begin_billed_operation(user_id, options)

        return retry_bursar_operation(reserve, retry_options=self._retry_options)

    async def _release_cancelled_reservation(self, reservation: asyncio.Task[BilledOperation]) -> None:
        try:
            operation = await reservation
            await asyncio.to_thread(retry_bursar_operation, operation.release, retry_options=self._retry_options)
        except Exception as error:
            self._logger.error("adk_billing_cancelled_reservation_failed", {"error": str(error)})

    async def before_model_callback(self, *, callback_context: Any, llm_request: Any) -> LlmResponse | None:
        try:
            if not self._should_bill(callback_context, llm_request):
                return None
            user_id = self._subject_resolver(callback_context)
            key = _call_key(callback_context)
            if not user_id or not key[0]:
                raise ValueError("missing billing subject or invocation")
            for old_key, old in tuple(self._calls.items()):
                if time.monotonic() - old.started > 86400:
                    self._finish(old_key, completed=False)
            previous = self._finish(key, completed=False)
            if previous is not None:
                await asyncio.wait({previous}, timeout=5)
            custom = self._metadata_factory(callback_context) if self._metadata_factory else None
            values = custom.model_dump(exclude_none=True) if custom else {}
            values.setdefault("reference_type", self._reference_type)
            values.setdefault("reference_id", key[0])
            metadata = CreditMetadata.model_validate(values)
            estimate = self._estimate(callback_context, llm_request) if self._estimate else None
            options = BeginBilledOperationOptions(
                estimate=estimate,
                operation_key=f"adk-model:{key[0]}:{uuid4()}",
                operation_type=self._operation,
                ttl=self._ttl,
                feature=self._feature,
                metadata=metadata,
            )
            reservation = asyncio.create_task(asyncio.to_thread(self._reserve, user_id, options))
            try:
                await asyncio.wait({reservation})
            except asyncio.CancelledError:
                self._start(self._release_cancelled_reservation(reservation))
                raise
            operation = reservation.result()
            call = _Call(key, user_id, operation, metadata, getattr(llm_request, "model", None), None, time.monotonic())
            if self._receipt_source is not None:
                try:
                    call.provider_call = self._receipt_source.begin()
                except Exception as error:
                    self._logger.error("adk_provider_receipt_begin_failed", {"error": str(error)})
                    cleanup = self._start(self._release(call))
                    await asyncio.wait({cleanup}, timeout=5)
                    raise
            self._calls[key] = call
            return None
        except Exception as error:
            self._logger.error(
                "adk_billing_reserve_failed", {"error": str(error), "code": getattr(error, "code", None)}
            )
            return self._admission_denied(error)

    def _admission_denied(self, error: BaseException) -> LlmResponse:
        from google.adk.models.llm_response import LlmResponse

        try:
            message = self._admission_message(error)
        except Exception:
            message = _GENERIC_BILLING_FAILURE
        return LlmResponse(
            content=genai_types.Content(role="model", parts=[genai_types.Part(text=message)]),
            error_code=error.code if isinstance(error, BursarError) else "BILLING_UNAVAILABLE",
            error_message=message,
        )

    async def after_model_callback(self, *, callback_context: Any, llm_response: Any) -> None:
        key = _call_key(callback_context)
        call = self._calls.get(key)
        if call is None:
            return
        if getattr(llm_response, "usage_metadata", None) is not None:
            call.usage = llm_response.usage_metadata
        if getattr(llm_response, "model_version", None):
            call.served_model = llm_response.model_version
        if getattr(llm_response, "cache_creation_token_count", None) is not None:
            call.cache_write = llm_response.cache_creation_token_count
        if not getattr(llm_response, "partial", False):
            task = self._finish(key, completed=getattr(llm_response, "error_code", None) is None)
            if task is not None:
                done, _ = await asyncio.wait({task}, timeout=5)
                if done and self._publish_costs:
                    cost = task.result()
                    if cost is not None:
                        callback_context.state[COST_RECEIPT_PREFIX + cost["chargeId"]] = cost
                        callback_context.state[LATEST_COST_KEY] = key[0]

    async def on_model_error_callback(self, *, callback_context: Any, llm_request: Any, error: Exception) -> None:
        del llm_request, error
        task = self._finish(_call_key(callback_context), completed=False)
        if task is not None:
            await asyncio.wait({task}, timeout=5)

    async def _finish_invocation(self, invocation_id: str) -> None:
        tasks = [self._finish(key, completed=False) for key in tuple(self._calls) if key[0] == invocation_id]
        pending = {task for task in tasks if task is not None}
        if pending:
            await asyncio.wait(pending, timeout=5)

    async def after_run_callback(self, *, invocation_context: Any) -> None:
        await self._finish_invocation(str(invocation_context.invocation_id))

    async def on_run_error_callback(self, *, invocation_context: Any, error: Exception) -> None:
        del error
        await self._finish_invocation(str(invocation_context.invocation_id))

    def _finish(self, key: CallKey, *, completed: bool) -> asyncio.Task[CostReceipt | None] | None:
        call = self._calls.pop(key, None)
        return self._start(self._settle(call, completed)) if call is not None else None

    def _metrics(self, call: _Call, receipt: ProviderReceipt | None) -> UsageMetrics:
        measures: dict[str, Decimal] = {"calls": Decimal(1)}
        usage = call.usage

        if usage is not None:

            def value(name: str) -> Decimal | None:
                return _number(getattr(usage, name, None), name)

            prompt = value("prompt_token_count")
            tool_prompt = value("tool_use_prompt_token_count")
            candidates = value("candidates_token_count")
            total = value("total_token_count")
            input_tokens = prompt + (tool_prompt or Decimal(0)) if prompt is not None else None
            if input_tokens is not None:
                measures["input_tokens"] = input_tokens
            output = candidates
            if total is not None and input_tokens is not None:
                remainder = total - input_tokens
                output = max(remainder, candidates) if candidates is not None else remainder
            if output is not None:
                measures["output_tokens"] = output
            if total is not None:
                measures["total_tokens"] = total
            for field, name in (
                ("cached_content_token_count", "cache_read_tokens"),
                ("thoughts_token_count", "reasoning_tokens"),
            ):
                count = value(field)
                if count is not None:
                    measures[name] = count
        cache_write = _number(call.cache_write, "cache_creation_token_count")
        if cache_write is not None:
            measures["cache_write_tokens"] = cache_write
        dimensions: dict[str, str | Decimal | bool] = {}
        model = call.served_model or call.requested_model
        if model:
            dimensions["model"] = model
        if self._provider:
            dimensions["provider"] = self._provider
        if receipt:
            measures.update(receipt.measures)
            dimensions.update(receipt.dimensions)
        return UsageMetrics(operation=self._operation, measures=measures, dimensions=dimensions)

    async def _release(self, call: _Call) -> None:
        try:
            await asyncio.to_thread(retry_bursar_operation, call.operation.release, retry_options=self._retry_options)
        except Exception as error:
            self._logger.error(
                "adk_billing_release_failed",
                {
                    "user_id": call.user_id,
                    "lease_id": call.operation.lease_id,
                    "operation_key": call.operation.operation_key,
                    "error": str(error),
                },
            )

    async def _settle(self, call: _Call, completed: bool) -> CostReceipt | None:
        receipt = None
        if call.provider_call is not None:
            try:
                receipt = await call.provider_call.receipt()
            except Exception as error:
                self._logger.error(
                    "adk_provider_receipt_failed", {"lease_id": call.operation.lease_id, "error": str(error)}
                )
        if receipt is None and call.usage is None and call.cache_write is None and not completed:
            self._logger.warn("adk_billing_usage_missing", {"lease_id": call.operation.lease_id, "action": "release"})
            await self._release(call)
            return None
        metadata_values = call.metadata.model_dump(exclude_none=True)
        if receipt and receipt.metadata:
            metadata_values.update(receipt.metadata.model_dump(exclude_none=True))
            for key in ("reference_type", "reference_id"):
                if getattr(call.metadata, key, None) is not None:
                    metadata_values[key] = getattr(call.metadata, key)
        metadata = CreditMetadata.model_validate(metadata_values)
        metrics = None
        try:
            metrics = self._metrics(call, receipt)
            result = await asyncio.to_thread(
                retry_bursar_operation, call.operation.settle, metrics, metadata, retry_options=self._retry_options
            )
        except Exception as error:
            self._logger.error(
                "adk_billing_settle_failed",
                {
                    "user_id": call.user_id,
                    "lease_id": call.operation.lease_id,
                    "operation_key": call.operation.operation_key,
                    "measures": metrics.measures if metrics else getattr(receipt, "measures", {}),
                    "dimensions": metrics.dimensions
                    if metrics
                    else {
                        "model": call.served_model or call.requested_model,
                        "provider": self._provider,
                        **(receipt.dimensions if receipt else {}),
                    },
                    "usage": str(call.usage),
                    "metadata": metadata.model_dump(mode="json", exclude_none=True),
                    "error": str(error),
                },
            )
            if isinstance(error, (ConfigError, ValueError, ArithmeticError)):
                await self._release(call)
            return None
        return make_cost_receipt(
            result.usage_charge_id,
            call.key[0],
            metrics.dimensions.get("model"),
            metrics.measures,
            result.amount + result.allowance_consumed,
        )


__all__ = ["BursarPlugin"]
