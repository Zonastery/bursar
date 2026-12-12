"""Typed event emitter for credit lifecycle events.

Events are emitted by ``CreditsService`` after each store operation.
The emitter is optional — inject into ``CreditsService`` constructor,
no-op if omitted.

Usage::

    from bursar.credits.events import CreditEventEmitter

    emitter = CreditEventEmitter()
    emitter.on("credits.deducted", lambda event: print(event))
    manager = CreditsService(store=store, emitter=emitter)
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from typing import Any, Literal, get_args

from pydantic import BaseModel

logger = logging.getLogger(__name__)

CreditEventType = Literal[
    "credits.deducted",
    "credits.deduct_failed",
    "credits.added",
    "credits.refunded",
    "credits.refund_failed",
    "credits.expired",
    "credits.low_balance",
    "credits.plan_changed",
    "credits.reserved",
    "credits.reservation_released",
    "credits.lease_expired",
    "credits.overdraft",
    "credits.cycle_renewed",
    "credits.revoked",
    "credits.quota_blocked",
    "credits.quota_threshold",
]

CREDIT_EVENT_TYPES = frozenset(get_args(CreditEventType))


class CreditEvent(BaseModel):
    """A typed credit lifecycle event."""

    type: CreditEventType
    timestamp: datetime
    user_id: str
    data: dict[str, Any] | None = None


EventHandler = Callable[[CreditEvent], None]


class CreditEventEmitter:
    """Typed pub/sub event emitter for credit events.

    Handlers are registered by event type string and called synchronously
    when the event is emitted. No-op when no handlers are registered.

    Thread-safety: ``_lock`` (a ``threading.RLock``) guards all mutations to
    ``_listeners``.  The emit loop copies the handler list under the lock then
    calls each handler *outside* the lock so a handler that calls ``on()`` or
    ``off()`` during dispatch cannot deadlock.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._listeners: dict[CreditEventType, list[EventHandler]] = {}

    def on(self, event_type: CreditEventType, handler: EventHandler) -> None:
        """Register a handler for a specific event type."""
        with self._lock:
            self._listeners.setdefault(event_type, []).append(handler)

    def off(self, event_type: CreditEventType, handler: EventHandler) -> None:
        """Remove a previously registered handler."""
        with self._lock:
            handlers = self._listeners.get(event_type)
            if handlers:
                with suppress(ValueError):
                    handlers.remove(handler)

    def has_listeners(self, *event_types: CreditEventType) -> bool:
        """Return whether any requested event currently has subscribers."""
        with self._lock:
            return any(self._listeners.get(event_type) for event_type in event_types)

    def emit(self, event: CreditEvent) -> None:
        """Emit an event to all registered handlers.

        The handler list is snapshot-copied under the lock so that handlers
        can safely call ``on()``/``off()`` without risk of deadlock or
        iterator corruption.
        """
        if event.type not in CREDIT_EVENT_TYPES:
            raise ValueError(f"unknown credit event type: {event.type!r}")
        with self._lock:
            handlers = list(self._listeners.get(event.type) or [])
        for handler in handlers:
            try:
                handler(event)
            except Exception:
                logger.exception("Credit event handler failed for event %s", event.type)

    def clear_type(self, event_type: CreditEventType) -> None:
        """Remove all handlers for a specific type."""
        with self._lock:
            self._listeners.pop(event_type, None)

    def clear_all(self) -> None:
        """Remove all handlers for all types."""
        with self._lock:
            self._listeners.clear()
