"""群消息攒批、判定闸门、交棒插话、出站外审与主动退窗调度。

一条群消息进来只做两件轻活：记账 + 排一个防抖定时器，绝不阻塞主插件的事件
处理（matcher 用 ``priority=95, block=False``）。三类能力共享每群独立追加滑窗
与同一份固定系统提示词，保证上游前缀缓存不因切换模式而失效：

1. 未开窗（``active_window_alive=False``）且启用 ``interject_enabled``：
   按 ``[模式:插话判定]`` 判定 ``INTERJECT``／``SILENT``，建议插话时二次复查群态后
   交棒 ``bridge_api.trigger_group_interject`` 并置冷却；
2. 已开窗（``active_window_alive=True``）且启用 ``active_exit_enabled``：
   按 ``[模式:退窗判定]`` 判定 ``KEEP``／``EXIT``，建议退窗时二次复查无在跑 turn 后
   调用 ``bridge_api.close_group_window`` 主动退窗；
3. 主插件群聊出站前（启用 ``outbound_review_enabled``）：
   经 ``bridge_api.register_outbound_reviewer`` 注册回调，按 ``[模式:出站外审]``
   判定 ``ALLOW``／``ALLOW_EXIT``／``BLOCK``／``BLOCK_EXIT``；任何超时或异常一律
   fail-open 放行，绝不卡死正常聊天。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from nonebot import logger

from . import context_window as cw
from . import judge_client
from .config import JudgeConfig, load_config

# bridge 覆盖值的“未指定”哨兵：区分“没给”和“显式给了 None 表示不可用”。
_UNSET = object()

OUTBOUND_REVIEWER_NAME = "acp-judge"


def resolve_adapter_name(bot: Any) -> str:
    """Bot → 归一化 adapter 名，与主插件同一个归一化口径。"""
    try:
        from nonebot_plugin_acp.core.platform_compat import (
            adapter_name_of as _adapter_name_of,
        )

        return _adapter_name_of(bot)
    except Exception:  # noqa: BLE001 - 主插件缺席时插件静默待机，不炸事件循环
        adapter = getattr(bot, "adapter", "") or ""
        name = adapter.get_name() if hasattr(adapter, "get_name") else adapter
        return (str(name or "")).lower().replace(" ", "").replace(".", "") or "unknown"


@dataclass
class GroupRuntime:
    """单个群的调度状态（内存态，重启即弃）。"""

    adapter: str
    group_id: str
    window: cw.GroupContextWindow
    pending: int = 0
    timer: asyncio.Task | None = None
    cooldown_until: float = 0.0
    last_judge_ts: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class JudgeScheduler:
    """攒批 + 闸门 + 插话／退窗／外审调度器；一个进程一个实例，按群分状态。"""

    def __init__(
        self,
        *,
        config_loader: Callable[[], JudgeConfig] = load_config,
        bridge: Any = _UNSET,
        judge: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._config_loader = config_loader
        self._config: JudgeConfig | None = None
        self._bridge_override = bridge
        self._bridge: Any = _UNSET
        self._judge = judge or judge_client.judge
        self._clock = clock
        self._groups: dict[tuple[str, str], GroupRuntime] = {}
        self._reviewer_registered = False

    # ------------------------------------------------------------------ 配置
    @property
    def config(self) -> JudgeConfig:
        if self._config is None:
            self._config = self._config_loader()
        return self._config

    def reload_config(self) -> JudgeConfig:
        """重新加载配置；先取消在途防抖定时器再重建滑窗，并同步出站外审钩子注册状态。"""
        self._config = self._config_loader()
        for runtime in list(self._groups.values()):
            self._cancel_timer(runtime)
        self._groups.clear()
        self.sync_outbound_reviewer()
        return self._config

    def status_line(self) -> str:
        """启动期一行状态说明：待机原因或生效参数。"""
        cfg = self.config
        if not cfg.enabled:
            return "已停用（enabled: false），静默待机"
        if not cfg.is_configured():
            return "未配置 api_key／model／api_base_url，静默待机"
        modes = []
        if cfg.interject_enabled:
            modes.append("插话")
        if cfg.outbound_review_enabled:
            modes.append("出站外审")
        if cfg.active_exit_enabled:
            modes.append("主动退窗")
        mode_text = "＋".join(modes) if modes else "全部子开关关闭"
        return (
            f"已启用（{mode_text}）：滑窗 {cfg.context_max_tokens}/{cfg.context_keep_tokens} tokens，"
            f"静默 {cfg.context_idle_trim_sec:g}s 截断，"
            f"攒 {cfg.batch_message_threshold} 条或 {cfg.batch_debounce_sec:g}s 判定，"
            f"冷却 {cfg.interject_cooldown_sec:g}s"
        )

    # ------------------------------------------------------------------ 桥接
    def _resolve_bridge(self) -> Any:
        if self._bridge_override is not _UNSET:
            return self._bridge_override
        if self._bridge is _UNSET:
            try:
                from nonebot_plugin_acp import bridge_api

                self._bridge = bridge_api
            except Exception as exc:  # noqa: BLE001 - 主插件缺席时静默待机
                logger.warning(
                    f"[acp-judge] 主插件桥接层不可用，插件静默待机: {exc}"
                )
                self._bridge = None
        return self._bridge

    def sync_outbound_reviewer(self) -> bool:
        """按配置在主插件桥接层注册或注销出站外审回调；未启用时保持零注册零开销。"""
        bridge = self._resolve_bridge()
        if bridge is None:
            self._reviewer_registered = False
            return False
        cfg = self.config
        should_register = (
            cfg.enabled and cfg.is_configured() and cfg.outbound_review_enabled
        )
        if should_register:
            register = getattr(bridge, "register_outbound_reviewer", None)
            if callable(register):
                register(OUTBOUND_REVIEWER_NAME, self.review_outbound)
                self._reviewer_registered = True
                return True
            return False
        if self._reviewer_registered:
            unregister = getattr(bridge, "unregister_outbound_reviewer", None)
            if callable(unregister):
                unregister(OUTBOUND_REVIEWER_NAME)
            self._reviewer_registered = False
        return False

    # ------------------------------------------------------------------ 记账
    def _runtime(self, adapter: str, group_id: str) -> GroupRuntime:
        key = (adapter, str(group_id))
        runtime = self._groups.get(key)
        if runtime is not None:
            return runtime
        cfg = self.config
        runtime = GroupRuntime(
            adapter=adapter,
            group_id=str(group_id),
            window=cw.new_window(
                adapter=adapter,
                group_id=str(group_id),
                system_text=judge_client.build_system_prompt(cfg),
                max_tokens=cfg.context_max_tokens,
                keep_tokens=cfg.context_keep_tokens,
                idle_trim_sec=cfg.context_idle_trim_sec,
            ),
        )
        self._groups[key] = runtime
        return runtime

    def active(self, adapter: str, group_id: str) -> bool:
        """当前配置下该群是否参与本插件能力（停用/未配置/超出群范围一律 False）。"""
        cfg = self.config
        if not cfg.enabled or not cfg.is_configured():
            return False
        return cfg.group_enabled(adapter, group_id)

    # 单条渲染截断上限（字符），配合 expand_forward=False 防止超大转发撑爆小模型滑窗。
    _RENDER_MAX_CHARS_PER_MESSAGE = 400

    async def observe(
        self,
        *,
        adapter: str,
        group_id: str,
        is_bot: bool = False,
        user_id: str = "",
        now: float | None = None,
    ) -> str:
        """记一条群消息并安排判定；返回本次调度动作（便于测试与观测）。"""
        if is_bot:
            return "skipped_bot"
        if not self.active(adapter, group_id):
            return "skipped_inactive"
        cfg = self.config
        if not cfg.interject_enabled and not cfg.active_exit_enabled:
            return "skipped_inactive"
        if user_id:
            bridge = self._resolve_bridge()
            ignored_fn = getattr(bridge, "is_ignored_group_sender", None)
            if callable(ignored_fn):
                try:
                    if ignored_fn(adapter, str(group_id), str(user_id)):
                        return "skipped_ignored_sender"
                except Exception:  # noqa: BLE001 - 桥接判定异常不阻塞正常调度
                    pass
        runtime = self._runtime(adapter, group_id)
        runtime.pending += 1
        now = self._clock() if now is None else now
        if runtime.pending >= cfg.batch_message_threshold:
            return self._schedule(runtime, now=now, immediate=True)
        return self._schedule(runtime, now=now, immediate=False)

    def _fetch_fresh_messages(
        self,
        bridge: Any,
        runtime: GroupRuntime,
        adapter: str,
        group_id: str,
        cfg: JudgeConfig,
    ) -> tuple[list[object], str, bool]:
        """拉取增量群消息并渲染聊天正文。

        优先调用主插件桥接层 ``render_group_messages``，与主会话共享同一套行头、
        身份档位（[我]/[黑名单]/[其他BOT]/[主人]/[管理员]/[普通用户]）与 [有人@我] 拼装；
        未提供该接口的旧桥接或轻量测试替身平滑回落到 ``get_recent_group_messages``。
        返回 ``(fresh_messages, rendered_text, used_main_renderer)``。
        """
        renderer = getattr(bridge, "render_group_messages", None)
        if callable(renderer):
            rendered, fresh = renderer(
                adapter,
                group_id,
                after_id=runtime.window.last_seen_msg_id,
                limit=cfg.recent_fetch_limit,
                include_bot=True,
                max_chars_per_message=self._RENDER_MAX_CHARS_PER_MESSAGE,
                expand_forward=False,
            )
            return list(fresh or ()), str(rendered or ""), True
        messages = bridge.get_recent_group_messages(
            adapter, group_id, limit=cfg.recent_fetch_limit, include_bot=True
        )
        fresh = runtime.window.select_new(messages)
        rendered = cw.format_messages(fresh) if fresh else ""
        return fresh, rendered, False

    def _schedule(self, runtime: GroupRuntime, *, now: float, immediate: bool) -> str:
        cfg = self.config
        if immediate:
            delay = runtime.last_judge_ts + cfg.min_judge_interval_sec - now
            delay = max(0.0, delay)
            action = "judge_now" if delay <= 0 else "judge_delayed"
        else:
            delay = max(0.0, cfg.batch_debounce_sec)
            action = "debounce"
        self._cancel_timer(runtime)
        runtime.timer = asyncio.get_running_loop().create_task(
            self._run_later(runtime, delay)
        )
        return action

    @staticmethod
    def _cancel_timer(runtime: GroupRuntime) -> None:
        timer = runtime.timer
        runtime.timer = None
        if timer is not None and not timer.done():
            timer.cancel()

    async def _run_later(self, runtime: GroupRuntime, delay: float) -> None:
        task = asyncio.current_task()
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            if runtime.timer is task:
                runtime.timer = None
            await self.judge_group(runtime.adapter, runtime.group_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 后台判定失败不得影响事件循环
            logger.warning(
                f"[acp-judge] 判定任务异常 adapter={runtime.adapter} "
                f"group={runtime.group_id}: {type(exc).__name__}: {exc}"
            )
        finally:
            if runtime.timer is task:
                runtime.timer = None

    # ------------------------------------------------------------------ 判定闸门
    @staticmethod
    def _base_block_reason(state: Any) -> str | None:
        """插话与退窗共用的前置群态闸门（不含 active_window_alive）。"""
        if not getattr(state, "runtime_ready", False):
            return "runtime_not_ready"
        if not getattr(state, "group_allowed", False):
            return "group_not_allowed"
        if getattr(state, "strict_mode", False):
            return "strict_mode"
        if getattr(state, "fault_tripped", False):
            return "fault_tripped"
        if getattr(state, "in_flight", False):
            return "turn_in_flight"
        return None

    @classmethod
    def _state_block_reason(cls, state: Any) -> str | None:
        """未开窗插话判定的完整群态闸门。"""
        base = cls._base_block_reason(state)
        if base is not None:
            return base
        if getattr(state, "active_window_alive", False):
            return "window_already_active"
        return None

    async def _call_judge(
        self,
        cfg: JudgeConfig,
        payload: list[dict],
        *,
        mode: str,
        timeout_sec: float | None = None,
    ) -> judge_client.JudgeDecision:
        """统一调判定函数；兼容测试里只收 (cfg, payload) 两参的轻量替身。"""
        try:
            return await self._judge(cfg, payload, mode=mode, timeout_sec=timeout_sec)
        except TypeError:
            return await self._judge(cfg, payload)

    @staticmethod
    def _effective_cooldown_until(
        runtime: GroupRuntime, state: Any, cfg: JudgeConfig
    ) -> float:
        """插话冷却截止时刻：<=0 关闭；否则取“交棒冷却”与“最近活跃窗退窗时刻＋冷却”较晚者。"""
        cd = float(cfg.interject_cooldown_sec or 0.0)
        if cd <= 0.0:
            return 0.0
        until = float(runtime.cooldown_until or 0.0)
        ended_ts = float(getattr(state, "last_window_ended_ts", 0.0) or 0.0)
        if ended_ts > 0.0:
            until = max(until, ended_ts + cd)
        return until

    # -------------------------------------------------------------- 插话 & 退窗
    async def judge_group(self, adapter: str, group_id: str) -> str:
        """对一个群执行一次判定：未开窗走插话判定，已开窗走主动退窗判定。"""
        group_id = str(group_id)
        if not self.active(adapter, group_id):
            return "skipped_inactive"
        bridge = self._resolve_bridge()
        if bridge is None:
            return "bridge_unavailable"

        runtime = self._runtime(adapter, group_id)
        cfg = self.config
        now = self._clock()
        if runtime.lock.locked():
            return "busy"

        async with runtime.lock:
            runtime.pending = 0
            state = bridge.get_group_state(adapter, group_id)
            base_blocked = self._base_block_reason(state)
            if base_blocked is not None:
                logger.debug(
                    f"[acp-judge] 群态闸门跳过 adapter={adapter} "
                    f"group={group_id} reason={base_blocked}"
                )
                return f"blocked:{base_blocked}"

            window_alive = bool(getattr(state, "active_window_alive", False))
            if window_alive:
                if not cfg.active_exit_enabled:
                    return "blocked:window_already_active"
                mode = judge_client.MODE_EXIT_WINDOW
            else:
                if not cfg.interject_enabled:
                    return "skipped_inactive"
                if now < self._effective_cooldown_until(runtime, state, cfg):
                    return "cooldown"
                mode = judge_client.MODE_INTERJECT

            fresh, rendered_text, used_main_renderer = self._fetch_fresh_messages(
                bridge, runtime, adapter, group_id, cfg
            )
            if not fresh or not any(not cw.is_non_human_or_ignored(m) for m in fresh):
                if fresh:
                    runtime.window.mark_seen(fresh)
                return "no_messages"
            if cw.meaningful_char_count(fresh) < cfg.min_meaningful_chars:
                runtime.window.mark_seen(fresh)
                return "low_signal"

            mode_label = judge_client.MODE_LABELS[mode]
            user_text = cw.format_mode_turn(
                mode_label,
                rendered_text,
                now=now if used_main_renderer else None,
            )
            user_text, trimmed = runtime.window.prepare(user_text, now=now)
            payload = runtime.window.build_messages(user_text)
            runtime.last_judge_ts = self._clock()
            decision = await self._call_judge(cfg, payload, mode=mode)
            if not decision.ok:
                return "error"

            runtime.window.commit(
                user_text,
                action=decision.action,
                reason=decision.reason,
                now=now,
            )
            runtime.window.mark_seen(fresh)
            logger.info(
                f"[acp-judge] 判定完成 adapter={adapter} group={group_id} "
                f"mode={mode} action={decision.action} msgs={len(fresh)} "
                f"trimmed={trimmed} reason={decision.reason or '-'} "
                f"{cw.messages_preview(payload)}"
            )

            if mode == judge_client.MODE_EXIT_WINDOW:
                if not decision.close_window:
                    return "window_kept"
                recheck = bridge.get_group_state(adapter, group_id)
                recheck_base = self._base_block_reason(recheck)
                if recheck_base is not None:
                    return f"recheck_blocked:{recheck_base}"
                if not getattr(recheck, "active_window_alive", False):
                    return "window_already_closed"
                closed = bridge.close_group_window(
                    adapter, group_id, reason=decision.reason
                )
                if closed and cfg.interject_cooldown_sec > 0:
                    runtime.cooldown_until = max(
                        runtime.cooldown_until,
                        self._clock() + cfg.interject_cooldown_sec,
                    )
                return "window_exited" if closed else "window_already_closed"

            if not decision.interject:
                return "silent"

            recheck = bridge.get_group_state(adapter, group_id)
            blocked = self._state_block_reason(recheck)
            if blocked is not None:
                logger.info(
                    f"[acp-judge] 交棒前复查放弃 adapter={adapter} "
                    f"group={group_id} reason={blocked}"
                )
                return f"recheck_blocked:{blocked}"

            result = await bridge.trigger_group_interject(
                adapter, group_id, reason=decision.reason
            )
            if getattr(result, "accepted", False):
                if cfg.interject_cooldown_sec > 0:
                    runtime.cooldown_until = max(
                        runtime.cooldown_until,
                        self._clock() + cfg.interject_cooldown_sec,
                    )
                logger.info(
                    f"[acp-judge] 已交棒插话 adapter={adapter} group={group_id} "
                    f"reason={decision.reason}"
                )
                return "interjected"
            return f"rejected:{getattr(result, 'reason', 'unknown')}"

    # -------------------------------------------------------------- 出站外审
    def _make_review_decision(
        self, bridge: Any, *, allow: bool = True, close_window: bool = False, reason: str = ""
    ) -> Any:
        cls = getattr(bridge, "OutboundReviewDecision", None)
        if cls is None:
            from nonebot_plugin_acp.bridge_api import OutboundReviewDecision

            cls = OutboundReviewDecision
        return cls(allow=allow, close_window=close_window, reason=reason)

    async def review_outbound(self, ctx: Any) -> Any:
        """群聊出站外审回调：审查大模型草稿，可阻断和／或要求退窗，异常一律 fail-open。"""
        bridge = self._resolve_bridge()
        if bridge is None:
            return self._make_review_decision(None, allow=True)
        cfg = self.config
        adapter = str(getattr(ctx, "adapter", "") or "")
        group_id = str(getattr(ctx, "group_id", "") or "")
        if not cfg.outbound_review_enabled or not self.active(adapter, group_id):
            return self._make_review_decision(bridge, allow=True)

        text = str(getattr(ctx, "text", "") or "")
        media_count = int(getattr(ctx, "media_count", 0) or 0)
        is_sticker = bool(getattr(ctx, "is_sticker", False))
        # 纯表情无文字时小模型无视觉内容可审，直接零开销放行。
        if is_sticker and not text.strip():
            return self._make_review_decision(bridge, allow=True)

        runtime = self._runtime(adapter, group_id)
        now = self._clock()
        timeout = min(cfg.request_timeout_sec, cfg.outbound_review_timeout_sec)
        mode = judge_client.MODE_OUTBOUND_REVIEW
        mode_label = judge_client.MODE_LABELS[mode]

        async def _execute_review(mutate_window: bool) -> judge_client.JudgeDecision:
            recent_text = ""
            fresh: list[object] = []
            used_main_renderer = False
            try:
                fresh, recent_text, used_main_renderer = self._fetch_fresh_messages(
                    bridge, runtime, adapter, group_id, cfg
                )
            except Exception:  # noqa: BLE001 - 拉历史失败不影响外审草稿本身
                fresh = []
                recent_text = ""
                used_main_renderer = False

            body = cw.format_outbound_review_body(
                text,
                recent_text=recent_text,
                media_count=media_count,
                is_sticker=is_sticker,
            )
            user_text = cw.format_mode_turn(
                mode_label,
                body,
                now=now if used_main_renderer else None,
            )
            if mutate_window:
                user_text, _trimmed = runtime.window.prepare(user_text, now=now)
                payload = runtime.window.build_messages(user_text)
            else:
                # 滑窗被并发占用时走只读快照，不等待锁、不修改滑窗，避免吃掉 4s 外审预算。
                payload = runtime.window.build_messages(user_text)

            decision = await self._call_judge(
                cfg, payload, mode=mode, timeout_sec=timeout
            )
            if mutate_window and decision.ok:
                runtime.window.commit(
                    user_text,
                    action=decision.action,
                    reason=decision.reason,
                    now=now,
                )
                if fresh:
                    runtime.window.mark_seen(fresh)
            return decision

        if runtime.lock.locked():
            decision = await _execute_review(mutate_window=False)
        else:
            async with runtime.lock:
                decision = await _execute_review(mutate_window=True)

        if not decision.ok:
            return self._make_review_decision(bridge, allow=True)

        if not decision.allow_outbound or decision.close_window:
            logger.info(
                f"[acp-judge] 出站外审裁决 adapter={adapter} group={group_id} "
                f"action={decision.action} reason={decision.reason}"
            )
        return self._make_review_decision(
            bridge,
            allow=decision.allow_outbound,
            close_window=decision.close_window,
            reason=decision.reason,
        )

    # ------------------------------------------------------------------ 收尾
    async def aclose(self) -> None:
        """取消所有在排队的定时器并注销出站外审钩子（插件卸载/测试收尾用）。"""
        for runtime in self._groups.values():
            self._cancel_timer(runtime)
        if self._reviewer_registered:
            bridge = self._resolve_bridge()
            unregister = getattr(bridge, "unregister_outbound_reviewer", None)
            if callable(unregister):
                unregister(OUTBOUND_REVIEWER_NAME)
            self._reviewer_registered = False
        await asyncio.sleep(0)
