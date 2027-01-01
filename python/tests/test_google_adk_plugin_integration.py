"""Exercise ADK lifecycle accounting against a real PostgreSQL database."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from collections.abc import AsyncGenerator
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import anyio
import psycopg2
import pytest
from google.adk.agents import Agent, ParallelAgent, RunConfig
from google.adk.apps import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import BasePlugin
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.agent_tool import AgentTool
from google.genai import types

from bursar import BursarRetryOptions, CreditMetadata, StoreUnavailableError
from bursar.credits.postgres.store import PostgresStore
from bursar.credits.service import CreditsService
from bursar.integrations import ProviderReceipt
from bursar.integrations.google_adk import COST_RECEIPT_PREFIX, LATEST_COST_KEY, BursarPlugin
from tests.test_store_integration import CONFIG

pytestmark = pytest.mark.integration
USER = "00000000-0000-0000-0000-000000000981"
MARKER: contextvars.ContextVar[str] = contextvars.ContextVar("provider_marker", default="unset")


def usage(*, prompt: int = 3, candidates: int = 2, total: int = 5) -> types.GenerateContentResponseUsageMetadata:
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt, candidates_token_count=candidates, total_token_count=total
    )


def response(*, partial: bool = False, with_usage: bool = True, counts: Any = None) -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text="hello")]),
        partial=partial,
        model_version="served-model",
        usage_metadata=(counts or usage()) if with_usage else None,
    )


class TestLlm(BaseLlm):
    __test__ = False
    mode: str = "final"
    gate: Any = None
    started: Any = None
    counts: Any = None
    observed: Any = None
    calls: int = 0
    cache_write: int | None = None

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del llm_request, stream
        self.calls += 1
        if self.observed is not None:
            self.observed.append(MARKER.get())
        if self.mode == "parallel":
            self.started.append(self.model)
            if len(self.started) == 2:
                self.gate.set()
            await asyncio.wait_for(self.gate.wait(), 10)
        if self.mode == "error_before":
            raise RuntimeError("provider failed")
        if self.mode in {"stream", "stream_no_usage", "error_after"}:
            yield response(partial=True, with_usage=self.mode != "stream_no_usage")
            if self.mode == "error_after":
                raise RuntimeError("provider failed after usage")
            await self.gate.wait()
        if self.mode == "tool" and self.calls == 1:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part(function_call=types.FunctionCall(name="helper", args={"request": "hi"}))],
                ),
                model_version="served-model",
                usage_metadata=usage(),
            )
            return
        if self.mode == "no_usage":
            yield response(with_usage=False)
            return
        final = response(counts=self.counts)
        final.cache_creation_token_count = self.cache_write
        yield final


class ReceiptSource:
    def __init__(self, value: ProviderReceipt | None) -> None:
        self.value = value
        self.begun = 0
        self.finished = 0

    def begin(self) -> ReceiptSource:
        self.begun += 1
        MARKER.set("begun-in-callback")
        return self

    async def receipt(self) -> ProviderReceipt | None:
        self.finished += 1
        await asyncio.sleep(0.03)
        return self.value


@pytest.fixture
def service(pg_store: PostgresStore) -> CreditsService:
    credits = CreditsService(store=pg_store)
    credits.catalog.publish_and_activate(deepcopy(CONFIG))
    credits.add_credits(USER, Decimal(100), idempotency_key="adk-test-funding")
    return credits


def runner_for(agent: Any, plugins: list[Any]) -> Runner:
    return Runner(
        app=App(name="billing_test", root_agent=agent, plugins=plugins),
        session_service=InMemorySessionService(),
        auto_create_session=True,
    )


def run(runner: Runner) -> Any:
    return runner.run_async(
        user_id=USER,
        session_id="session",
        invocation_id="invocation",
        new_message=types.Content(role="user", parts=[types.Part(text="hi")]),
    )


def charges(service: CreditsService) -> list[Any]:
    return service.list_usage_charges(USER).items


def lease_statuses(dsn: str) -> list[str]:
    with psycopg2.connect(dsn) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT status FROM bursar.credit_leases ORDER BY created_at")
        return [row[0] for row in cursor.fetchall()]


def test_catalog_operation_uses_active_snapshot(service: CreditsService) -> None:
    assert service.catalog.has_operation("completion")
    assert not service.catalog.has_operation("other")
    config = deepcopy(CONFIG)
    operations = config["pricing"]["operations"]
    operations["other"] = operations.pop("completion")
    prices = config["pricing"]["rate_cards"]["standard"]["operations"]
    prices["other"] = prices.pop("completion")
    service.catalog.publish_and_activate(config)
    assert not service.catalog.has_operation("completion")
    assert service.catalog.has_operation("other")


@pytest.mark.asyncio
@pytest.mark.parametrize("publish", [True, False])
async def test_final_stream_settles_once_with_observed_extras(
    service: CreditsService, pg_database_url: str, publish: bool
) -> None:
    plugin = BursarPlugin(service, provider="example", publish_costs=publish)
    gate = asyncio.Event()
    gate.set()
    runner = runner_for(
        Agent(name="agent", model=TestLlm(model="requested", mode="stream", gate=gate, cache_write=5)), [plugin]
    )
    events = [event async for event in run(runner)]
    await runner.close()
    assert events
    assert lease_statuses(pg_database_url) == ["settled"]
    assert len(charges(service)) == 1
    charge = charges(service)[0]
    assert charge.requested == Decimal(5)
    assert charge.metadata["measures"]["calls"] == "1"
    assert charge.metadata["measures"]["total_tokens"] == "5"
    assert charge.metadata["measures"]["cache_write_tokens"] == "5"
    assert charge.metadata["dimensions"]["provider"] == "example"
    session = await runner.session_service.get_session(app_name="billing_test", user_id=USER, session_id="session")
    assert session is not None
    cost_keys = [key for key in session.state if key.startswith(COST_RECEIPT_PREFIX)]
    assert len(cost_keys) == int(publish)
    if publish:
        assert session.state[LATEST_COST_KEY] == "invocation"
        assert session.state[cost_keys[0]]["outputTokens"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("counts", "expected"),
    [(usage(prompt=10, candidates=4, total=17), 7), (usage(prompt=10, candidates=7, total=17), 7)],
)
async def test_output_includes_thinking_for_gemini_and_openai(
    service: CreditsService, counts: Any, expected: int
) -> None:
    runner = runner_for(Agent(name="agent", model=TestLlm(model="requested", counts=counts)), [BursarPlugin(service)])
    _ = [event async for event in run(runner)]
    await runner.close()
    assert charges(service)[0].metadata["measures"]["output_tokens"] == str(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["close", "cancel", "anyio"])
@pytest.mark.parametrize("observed", ["usage", "receipt", "none"])
async def test_interrupted_stream_settles_or_releases(
    service: CreditsService, pg_database_url: str, ending: str, observed: str
) -> None:
    receipt = (
        ProviderReceipt(
            measures={"input_tokens": Decimal(4), "output_tokens": Decimal(3)},
            metadata=CreditMetadata(provider_request_id="provider-123"),
        )
        if observed == "receipt"
        else None
    )
    source = ReceiptSource(receipt) if observed == "receipt" else None
    gate = asyncio.Event()
    seen: list[str] = []
    model = TestLlm(
        model="requested", mode="stream" if observed == "usage" else "stream_no_usage", gate=gate, observed=seen
    )
    plugin = BursarPlugin(service, receipt_source=source)
    runner = runner_for(Agent(name="agent", model=model), [plugin])
    stream = run(runner)
    if ending == "close":
        assert (await anext(stream)).partial
        await stream.aclose()
    elif ending == "cancel":
        ready = asyncio.Event()

        async def consume() -> None:
            async for event in stream:
                if event.partial:
                    ready.set()

        task = asyncio.create_task(consume())
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with anyio.CancelScope() as scope:
            async for event in stream:
                if event.partial:
                    scope.cancel()
        assert scope.cancelled_caught
    await plugin.close()
    await runner.close()
    assert len(charges(service)) == int(observed != "none")
    assert lease_statuses(pg_database_url) == (["released"] if observed == "none" else ["settled"])
    if observed == "receipt":
        assert charges(service)[0].requested == Decimal(7)
        assert charges(service)[0].metadata["providerRequestId"] == "provider-123"
        assert source is not None and (source.begun, source.finished) == (1, 1)
        assert seen == ["begun-in-callback"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "status", "count"), [("error_before", "released", 0), ("error_after", "settled", 1)])
async def test_model_errors(service: CreditsService, pg_database_url: str, mode: str, status: str, count: int) -> None:
    runner = runner_for(Agent(name="agent", model=TestLlm(model="requested", mode=mode)), [BursarPlugin(service)])
    with pytest.raises(RuntimeError, match="provider failed"):
        _ = [event async for event in run(runner)]
    await runner.close()
    assert lease_statuses(pg_database_url) == [status]
    assert len(charges(service)) == count


@pytest.mark.asyncio
async def test_parallel_branches_do_not_release_each_other(service: CreditsService, pg_database_url: str) -> None:
    gate = asyncio.Event()
    admitted = asyncio.Event()
    started: list[str] = []

    class OrderedPlugin(BursarPlugin):
        async def before_model_callback(self, *, callback_context: Any, llm_request: Any) -> Any:
            if callback_context.agent_name == "second":
                await admitted.wait()
            result = await super().before_model_callback(callback_context=callback_context, llm_request=llm_request)
            if callback_context.agent_name == "first":
                admitted.set()
            return result

    agent = ParallelAgent(
        name="parallel",
        sub_agents=[
            Agent(name="first", model=TestLlm(model="one", mode="parallel", gate=gate, started=started)),
            Agent(name="second", model=TestLlm(model="two", mode="parallel", gate=gate, started=started)),
        ],
    )
    runner = runner_for(agent, [OrderedPlugin(service)])
    _ = [event async for event in run(runner)]
    await runner.close()
    assert sorted(started) == ["one", "two"]
    assert sorted(lease_statuses(pg_database_url)) == ["settled", "settled"]
    assert len(charges(service)) == 2


@pytest.mark.asyncio
async def test_agent_as_tool_charges_each_model_call(service: CreditsService, pg_database_url: str) -> None:
    helper = Agent(name="helper", model=TestLlm(model="helper-model"), description="helper")
    parent = Agent(name="parent", model=TestLlm(model="parent-model", mode="tool"), tools=[AgentTool(agent=helper)])
    runner = runner_for(parent, [BursarPlugin(service)])
    _ = [event async for event in run(runner)]
    await runner.close()
    assert lease_statuses(pg_database_url) == ["settled", "settled", "settled"]
    assert len(charges(service)) == 3


@pytest.mark.asyncio
async def test_adk_call_limit_after_admission_releases(service: CreditsService, pg_database_url: str) -> None:
    helper = Agent(name="helper", model=TestLlm(model="helper-model"), description="helper")
    model = TestLlm(model="parent-model", mode="tool")
    parent = Agent(name="parent", model=model, tools=[AgentTool(agent=helper)])
    runner = runner_for(parent, [BursarPlugin(service)])
    stream = runner.run_async(
        user_id=USER,
        session_id="session",
        invocation_id="invocation",
        new_message=types.Content(role="user", parts=[types.Part(text="hi")]),
        run_config=RunConfig(max_llm_calls=1),
    )
    with pytest.raises(Exception, match="Max number of llm calls"):
        _ = [event async for event in stream]
    await runner.close()
    assert sorted(lease_statuses(pg_database_url)) == ["released", "settled", "settled"]
    assert len(charges(service)) == 2


class AnswerPlugin(BasePlugin):
    async def before_model_callback(self, *, callback_context: Any, llm_request: Any) -> LlmResponse:
        return response()


@pytest.mark.asyncio
async def test_later_plugin_answer_releases(service: CreditsService, pg_database_url: str) -> None:
    model = TestLlm(model="requested")
    runner = runner_for(Agent(name="agent", model=model), [BursarPlugin(service), AnswerPlugin(name="answer")])
    _ = [event async for event in run(runner)]
    await runner.close()
    assert model.calls == 0
    assert lease_statuses(pg_database_url) == ["released"]
    assert not charges(service)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["asyncio", "anyio"])
async def test_cancel_during_reservation_releases_after_thread_finishes(
    service: CreditsService, pg_database_url: str, monkeypatch: Any, ending: str
) -> None:
    started = threading.Event()
    finish = threading.Event()
    reserve = service.begin_billed_operation

    def delayed(*args: Any, **kwargs: Any) -> Any:
        started.set()
        assert finish.wait(10)
        return reserve(*args, **kwargs)

    monkeypatch.setattr(service, "begin_billed_operation", delayed)
    plugin = BursarPlugin(service)
    context = SimpleNamespace(invocation_id="invocation", branch=None, agent_name="agent", user_id=USER)
    scope = anyio.CancelScope()

    async def reserve_in_scope() -> None:
        with scope:
            await plugin.before_model_callback(callback_context=context, llm_request=SimpleNamespace(model="model"))

    if ending == "anyio":
        task = asyncio.create_task(reserve_in_scope())
    else:
        task = asyncio.create_task(
            plugin.before_model_callback(callback_context=context, llm_request=SimpleNamespace(model="model"))
        )
    assert await asyncio.to_thread(started.wait, 10)
    if ending == "asyncio":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        scope.cancel()
        await task
        assert scope.cancelled_caught
    finish.set()
    await plugin.close()
    assert lease_statuses(pg_database_url) == ["released"]
    assert not charges(service)


@pytest.mark.asyncio
async def test_retry_settlement_and_close_waits(
    service: CreditsService, pg_database_url: str, monkeypatch: Any
) -> None:
    settle = service.settle
    attempts = 0
    started = threading.Event()
    proceed = threading.Event()

    def flaky(*args: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            if attempts == 1:
                started.set()
                assert proceed.wait(10)
            raise StoreUnavailableError("offline")
        return settle(*args, **kwargs)

    monkeypatch.setattr(service, "settle", flaky)
    retry = BursarRetryOptions(max_attempts=4, base_delay_seconds=0.05, max_delay_seconds=0.05, jitter=False)
    plugin = BursarPlugin(service, retry_options=retry)
    runner = runner_for(Agent(name="agent", model=TestLlm(model="requested")), [plugin])

    async def consume() -> None:
        _ = [event async for event in run(runner)]

    task = asyncio.create_task(consume())
    assert await asyncio.to_thread(started.wait, 10)
    await asyncio.wait_for(task, 7)  # The callback stops waiting after five seconds.
    closing = asyncio.create_task(plugin.close())
    await asyncio.sleep(0)
    assert not closing.done()
    proceed.set()
    await closing
    await runner.close()
    assert attempts == 3
    assert lease_statuses(pg_database_url) == ["settled"]
    assert len(charges(service)) == 1


@pytest.mark.asyncio
async def test_unknown_operation_denies_before_provider(service: CreditsService, pg_database_url: str) -> None:
    model = TestLlm(model="requested")
    runner = runner_for(Agent(name="agent", model=model), [BursarPlugin(service, operation="unknown")])
    events = [event async for event in run(runner)]
    await runner.close()
    assert model.calls == 0
    assert events[-1].error_code == "CONFIG_ERROR"
    assert lease_statuses(pg_database_url) == []


@pytest.mark.asyncio
async def test_receipt_setup_failure_denies_before_provider(service: CreditsService, pg_database_url: str) -> None:
    class BrokenSource:
        def begin(self) -> Any:
            raise RuntimeError("capture unavailable")

    model = TestLlm(model="requested")
    runner = runner_for(Agent(name="agent", model=model), [BursarPlugin(service, receipt_source=BrokenSource())])
    events = [event async for event in run(runner)]
    await runner.close()
    assert events[-1].error_code == "BILLING_UNAVAILABLE"
    assert model.calls == 0
    assert lease_statuses(pg_database_url) == ["released"]
    assert not charges(service)


@pytest.mark.asyncio
async def test_cancelled_receipt_setup_cleanup_is_drained_by_close(
    service: CreditsService, pg_database_url: str, monkeypatch: Any
) -> None:
    class BrokenSource:
        def begin(self) -> Any:
            raise RuntimeError("capture unavailable")

    started = threading.Event()
    proceed = threading.Event()
    release = service.release

    def delayed(*args: Any, **kwargs: Any) -> Any:
        started.set()
        assert proceed.wait(10)
        return release(*args, **kwargs)

    monkeypatch.setattr(service, "release", delayed)
    plugin = BursarPlugin(service, receipt_source=BrokenSource())
    context = SimpleNamespace(invocation_id="invocation", branch=None, agent_name="agent", user_id=USER)
    task = asyncio.create_task(
        plugin.before_model_callback(callback_context=context, llm_request=SimpleNamespace(model="model"))
    )
    assert await asyncio.to_thread(started.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    closing = asyncio.create_task(plugin.close())
    await asyncio.sleep(0)
    assert not closing.done()
    proceed.set()
    await closing
    assert lease_statuses(pg_database_url) == ["released"]
    assert not charges(service)


@pytest.mark.asyncio
async def test_missing_token_counts_not_published(pg_store: PostgresStore, pg_database_url: str) -> None:
    config = deepcopy(CONFIG)
    config["pricing"]["operations"]["completion"]["measures"] = {"calls": {"unit": "call"}}
    config["pricing"]["rate_cards"]["standard"]["operations"]["completion"] = {
        "charge": {"type": "per_unit", "measure": "calls", "rate": "1"}
    }
    service = CreditsService(store=pg_store)
    service.catalog.publish_and_activate(config)
    service.add_credits(USER, Decimal(100), idempotency_key="fund")
    runner = runner_for(
        Agent(name="agent", model=TestLlm(model="requested", mode="no_usage")),
        [BursarPlugin(service, publish_costs=True)],
    )
    _ = [event async for event in run(runner)]
    await runner.close()
    session = await runner.session_service.get_session(app_name="billing_test", user_id=USER, session_id="session")
    assert session is not None
    assert not any(key.startswith("bursar:") for key in session.state)
    assert lease_statuses(pg_database_url) == ["settled"]
    assert len(charges(service)) == 1


@pytest.mark.asyncio
async def test_unpriceable_usage_is_logged_and_released(service: CreditsService, pg_database_url: str) -> None:
    logger = MagicMock()
    source = ReceiptSource(ProviderReceipt(measures={"input_tokens": Decimal(3)}))
    gate = asyncio.Event()
    plugin = BursarPlugin(service, receipt_source=source, logger=logger, publish_costs=True)
    runner = runner_for(
        Agent(name="agent", model=TestLlm(model="requested", mode="stream_no_usage", gate=gate)), [plugin]
    )
    stream = run(runner)
    await anext(stream)
    await stream.aclose()
    await runner.close()
    assert lease_statuses(pg_database_url) == ["released"]
    assert not charges(service)
    assert any(call.args[0] == "adk_billing_settle_failed" for call in logger.error.call_args_list)


@pytest.mark.asyncio
async def test_unmatched_pricing_rule_releases(pg_store: PostgresStore, pg_database_url: str) -> None:
    config = deepcopy(CONFIG)
    del config["pricing"]["rate_cards"]["standard"]["operations"]["completion"]["charge"]
    service = CreditsService(store=pg_store)
    service.catalog.publish_and_activate(config)
    service.add_credits(USER, Decimal(100), idempotency_key="fund")
    logger = MagicMock()
    runner = runner_for(Agent(name="agent", model=TestLlm(model="requested")), [BursarPlugin(service, logger=logger)])
    _ = [event async for event in run(runner)]
    await runner.close()
    assert lease_statuses(pg_database_url) == ["released"]
    assert not charges(service)
    event = next(call.args[1] for call in logger.error.call_args_list if call.args[0] == "adk_billing_settle_failed")
    assert event["user_id"] == USER
    assert event["measures"]["input_tokens"] == 3
    assert event["dimensions"]["model"] == "served-model"
    assert "no price rule matched" in event["error"]
