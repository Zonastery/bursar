"""Framework-neutral contracts for metered AI provider calls."""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from bursar.credits.types import CreditMetadata


class ProviderReceipt(BaseModel):
    """The accounting fields from one completed provider call.

    Framework adapters use this compact contract instead of depending on a
    provider SDK's response type. Operational telemetry remains in the host's
    tracing backend; only pricing inputs and financial correlation identifiers
    belong here.
    """

    model_config = ConfigDict(extra="forbid")

    measures: dict[str, Decimal]
    dimensions: dict[str, str | Decimal | bool] = Field(default_factory=dict)
    metadata: CreditMetadata | None = None


class ProviderCall(Protocol):
    """One provider call, including calls that failed or were interrupted."""

    async def receipt(self) -> ProviderReceipt | None:
        """Return the provider's charge after completion, interruption, or failure.

        Called once; may look up the call remotely. Return None if the provider
        was not reached or does not know the charge.
        """


class ProviderReceiptSource(Protocol):
    """Request-local bridge to an authoritative provider response."""

    def begin(self) -> ProviderCall:
        """Start capturing the provider call in the current execution context."""
        ...


__all__ = ["ProviderCall", "ProviderReceipt", "ProviderReceiptSource"]
