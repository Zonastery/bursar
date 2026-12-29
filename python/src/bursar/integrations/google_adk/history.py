"""Recover the public cost state of an owned ADK session."""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import TYPE_CHECKING

from bursar.integrations.google_adk.costs import (
    COST_RECEIPT_PREFIX,
    LATEST_COST_KEY,
    CostReceipt,
    cost_receipt_from_charge,
    parse_cost_receipt,
)

if TYPE_CHECKING:
    from google.adk.sessions import Session

    from bursar.bursar import CreditsCapability


def _recorded_calls(session: Session) -> tuple[Counter[str], dict[str, CostReceipt]]:
    calls: Counter[str] = Counter()
    receipts: dict[str, CostReceipt] = {}
    for event in session.events:
        if event.partial:
            continue
        invocation = event.invocation_id
        if invocation:
            if event.author == "user":
                # An interrupted turn may have settled without a final model event.
                calls.setdefault(invocation, 0)
            elif event.usage_metadata is not None or (
                event.content and event.content.role == "model" and not event.error_code
            ):
                calls[invocation] += 1
        for key, value in event.actions.state_delta.items():
            if receipt := parse_cost_receipt(key, value):
                receipts[key] = receipt

    # Error and after-run callbacks can finish a settlement outside a model event.
    for key, value in session.state.items():
        if receipt := parse_cost_receipt(key, value):
            receipts[key] = receipt
    return calls, receipts


async def restore_cost_state(
    credits: CreditsCapability,
    session: Session,
    *,
    feature: str | None = None,
    reference_type: str = "adk_invocation",
    operation: str = "completion",
    subject_id: str | None = None,
) -> dict[str, CostReceipt | str] | None:
    """Restore settled calls, including rewound replies, from a trusted, full ADK session.

    Only query references with missing receipts. This assumes the plugin's default
    invocation ID references. Use the same billing subject as the plugin when it
    differs from session.user_id. No model requests or charges are made. Return
    None if a measured call still lacks a price, to avoid showing a partial sum.
    """
    calls, receipts = _recorded_calls(session)
    seen = Counter(item["invocationId"] for item in receipts.values())
    missing = [ref for ref, count in calls.items() if seen[ref] < max(1, count)]
    if missing:
        charges = await asyncio.to_thread(
            credits.list_usage_charges_by_reference,
            subject_id if subject_id is not None else session.user_id,
            reference_type=reference_type,
            reference_ids=missing,
        )
        references = set(missing)
        for charge in charges:
            if charge.operation != operation or charge.feature != feature:
                continue
            receipt = cost_receipt_from_charge(charge)
            if receipt is not None and receipt["invocationId"] in references:
                receipts[COST_RECEIPT_PREFIX + receipt["chargeId"]] = receipt

    # ADK's rewind hides the original response but cannot undo its settled usage.
    # A recovered charge may also arrive later than the most recent invocation.
    settled = Counter(item["invocationId"] for item in receipts.values())
    if any(settled[ref] < count for ref, count in calls.items()):
        return None
    result: dict[str, CostReceipt | str] = dict(receipts)
    latest = next((ref for ref in reversed(calls) if ref in settled), session.state.get(LATEST_COST_KEY))
    if isinstance(latest, str) and latest in settled:
        result[LATEST_COST_KEY] = latest
    return result
