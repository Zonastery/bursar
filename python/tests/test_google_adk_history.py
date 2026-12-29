"""Restore costs from complete, rewound and partially settled ADK histories."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from google.adk.events import Event, EventActions
from google.adk.sessions import Session
from google.genai import types

from bursar import CreditsCapability
from bursar.credits.types import UsageCharge
from bursar.integrations.google_adk import COST_RECEIPT_PREFIX, LATEST_COST_KEY, restore_cost_state

pytestmark = pytest.mark.asyncio


def _session(*events: Event, **state: object) -> Session:
    return Session(app_name="tutor", user_id="learner", id="session", events=list(events), state=state)


def _cost(invocation: str, charge_id: str) -> dict[str, object]:
    return {
        COST_RECEIPT_PREFIX + charge_id: {
            "version": 1,
            "chargeId": charge_id,
            "invocationId": invocation,
            "model": "served-model",
            "inputTokens": 70,
            "outputTokens": 8,
            "credits": "0.123456",
        }
    }


def _call(invocation: str, **delta: object) -> Event:
    return Event(
        author="tutor",
        invocation_id=invocation,
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=70, candidates_token_count=8),
        actions=EventActions(state_delta=delta),
    )


def _charge(invocation: str, charge_id: str) -> UsageCharge:
    return UsageCharge(
        usage_id=charge_id,
        account_id="private",
        operation="completion",
        requested=Decimal("0.123456"),
        charged=Decimal(0),
        allowance_requested=Decimal("0.123456"),
        allowance_covered=Decimal("0.123456"),
        billing_disposition="billable",
        feature="chat",
        model="served-model",
        region=None,
        event_at="2026-01-01T00:00:00Z",
        created_at="2026-01-01T00:00:00Z",
        idempotency_key="private",
        metadata={
            "referenceType": "chat",
            "referenceId": invocation,
            "measures": {"input_tokens": "70", "output_tokens": 8},
        },
    )


async def test_complete_history_combines_events_and_session_state_without_reading_billing() -> None:
    credits = MagicMock(spec=CreditsCapability)
    first, second = _cost("run", "first"), _cost("run", "second")
    session = _session(
        Event(author="user", invocation_id="run"),
        _call("run", **_cost("run", "partial")).model_copy(update={"partial": True}),
        _call("run", **first),
        Event(author="tool", invocation_id="run", content=types.Content(role="user")),
        _call("run"),
        **first,
        **second,
        private="never copied",
    )
    before = session.model_dump()
    assert await restore_cost_state(credits, session) == {**first, **second, LATEST_COST_KEY: "run"}
    assert session.model_dump() == before
    assert not credits.mock_calls


async def test_recovery_scopes_the_lookup_to_missing_references_and_the_resolved_subject() -> None:
    credits = MagicMock(spec=CreditsCapability)
    embedded = _cost("paid", "one")
    session = _session(
        _call("paid", **embedded),
        Event(author="user", invocation_id="older"),
        Event(author="tutor", invocation_id="older", content=types.Content(role="model")),
        _call("newer"),
    )
    older = _charge("older", "two")
    credits.list_usage_charges_by_reference.return_value = [
        _charge("newer", "three"),
        older,
        older,
        _charge("foreign", "other-chat"),
        _charge("older", "wrong-feature").model_copy(update={"feature": "diagnostic"}),
        _charge("older", "wrong-operation").model_copy(update={"operation": "embedding"}),
        _charge("older", "invalid").model_copy(update={"metadata": None}),
    ]
    result = await restore_cost_state(
        credits, session, subject_id="billing-account", reference_type="chat", feature="chat"
    )
    credits.list_usage_charges_by_reference.assert_called_once_with(
        "billing-account", reference_type="chat", reference_ids=["older", "newer"]
    )
    assert result == {**embedded, **_cost("older", "two"), **_cost("newer", "three"), LATEST_COST_KEY: "newer"}


async def test_multi_call_run_needs_one_distinct_receipt_per_call() -> None:
    credits = MagicMock(spec=CreditsCapability)
    paid = _cost("run", "one")
    session = _session(_call("run", **paid), _call("run"), **paid)
    first = _charge("run", "one")
    credits.list_usage_charges_by_reference.return_value = [first, first]
    assert await restore_cost_state(credits, session, reference_type="chat", feature="chat") is None
    credits.list_usage_charges_by_reference.assert_called_once_with(
        "learner", reference_type="chat", reference_ids=["run"]
    )
    credits.list_usage_charges_by_reference.return_value = [first, _charge("run", "two")]
    assert await restore_cost_state(credits, session, reference_type="chat", feature="chat") == {
        **paid,
        **_cost("run", "two"),
        LATEST_COST_KEY: "run",
    }


async def test_rewind_and_late_replay_preserve_costs_without_switching_the_latest_run() -> None:
    credits = MagicMock(spec=CreditsCapability)
    original, edited, late = _cost("original", "one"), _cost("edited", "two"), _cost("interrupted", "three")
    session = _session(
        Event(author="user", invocation_id="interrupted"),
        _call("original", **original),
        Event(
            author="system",
            invocation_id="rewind",
            actions=EventActions(rewind_before_invocation_id="original", state_delta={"bursar:cost:one": None}),
        ),
        _call("edited", **edited, **late),
        **late,
        **{LATEST_COST_KEY: "interrupted"},
    )
    assert await restore_cost_state(credits, session) == {**original, **edited, **late, LATEST_COST_KEY: "edited"}
    assert not credits.mock_calls


async def test_interrupted_call_can_settle_late_without_a_final_event() -> None:
    credits = MagicMock(spec=CreditsCapability)
    latest = _cost("latest", "two")
    session = _session(Event(author="user", invocation_id="stopped"), _call("latest", **latest))
    credits.list_usage_charges_by_reference.return_value = [_charge("stopped", "one")]
    assert await restore_cost_state(credits, session, feature="chat", reference_type="chat") == {
        **_cost("stopped", "one"),
        **latest,
        LATEST_COST_KEY: "latest",
    }
    credits.list_usage_charges_by_reference.assert_called_once_with(
        "learner", reference_type="chat", reference_ids=["stopped"]
    )


async def test_state_only_preserves_a_known_latest_pointer_and_drops_private_or_invalid_data() -> None:
    credits = MagicMock(spec=CreditsCapability)
    valid = {**_cost("older", "one"), **_cost("newer", "two"), LATEST_COST_KEY: "newer"}
    session = _session(
        **valid,
        **{
            "bursar:cost:wrong-id": valid["bursar:cost:one"],
            "bursar:cost:invalid": {"version": 2},
            "_bursar_model_leases:default:older": [{"lease_id": "private"}],
        },
    )
    assert await restore_cost_state(credits, session) == valid
    session.state[LATEST_COST_KEY] = "missing"
    assert await restore_cost_state(credits, session) == {**_cost("older", "one"), **_cost("newer", "two")}
    assert not credits.mock_calls


async def test_corrupt_receipt_triggers_a_scoped_lookup_without_fabricating_a_price() -> None:
    credits = MagicMock(spec=CreditsCapability)
    credits.list_usage_charges_by_reference.return_value = []
    session = _session(_call("run", **{"bursar:cost:broken": {"credits": "0"}}))
    assert await restore_cost_state(credits, session) is None
    credits.list_usage_charges_by_reference.assert_called_once_with(
        "learner", reference_type="adk_invocation", reference_ids=["run"]
    )
