from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bursar import BursarRetryOptions, InsufficientCreditsError, QuotaExceededError, StoreUnavailableError
from bursar.integrations import ProviderReceipt
from bursar.integrations.google_adk import BursarPlugin
from bursar.metrics import UsageMetrics


def context() -> SimpleNamespace:
    return SimpleNamespace(invocation_id="run", branch="branch", agent_name="agent", user_id="user", state={})


def credits() -> MagicMock:
    service = MagicMock()
    service.catalog.has_operation.return_value = True
    operation = service.begin_billed_operation.return_value
    operation.lease_id = "lease"
    operation.operation_key = "key"
    operation.settle.return_value = SimpleNamespace(
        usage_charge_id="charge", amount=Decimal(1), allowance_consumed=Decimal(0)
    )
    return service


def model_response(*, partial: bool = False, usage: object = None, error_code: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(partial=partial, usage_metadata=usage, model_version="served", error_code=error_code)


@pytest.mark.asyncio
async def test_partial_usage_then_final_without_usage_and_no_duplicates() -> None:
    service = credits()
    plugin = BursarPlugin(service, provider="test")
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="requested"))
    partial = model_response(
        partial=True,
        usage=SimpleNamespace(
            prompt_token_count=10,
            tool_use_prompt_token_count=2,
            candidates_token_count=3,
            total_token_count=19,
            cached_content_token_count=4,
            thoughts_token_count=2,
        ),
    )
    partial.cache_creation_token_count = 5
    await plugin.after_model_callback(callback_context=ctx, llm_response=partial)
    await plugin.after_model_callback(callback_context=ctx, llm_response=model_response())
    await plugin.after_model_callback(callback_context=ctx, llm_response=model_response())
    service.begin_billed_operation.return_value.settle.assert_called_once()
    actual = service.begin_billed_operation.return_value.settle.call_args.args[0]
    assert actual.measures == {
        "calls": 1,
        "input_tokens": 12,
        "output_tokens": 7,
        "total_tokens": 19,
        "cache_read_tokens": 4,
        "reasoning_tokens": 2,
        "cache_write_tokens": 5,
    }
    assert actual.dimensions == {"model": "served", "provider": "test"}


@pytest.mark.asyncio
async def test_receipt_overrides_observed_values_and_keeps_extras() -> None:
    service = credits()
    receipt = ProviderReceipt(
        measures={"input_tokens": Decimal(11), "other": Decimal(42)},
        dimensions={"model": "receipt-model", "region": "x"},
    )

    class Source:
        def begin(self) -> Source:
            return self

        async def receipt(self) -> ProviderReceipt:
            return receipt

    plugin = BursarPlugin(service, receipt_source=Source())
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="requested"))
    await plugin.after_model_callback(
        callback_context=ctx,
        llm_response=model_response(
            usage=SimpleNamespace(
                prompt_token_count=2,
                candidates_token_count=3,
            )
        ),
    )
    actual = service.begin_billed_operation.return_value.settle.call_args.args[0]
    assert actual.measures == {"calls": 1, "input_tokens": 11, "output_tokens": 3, "other": 42}
    assert actual.dimensions == {"model": "receipt-model", "region": "x"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [QuotaExceededError("quota"), InsufficientCreditsError("funds"), RuntimeError("offline")]
)
async def test_denial_preserves_bursar_error_code(error: Exception) -> None:
    service = credits()
    service.begin_billed_operation.side_effect = error
    plugin = BursarPlugin(service)
    result = await plugin.before_model_callback(callback_context=context(), llm_request=SimpleNamespace(model="model"))
    assert result is not None
    assert result.error_code == getattr(error, "code", "BILLING_UNAVAILABLE")


@pytest.mark.asyncio
async def test_unknown_operation_and_estimate_callback() -> None:
    service = credits()
    service.catalog.has_operation.return_value = False
    plugin = BursarPlugin(service, operation="missing")
    result = await plugin.before_model_callback(callback_context=context(), llm_request=SimpleNamespace(model="model"))
    assert result is not None and result.error_code == "CONFIG_ERROR"
    service.begin_billed_operation.assert_not_called()
    service.catalog.has_operation.return_value = True
    expected = UsageMetrics(operation="completion", measures={"input_tokens": 8})
    plugin = BursarPlugin(service, estimate=lambda _ctx, _req: expected)
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="model"))
    assert service.begin_billed_operation.call_args.args[1].estimate == expected
    await plugin.after_run_callback(invocation_context=ctx)
    service.begin_billed_operation.return_value.release.assert_called_once()


@pytest.mark.asyncio
async def test_decimal_estimate_feature_ttl_and_metadata_are_passed_to_reservation() -> None:
    service = credits()
    plugin = BursarPlugin(
        service, operation="completion", estimate=lambda _ctx, _req: Decimal("2.5"), feature="chat", ttl=42
    )
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="model"))
    options = service.begin_billed_operation.call_args.args[1]
    assert (options.estimate, options.feature, options.ttl, options.operation_type) == (
        Decimal("2.5"),
        "chat",
        42,
        "completion",
    )
    assert options.metadata.reference_type == "adk_invocation"
    assert options.metadata.reference_id == "run"
    await plugin.after_run_callback(invocation_context=ctx)


@pytest.mark.asyncio
async def test_completed_missing_counts_does_not_publish_cost() -> None:
    service = credits()
    plugin = BursarPlugin(service, publish_costs=True)
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="model"))
    await plugin.after_model_callback(callback_context=ctx, llm_response=model_response())
    actual = service.begin_billed_operation.return_value.settle.call_args.args[0]
    assert actual.measures == {"calls": 1}
    assert not ctx.state


@pytest.mark.asyncio
async def test_missing_model_does_not_publish_cost() -> None:
    service = credits()
    plugin = BursarPlugin(service, publish_costs=True)
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model=None))
    response = model_response(usage=SimpleNamespace(prompt_token_count=2, candidates_token_count=3))
    response.model_version = None
    await plugin.after_model_callback(callback_context=ctx, llm_response=response)
    service.begin_billed_operation.return_value.settle.assert_called_once()
    assert not ctx.state


@pytest.mark.asyncio
async def test_error_response_releases_without_usage() -> None:
    service = credits()
    plugin = BursarPlugin(service)
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="model"))
    await plugin.after_model_callback(callback_context=ctx, llm_response=model_response(error_code="error"))
    service.begin_billed_operation.return_value.release.assert_called_once()


@pytest.mark.asyncio
async def test_invalid_usage_is_not_fabricated_and_is_logged_for_manual_booking() -> None:
    service = credits()
    logger = MagicMock()
    plugin = BursarPlugin(service, provider="provider", logger=logger)
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="model"))
    await plugin.after_model_callback(
        callback_context=ctx,
        llm_response=model_response(usage=SimpleNamespace(prompt_token_count=True, candidates_token_count=2)),
    )
    service.begin_billed_operation.return_value.release.assert_called_once()
    service.begin_billed_operation.return_value.settle.assert_not_called()
    error = next(args.args[1] for args in logger.error.call_args_list if args.args[0] == "adk_billing_settle_failed")
    assert error["dimensions"] == {"model": "served", "provider": "provider"}
    assert "prompt_token_count=True" in error["usage"]
    assert error["metadata"]["reference_id"] == "run"


@pytest.mark.asyncio
async def test_exhausted_retryable_settlement_is_logged_without_releasing_ambiguous_charge() -> None:
    service = credits()
    operation = service.begin_billed_operation.return_value
    operation.settle.side_effect = StoreUnavailableError("offline")
    logger = MagicMock()
    plugin = BursarPlugin(
        service,
        logger=logger,
        retry_options=BursarRetryOptions(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0),
    )
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="model"))
    await plugin.after_model_callback(
        callback_context=ctx,
        llm_response=model_response(usage=SimpleNamespace(prompt_token_count=2, candidates_token_count=3)),
    )
    assert operation.settle.call_count == 2
    operation.release.assert_not_called()
    error = next(args.args[1] for args in logger.error.call_args_list if args.args[0] == "adk_billing_settle_failed")
    assert error["operation_key"] == "key"
    assert error["measures"]["input_tokens"] == 2
    assert error["metadata"]["reference_id"] == "run"


@pytest.mark.asyncio
@pytest.mark.parametrize("has_usage", [False, True])
async def test_receipt_lookup_failure_uses_observed_usage(has_usage: bool) -> None:
    service = credits()
    logger = MagicMock()

    class Source:
        def begin(self) -> Source:
            return self

        async def receipt(self) -> ProviderReceipt | None:
            raise RuntimeError("provider lookup failed")

    plugin = BursarPlugin(service, receipt_source=Source(), logger=logger)
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="model"))
    if has_usage:
        await plugin.after_model_callback(
            callback_context=ctx,
            llm_response=model_response(
                partial=True, usage=SimpleNamespace(prompt_token_count=2, candidates_token_count=3)
            ),
        )
    await plugin.on_model_error_callback(callback_context=ctx, llm_request=None, error=RuntimeError("interrupted"))
    operation = service.begin_billed_operation.return_value
    assert operation.settle.call_count == int(has_usage)
    assert operation.release.call_count == int(not has_usage)
    assert any(args.args[0] == "adk_provider_receipt_failed" for args in logger.error.call_args_list)


@pytest.mark.asyncio
async def test_new_call_with_same_key_releases_previous_admission() -> None:
    service = credits()
    plugin = BursarPlugin(service)
    ctx = context()
    request = SimpleNamespace(model="model")
    await plugin.before_model_callback(callback_context=ctx, llm_request=request)
    await plugin.before_model_callback(callback_context=ctx, llm_request=request)
    operation = service.begin_billed_operation.return_value
    operation.release.assert_called_once()
    await plugin.after_run_callback(invocation_context=ctx)
    assert operation.release.call_count == 2


@pytest.mark.asyncio
async def test_close_waits_for_slow_receipt_after_callback_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    service = credits()
    gate = asyncio.Event()

    class Source:
        def begin(self) -> Source:
            return self

        async def receipt(self) -> ProviderReceipt:
            await gate.wait()
            return ProviderReceipt(measures={"input_tokens": Decimal(1), "output_tokens": Decimal(1)})

    plugin = BursarPlugin(service, receipt_source=Source())
    ctx = context()
    await plugin.before_model_callback(callback_context=ctx, llm_request=SimpleNamespace(model="model"))
    callback = asyncio.create_task(plugin.after_model_callback(callback_context=ctx, llm_response=model_response()))
    await asyncio.sleep(0)
    callback.cancel()
    with pytest.raises(asyncio.CancelledError):
        await callback
    closing = asyncio.create_task(plugin.close())
    await asyncio.sleep(0)
    assert not closing.done()
    gate.set()
    await closing
    service.begin_billed_operation.return_value.settle.assert_called_once()
