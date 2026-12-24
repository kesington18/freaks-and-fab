"""In-process live event bus feeding the owner's Server-Sent-Events stream.

Single-process only: run uvicorn with ONE worker for the MVP (several workers would each have their
own bus). Moving to Postgres LISTEN/NOTIFY or Redis later does not change the callers.
"""

import asyncio
from typing import Any

from app.models import utcnow


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def publish(self, kind: str, data: dict[str, Any]) -> None:
        event = {"kind": kind, "at": utcnow().isoformat(), "data": data}
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:  # a stalled viewer must never slow the till down
                pass


bus = EventBus()


def publish(kind: str, data: dict[str, Any]) -> None:
    bus.publish(kind, data)
