"""Process-local active-turn sink for tool-mode replies (`output_mode: tool`).

Each live `ProductionHost.chat` turn in `tool` mode mounts one `ToolTurnSink`
keyed by `session_key` (bound to its `delivery_generation` and chat scope) and
unmounts it in `finally` before draining `StreamDeliveryQueue`.

`send_reply` MCP calls authenticate via the per-session `ACPMcpCredential`
bearer token (`session_key` + `generation` + `route`), validate inputs
synchronously, and feed decisions directly into the active turn's single FIFO
`StreamDeliveryQueue` — requiring no ACP `rawOutput` tool-receipt mirroring
while preserving strict turn ordering and generation isolation.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class ToolTurnSink:
    """单轮工具输出接收口：把 send_reply 产出的决策送入本轮唯一出站队列。"""

    session_key: str
    delivery_generation: int
    scope_kind: Literal["private", "group"]
    target_id: str
    domain: str
    run_id: str
    loop: asyncio.AbstractEventLoop | None = None
    enqueue: Callable[[dict[str, Any]], None] | None = None
    on_batch_done: Callable[[], None] | None = None
    decisions: list[dict[str, Any]] = field(default_factory=list)
    closed: bool = False


def _enqueue_batch(
    enqueue: Callable[[dict[str, Any]], None],
    decisions: list[dict[str, Any]],
    on_batch_done: Callable[[], None] | None = None,
) -> None:
    for decision in decisions:
        enqueue(decision)
    if on_batch_done is not None:
        on_batch_done()


class ToolOutputRegistry:
    """活跃轮工具输出接收口注册表（仅本进程存活态，不持久化、不跨轮保留）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sinks: dict[str, ToolTurnSink] = {}

    def register(self, sink: ToolTurnSink) -> None:
        with self._lock:
            self._sinks[sink.session_key] = sink

    def unregister(self, sink: ToolTurnSink) -> None:
        with self._lock:
            sink.closed = True
            if self._sinks.get(sink.session_key) is sink:
                self._sinks.pop(sink.session_key, None)

    def submit(
        self,
        *,
        session_key: str,
        delivery_generation: int,
        scope_kind: Literal["private", "group"],
        target_id: str,
        domain: str,
        decisions: list[dict[str, Any]],
    ) -> str | None:
        """校验活跃轮归属并入队；成功返回 None，拒绝返回可读错误原因。"""
        with self._lock:
            sink = self._sinks.get(session_key)
            if sink is None or sink.closed:
                return "no active turn for this session"
            if sink.delivery_generation != delivery_generation:
                return "stale session generation"
            if (sink.scope_kind, sink.target_id, sink.domain) != (
                scope_kind,
                target_id,
                domain,
            ):
                return "target does not match active turn scope"
            if decisions:
                sink.decisions.extend(decisions)
            visible = [item for item in decisions if item.get("should_reply")]
            enqueue = sink.enqueue
            on_batch_done = sink.on_batch_done
            loop = sink.loop

        if enqueue is not None and visible:
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if loop is None or running is loop:
                _enqueue_batch(enqueue, visible, on_batch_done)
            else:
                loop.call_soon_threadsafe(_enqueue_batch, enqueue, visible, on_batch_done)
        return None


tool_output_registry = ToolOutputRegistry()
