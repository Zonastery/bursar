from __future__ import annotations

import pytest

from bursar import (
    BursarRetryOptions,
    CapReachedError,
    StoreUnavailableError,
    is_retryable_bursar_error,
    retry_bursar_operation,
    retry_bursar_operation_async,
)


def test_retry_taxonomy_and_executor() -> None:
    attempts = 0

    def transient() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise StoreUnavailableError("temporary")
        return "ok"

    assert is_retryable_bursar_error(StoreUnavailableError("temporary")) is True
    assert is_retryable_bursar_error(CapReachedError("permanent")) is False
    assert (
        retry_bursar_operation(
            transient,
            retry_options=BursarRetryOptions(max_attempts=3, base_delay_seconds=0),
        )
        == "ok"
    )
    assert attempts == 2

    permanent_attempts = 0

    def permanent() -> None:
        nonlocal permanent_attempts
        permanent_attempts += 1
        raise CapReachedError("permanent")

    with pytest.raises(CapReachedError):
        retry_bursar_operation(
            permanent,
            retry_options=BursarRetryOptions(max_attempts=3, base_delay_seconds=0),
        )
    assert permanent_attempts == 1


def test_retry_does_not_schedule_a_delay_beyond_elapsed_budget() -> None:
    attempts = 0

    def operation() -> None:
        nonlocal attempts
        attempts += 1
        raise StoreUnavailableError("temporary")

    with pytest.raises(StoreUnavailableError):
        retry_bursar_operation(
            operation,
            retry_options=BursarRetryOptions(
                max_attempts=2, base_delay_seconds=10, max_delay_seconds=10, max_elapsed_seconds=1, jitter=False
            ),
        )
    assert attempts == 1


@pytest.mark.asyncio
async def test_async_retry_does_not_schedule_a_delay_beyond_elapsed_budget() -> None:
    attempts = 0

    async def operation() -> None:
        nonlocal attempts
        attempts += 1
        raise StoreUnavailableError("temporary")

    with pytest.raises(StoreUnavailableError):
        await retry_bursar_operation_async(
            operation,
            retry_options=BursarRetryOptions(
                max_attempts=2, base_delay_seconds=10, max_delay_seconds=10, max_elapsed_seconds=1, jitter=False
            ),
        )
    assert attempts == 1
