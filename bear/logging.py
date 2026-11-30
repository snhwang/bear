"""Logging and traceability for BEAR pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable
from threading import RLock

from bear.models import ScoredInstruction


@dataclass
class RetrievalEvent:
    """Describes what happened during a retrieval + composition cycle."""

    query: str
    instructions: list[ScoredInstruction]
    guidance: str = ""
    response: str = ""
    metadata: dict = field(default_factory=dict)


_log_handler: Callable[[RetrievalEvent], None] | None = None


class EventSubscriptions:
    """Observers owned by one retriever, with independently removable handles."""

    def __init__(self) -> None:
        self._handlers: dict[object, Callable[[RetrievalEvent], None]] = {}
        self._lock = RLock()

    def subscribe(self, handler: Callable[[RetrievalEvent], None]) -> Callable[[], None]:
        token = object()
        with self._lock:
            self._handlers[token] = handler

        def unsubscribe() -> None:
            with self._lock:
                self._handlers.pop(token, None)

        return unsubscribe

    def emit(self, event: RetrievalEvent) -> None:
        with self._lock:
            handlers = list(self._handlers.values())
        for handler in handlers:
            handler(event)


def set_log_handler(handler: Callable[[RetrievalEvent], None] | None) -> None:
    """Set a global handler for retrieval events.

    Args:
        handler: A callable that receives RetrievalEvent objects.
                 Pass None to clear the handler.
    """
    global _log_handler
    _log_handler = handler


def emit_event(event: RetrievalEvent) -> None:
    """Emit a retrieval event to the registered handler."""
    if _log_handler is not None:
        _log_handler(event)
