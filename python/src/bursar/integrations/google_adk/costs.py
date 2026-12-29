"""Public, versioned model-call costs for ADK session state."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Literal, TypedDict

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config

from bursar.credits.types import UsageCharge

COST_RECEIPT_PREFIX = "bursar:cost:"
LATEST_COST_KEY = "bursar:latest"

_MAX_SAFE_INTEGER = 2**53 - 1
_Text = Annotated[str, Field(pattern=r"\S")]
_Tokens = Annotated[int, Field(ge=0, le=_MAX_SAFE_INTEGER)]


@with_config(ConfigDict(extra="forbid", strict=True))
class CostReceipt(TypedDict):
    """The rated value of one settled call, including any credit allowance."""

    version: Literal[1]
    chargeId: _Text
    invocationId: _Text
    model: _Text
    inputTokens: _Tokens
    outputTokens: _Tokens
    credits: Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)(\.[0-9]{1,6})?$")]


_adapter = TypeAdapter(CostReceipt)


def parse_cost_receipt(key: str, value: object) -> CostReceipt | None:
    """Validate a single public state entry, rejecting extra fields and mismatched keys."""
    if not key.startswith(COST_RECEIPT_PREFIX) or not isinstance(value, dict) or type(value.get("version")) is not int:
        return None
    try:
        receipt = _adapter.validate_python(value)
    except ValidationError:
        return None
    return receipt if key == COST_RECEIPT_PREFIX + receipt["chargeId"] else None


def token_count(value: object) -> int | None:
    """Normalize exact SDK measures and serialized decimal token counts."""
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 16:
        value = int(value)
    if isinstance(value, Decimal) and value.is_finite() and 0 <= value <= _MAX_SAFE_INTEGER and value == int(value):
        return int(value)
    if type(value) is int and 0 <= value <= _MAX_SAFE_INTEGER:
        return value
    return None


def make_cost_receipt(
    charge_id: str | None,
    invocation_id: object,
    model: object,
    measures: Mapping[str, object],
    credits: Decimal,
) -> CostReceipt | None:
    if not charge_id:
        return None
    return parse_cost_receipt(
        COST_RECEIPT_PREFIX + charge_id,
        {
            "version": 1,
            "chargeId": charge_id,
            "invocationId": invocation_id,
            "model": model,
            "inputTokens": token_count(measures.get("input_tokens")),
            "outputTokens": token_count(measures.get("output_tokens")),
            "credits": format(credits, "f"),
        },
    )


def cost_receipt_from_charge(charge: UsageCharge) -> CostReceipt | None:
    """Project a historical charge whose reference ID is the ADK invocation ID."""
    metadata = charge.metadata or {}
    measures = metadata.get("measures")
    if charge.billing_disposition != "billable" or not isinstance(measures, Mapping):
        return None
    return make_cost_receipt(
        charge.usage_id,
        metadata.get("referenceId") or metadata.get("reference_id"),
        charge.model,
        measures,
        charge.requested,
    )
