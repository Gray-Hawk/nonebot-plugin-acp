"""ACP 运行中 steer 通用回执与能力契约。

供所有 ACP 适配器与宿主调度层共用，不耦合任何具体 harness 实现：
- 即时送达的适配器可返回 ``SteerAck(True)``（或兼容返回 ``bool``），宿主立即记去重名单。
- 工具间隙延迟消费的适配器（例如外部 Hook 信箱／工具间隙队列）在扩展能力里声明
  ``CAP_STEER_RECONCILE``，返回携带 ``deferred_id`` 的 ``SteerAck``，并实现
  ``drain_unconsumed_steers(sid)`` 与 ``discard_steers(sid)``；宿主在轮尾统一对账，
  已消费补记去重，未消费则按原始元数据回队列接力。
"""

from __future__ import annotations

from dataclasses import dataclass

CAP_STEER_RECONCILE = "steer_reconcile"


@dataclass(frozen=True)
class SteerAck:
    """单次 steer 提交的结构化回执；支持直接布尔判定以兼容既有调用方。"""

    accepted: bool
    deferred_id: str | None = None

    def __bool__(self) -> bool:
        return self.accepted


def normalize_steer_ack(raw: bool | SteerAck | None) -> SteerAck:
    """将适配器返回的 bool 或 SteerAck 归一为 SteerAck。"""
    if isinstance(raw, SteerAck):
        return raw
    return SteerAck(accepted=bool(raw))
