"""调度器单测：插话攒批与闸门、活跃窗主动退窗、出站外审钩子与并发保护。"""

from __future__ import annotations

import asyncio
import unittest
from dataclasses import dataclass
from types import SimpleNamespace

import nonebot

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init()

from nonebot_plugin_acp_judge import judge_client, scheduler as scheduler_mod  # noqa: E402
from nonebot_plugin_acp_judge.config import JudgeConfig  # noqa: E402

GROUP = "900001"


@dataclass(frozen=True)
class FakeOutboundDecision:
    allow: bool = True
    close_window: bool = False
    reason: str = ""


def make_state(**overrides) -> SimpleNamespace:
    base = dict(
        runtime_ready=True,
        group_allowed=True,
        active_window_alive=False,
        in_flight=False,
        fault_tripped=False,
        strict_mode=False,
        bot_self_id="1000",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def msg(mid: int, *, text: str = "群友在聊部署的具体步骤", ts: int = 0, is_bot: bool = False):
    return SimpleNamespace(
        id=mid, ts=ts or mid * 1000, user_id="10001", nickname="群友", content=text, is_bot=is_bot
    )


class FakeBridge:
    """实现桥接层全部读写口与外审注册表的替身。"""

    OutboundReviewDecision = FakeOutboundDecision

    def __init__(self, *, states=None, messages=None, accepted=True, reason="dispatched"):
        self.states = list(states or [])
        self.messages = list(messages if messages is not None else [msg(1)])
        self.state_calls = 0
        self.message_calls = 0
        self.triggers: list[tuple[str, str, str]] = []
        self.closed_windows: list[tuple[str, str, str]] = []
        self.reviewers: dict[str, object] = {}
        self.accepted = accepted
        self.reason = reason
        self.close_result = True

    def get_group_state(self, adapter: str, group_id: str) -> SimpleNamespace:
        self.state_calls += 1
        if self.states:
            return self.states.pop(0)
        return make_state()

    def get_recent_group_messages(self, adapter, group_id, *, limit=30, include_bot=True):
        self.message_calls += 1
        return list(self.messages)

    async def trigger_group_interject(self, adapter, group_id, *, reason=""):
        self.triggers.append((adapter, group_id, reason))
        return SimpleNamespace(accepted=self.accepted, reason=self.reason)

    def close_group_window(self, adapter, group_id, *, reason=""):
        self.closed_windows.append((adapter, group_id, reason))
        return self.close_result

    def register_outbound_reviewer(self, name: str, hook) -> None:
        self.reviewers[name] = hook

    def unregister_outbound_reviewer(self, name: str) -> bool:
        return self.reviewers.pop(name, None) is not None


class FakeJudge:
    def __init__(self, *, action: str = "SILENT", ok: bool = True, reason: str = "略"):
        self.action = action
        self.ok = ok
        self.reason = reason
        self.calls: list[dict] = []

    async def __call__(self, config, messages, *, mode=judge_client.MODE_INTERJECT, timeout_sec=None):
        self.calls.append({"messages": messages, "mode": mode, "timeout_sec": timeout_sec})
        if not self.ok:
            return judge_client.JudgeDecision.fallback()
        return judge_client.JudgeDecision(
            action=self.action, reason=self.reason, raw_text=f"{self.action}\n{self.reason}", ok=True
        )


def make_config(**overrides) -> JudgeConfig:
    base = dict(
        enabled=True,
        interject_enabled=True,
        outbound_review_enabled=True,
        active_exit_enabled=True,
        api_base_url="https://unit.invalid/v1",
        api_key="unit-placeholder-key",
        model="unit-model",
        outbound_review_timeout_sec=3.5,
        batch_message_threshold=2,
        batch_debounce_sec=5.0,
        min_judge_interval_sec=0.0,
        interject_cooldown_sec=10.0,
        min_meaningful_chars=4,
        recent_fetch_limit=30,
    )
    base.update(overrides)
    return JudgeConfig(**base)


_UNSET = object()


class SchedulerCase(unittest.IsolatedAsyncioTestCase):
    def build(self, *, bridge=_UNSET, judge=None, config=None):
        self.now = 1000.0
        self.config = config or make_config()
        self.bridge = FakeBridge() if bridge is _UNSET else bridge
        self.judge = judge if judge is not None else FakeJudge()
        sched = scheduler_mod.JudgeScheduler(
            config_loader=lambda: self.config,
            bridge=self.bridge,
            judge=self.judge,
            clock=lambda: self.now,
        )
        self.addAsyncCleanup(sched.aclose)
        return sched


class ObserveTests(SchedulerCase):
    async def test_adapter_name_matches_main_plugin_normalization(self) -> None:
        bot = SimpleNamespace(self_id="1000", adapter=SimpleNamespace(get_name=lambda: "OneBot V11"))

        self.assertEqual(scheduler_mod.resolve_adapter_name(bot), "onebotv11")

    async def test_inactive_config_never_schedules(self) -> None:
        sched = self.build(config=make_config(enabled=False))
        self.assertEqual(await sched.observe(adapter="onebotv11", group_id=GROUP), "skipped_inactive")

        sched = self.build(config=make_config(api_key=""))
        self.assertEqual(await sched.observe(adapter="onebotv11", group_id=GROUP), "skipped_inactive")

        sched = self.build(config=make_config(enabled_groups=("900002",)))
        self.assertEqual(await sched.observe(adapter="onebotv11", group_id=GROUP), "skipped_inactive")

        sched = self.build(config=make_config(interject_enabled=False, active_exit_enabled=False))
        self.assertEqual(await sched.observe(adapter="onebotv11", group_id=GROUP), "skipped_inactive")

    async def test_bot_own_messages_are_skipped(self) -> None:
        sched = self.build()

        self.assertEqual(
            await sched.observe(adapter="onebotv11", group_id=GROUP, is_bot=True),
            "skipped_bot",
        )

    async def test_below_threshold_debounces_and_fires_once(self) -> None:
        sched = self.build(
            config=make_config(batch_message_threshold=5, batch_debounce_sec=0.05)
        )

        self.assertEqual(await sched.observe(adapter="onebotv11", group_id=GROUP), "debounce")
        await asyncio.sleep(0.15)

        self.assertEqual(len(self.judge.calls), 1)

    async def test_threshold_fires_immediately(self) -> None:
        sched = self.build()

        self.assertEqual(await sched.observe(adapter="onebotv11", group_id=GROUP), "debounce")
        self.assertEqual(await sched.observe(adapter="onebotv11", group_id=GROUP), "judge_now")

        await asyncio.sleep(0.05)
        self.assertEqual(len(self.judge.calls), 1)
        self.assertEqual(len(sched._groups[("onebotv11", GROUP)].window.turns), 1)

    async def test_new_message_resets_debounce_timer(self) -> None:
        sched = self.build(
            config=make_config(batch_message_threshold=5, batch_debounce_sec=0.12)
        )

        await sched.observe(adapter="onebotv11", group_id=GROUP)
        await asyncio.sleep(0.06)
        await sched.observe(adapter="onebotv11", group_id=GROUP)
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.judge.calls), 0)

        await asyncio.sleep(0.12)
        self.assertEqual(len(self.judge.calls), 1)

    async def test_min_interval_delays_immediate_judge(self) -> None:
        sched = self.build(
            config=make_config(batch_message_threshold=1, min_judge_interval_sec=30.0)
        )
        runtime = sched._runtime("onebotv11", GROUP)
        runtime.last_judge_ts = self.now

        action = await sched.observe(adapter="onebotv11", group_id=GROUP)

        self.assertEqual(action, "judge_delayed")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.judge.calls), 0)


class JudgeGateTests(SchedulerCase):
    async def test_each_group_state_gate_blocks_without_calling_api(self) -> None:
        cases = {
            "runtime_not_ready": dict(runtime_ready=False),
            "group_not_allowed": dict(group_allowed=False),
            "strict_mode": dict(strict_mode=True),
            "fault_tripped": dict(fault_tripped=True),
            "turn_in_flight": dict(in_flight=True),
        }
        for expected, override in cases.items():
            with self.subTest(gate=expected):
                bridge = FakeBridge(states=[make_state(**override)])
                sched = self.build(bridge=bridge, judge=FakeJudge(action="INTERJECT"))

                self.assertEqual(await sched.judge_group("onebotv11", GROUP), f"blocked:{expected}")
                self.assertEqual(self.judge.calls, [])
                self.assertEqual(bridge.message_calls, 0)

    async def test_active_window_blocks_when_active_exit_disabled(self) -> None:
        bridge = FakeBridge(states=[make_state(active_window_alive=True)])
        sched = self.build(
            bridge=bridge,
            judge=FakeJudge(action="EXIT"),
            config=make_config(active_exit_enabled=False),
        )

        self.assertEqual(
            await sched.judge_group("onebotv11", GROUP), "blocked:window_already_active"
        )
        self.assertEqual(self.judge.calls, [])

    async def test_cooldown_blocks_interject_without_fetching_messages(self) -> None:
        sched = self.build()
        runtime = sched._runtime("onebotv11", GROUP)
        runtime.cooldown_until = self.now + 5

        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "cooldown")
        self.assertEqual(self.bridge.message_calls, 0)

    async def test_missing_bridge_is_reported(self) -> None:
        sched = self.build(bridge=None)

        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "bridge_unavailable")

    async def test_no_new_messages_skips(self) -> None:
        sched = self.build(bridge=FakeBridge(messages=[]))

        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "no_messages")
        self.assertEqual(self.judge.calls, [])

    async def test_duplicate_messages_below_watermark_are_not_refed(self) -> None:
        bridge = FakeBridge(messages=[msg(1), msg(2)])
        sched = self.build(bridge=bridge)
        sched._runtime("onebotv11", GROUP).window.last_seen_msg_id = 2

        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "no_messages")
        self.assertEqual(self.judge.calls, [])

    async def test_media_only_batch_advances_watermark_without_api(self) -> None:
        bridge = FakeBridge(messages=[msg(1, text="[图片]"), msg(2, text="[表情包]")])
        sched = self.build(bridge=bridge)

        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "low_signal")
        self.assertEqual(self.judge.calls, [])
        self.assertEqual(sched._runtime("onebotv11", GROUP).window.last_seen_msg_id, 2)

    async def test_concurrent_judge_is_busy(self) -> None:
        gate = asyncio.Event()

        async def slow_judge(config, messages, **kwargs):
            await gate.wait()
            return judge_client.JudgeDecision(action="SILENT", reason="略", raw_text="SILENT", ok=True)

        sched = self.build(judge=slow_judge)
        first = asyncio.create_task(sched.judge_group("onebotv11", GROUP))
        await asyncio.sleep(0.01)

        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "busy")

        gate.set()
        self.assertEqual(await first, "silent")


class JudgeOutcomeTests(SchedulerCase):
    async def test_silent_commits_plain_turn_and_advances_watermark(self) -> None:
        bridge = FakeBridge(messages=[msg(1), msg(2, text="再说一句")])
        sched = self.build(bridge=bridge, judge=FakeJudge(action="SILENT"))

        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "silent")

        window = sched._runtime("onebotv11", GROUP).window
        self.assertEqual(len(window.turns), 1)
        self.assertEqual(window.turns[0].assistant_text, "SILENT\n略")
        self.assertEqual(window.last_seen_msg_id, 2)
        self.assertEqual(bridge.triggers, [])
        self.assertEqual(len(self.judge.calls), 1)
        call = self.judge.calls[0]
        self.assertEqual(call["mode"], judge_client.MODE_INTERJECT)
        payload = call["messages"]
        self.assertEqual(payload[0]["role"], "system")
        self.assertTrue(payload[-1]["content"].startswith("[模式:插话判定]\n"))
        self.assertIn("群友在聊部署", payload[-1]["content"])

    async def test_failure_keeps_history_and_watermark_for_retry(self) -> None:
        sched = self.build(judge=FakeJudge(ok=False))

        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "error")

        window = sched._runtime("onebotv11", GROUP).window
        self.assertEqual(window.turns, [])
        self.assertEqual(window.last_seen_msg_id, 0)

    async def test_interject_triggers_bridge_and_sets_cooldown(self) -> None:
        bridge = FakeBridge(accepted=True)
        sched = self.build(bridge=bridge, judge=FakeJudge(action="INTERJECT", reason="有人提问"))

        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "interjected")

        self.assertEqual(bridge.triggers, [("onebotv11", GROUP, "有人提问")])
        self.assertEqual(
            sched._runtime("onebotv11", GROUP).cooldown_until, self.now + 10.0
        )
        self.assertEqual(await sched.judge_group("onebotv11", GROUP), "cooldown")

    async def test_rejection_does_not_start_cooldown(self) -> None:
        bridge = FakeBridge(accepted=False, reason="window_already_active")
        sched = self.build(bridge=bridge, judge=FakeJudge(action="INTERJECT"))

        self.assertEqual(
            await sched.judge_group("onebotv11", GROUP),
            "rejected:window_already_active",
        )
        self.assertEqual(sched._runtime("onebotv11", GROUP).cooldown_until, 0.0)

    async def test_recheck_blocks_handoff(self) -> None:
        bridge = FakeBridge(
            states=[make_state(), make_state(in_flight=True)], messages=[msg(1)]
        )
        sched = self.build(bridge=bridge, judge=FakeJudge(action="INTERJECT"))

        self.assertEqual(
            await sched.judge_group("onebotv11", GROUP), "recheck_blocked:turn_in_flight"
        )
        self.assertEqual(bridge.triggers, [])

    async def test_bot_messages_included_in_context_but_bot_only_does_not_trigger(self) -> None:
        bot_only = [msg(1, text="机器人刚说过一句", is_bot=True)]
        bridge_bot_only = FakeBridge(messages=bot_only)
        judge_bot_only = FakeJudge(action="INTERJECT")
        sched1 = self.build(bridge=bridge_bot_only, judge=judge_bot_only)
        self.assertEqual(await sched1.judge_group("milky", GROUP), "no_messages")
        self.assertEqual(len(judge_bot_only.calls), 0)

        mixed = [
            msg(1, text="机器人刚说过一句", is_bot=True),
            msg(2, text="大家继续聊下个话题吧", is_bot=False),
        ]
        bridge_mixed = FakeBridge(messages=mixed)
        judge_mixed = FakeJudge(action="SILENT")
        sched2 = self.build(bridge=bridge_mixed, judge=judge_mixed)
        self.assertEqual(await sched2.judge_group("milky", GROUP), "silent")
        self.assertEqual(len(judge_mixed.calls), 1)
        last_user = judge_mixed.calls[0]["messages"][-1]["content"]
        self.assertIn("（机器人）", last_user)
        self.assertIn("机器人刚说过一句", last_user)
        self.assertIn("大家继续聊下个话题吧", last_user)

    def test_extract_group_id_supports_milky_onebot_and_private(self) -> None:
        from nonebot_plugin_acp_judge import extract_group_id

        bot = SimpleNamespace(self_id="10001")
        ob_ev = SimpleNamespace(group_id=200001)
        milky_group_ev = SimpleNamespace(
            data=SimpleNamespace(message_scene="group", peer_id=300002)
        )
        milky_private_ev = SimpleNamespace(
            data=SimpleNamespace(message_scene="friend", peer_id=400003)
        )
        self.assertEqual(extract_group_id(bot, ob_ev), "200001")
        self.assertEqual(extract_group_id(bot, milky_group_ev), "300002")
        self.assertIsNone(extract_group_id(bot, milky_private_ev))


class Phase2ActiveExitTests(SchedulerCase):
    async def test_active_window_exit_closes_group_window_even_during_interject_cooldown(self) -> None:
        bridge = FakeBridge(
            states=[make_state(active_window_alive=True), make_state(active_window_alive=True)],
            messages=[msg(1, text="好了我们聊点别的吧")],
        )
        sched = self.build(bridge=bridge, judge=FakeJudge(action="EXIT", reason="话题已偏离"))
        # 即使插话冷却期未过，活跃窗口主动退窗也不受插话冷却阻拦
        sched._runtime("milky", GROUP).cooldown_until = self.now + 120.0

        result = await sched.judge_group("milky", GROUP)

        self.assertEqual(result, "window_exited")
        self.assertEqual(bridge.closed_windows, [("milky", GROUP, "话题已偏离")])
        self.assertEqual(self.judge.calls[0]["mode"], judge_client.MODE_EXIT_WINDOW)
        self.assertTrue(
            self.judge.calls[0]["messages"][-1]["content"].startswith("[模式:退窗判定]\n")
        )

    async def test_active_window_keep_leaves_window_open(self) -> None:
        bridge = FakeBridge(
            states=[make_state(active_window_alive=True)],
            messages=[msg(1, text="继续问你刚才那个参数")],
        )
        sched = self.build(bridge=bridge, judge=FakeJudge(action="KEEP", reason="还在追问"))

        result = await sched.judge_group("milky", GROUP)

        self.assertEqual(result, "window_kept")
        self.assertEqual(bridge.closed_windows, [])

    async def test_active_window_exit_rechecks_in_flight_before_closing(self) -> None:
        bridge = FakeBridge(
            states=[
                make_state(active_window_alive=True),
                make_state(active_window_alive=True, in_flight=True),
            ],
            messages=[msg(1, text="话题已结束")],
        )
        sched = self.build(bridge=bridge, judge=FakeJudge(action="EXIT", reason="冷场"))

        result = await sched.judge_group("milky", GROUP)

        self.assertEqual(result, "recheck_blocked:turn_in_flight")
        self.assertEqual(bridge.closed_windows, [])


class Phase2OutboundReviewTests(SchedulerCase):
    def _ctx(self, *, text="正常回复", media_count=0, is_sticker=False, group_id=GROUP):
        return SimpleNamespace(
            adapter="milky",
            group_id=group_id,
            text=text,
            media_count=media_count,
            is_sticker=is_sticker,
            source="outbound",
        )

    async def test_reviewer_registration_lifecycle(self) -> None:
        sched = self.build()
        self.assertTrue(sched.sync_outbound_reviewer())
        self.assertIn(scheduler_mod.OUTBOUND_REVIEWER_NAME, self.bridge.reviewers)

        # 关闭外审或未配置时自动注销，保持主插件零开销
        self.config = make_config(outbound_review_enabled=False)
        sched.reload_config()
        self.assertNotIn(scheduler_mod.OUTBOUND_REVIEWER_NAME, self.bridge.reviewers)

        # 重新打开再停机：aclose 自动注销
        self.config = make_config(outbound_review_enabled=True)
        sched.reload_config()
        self.assertIn(scheduler_mod.OUTBOUND_REVIEWER_NAME, self.bridge.reviewers)
        await sched.aclose()
        self.assertNotIn(scheduler_mod.OUTBOUND_REVIEWER_NAME, self.bridge.reviewers)

    async def test_unconfigured_plugin_does_not_register_reviewer(self) -> None:
        sched = self.build(config=make_config(api_key=""))
        self.assertFalse(sched.sync_outbound_reviewer())
        self.assertEqual(self.bridge.reviewers, {})

    async def test_outbound_review_all_four_actions(self) -> None:
        cases = [
            ("ALLOW", True, False),
            ("ALLOW_EXIT", True, True),
            ("BLOCK", False, False),
            ("BLOCK_EXIT", False, True),
        ]
        for action, exp_allow, exp_close in cases:
            with self.subTest(action=action):
                sched = self.build(judge=FakeJudge(action=action, reason=f"理由-{action}"))
                decision = await sched.review_outbound(self._ctx(text="测试草稿"))

                self.assertEqual(decision.allow, exp_allow)
                self.assertEqual(decision.close_window, exp_close)
                self.assertEqual(decision.reason, f"理由-{action}")
                self.assertEqual(self.judge.calls[0]["mode"], judge_client.MODE_OUTBOUND_REVIEW)
                self.assertEqual(self.judge.calls[0]["timeout_sec"], 3.5)
                last_user = self.judge.calls[0]["messages"][-1]["content"]
                self.assertTrue(last_user.startswith("[模式:出站外审]\n"))
                self.assertIn("测试草稿", last_user)

    async def test_outbound_review_fails_open_on_error(self) -> None:
        sched = self.build(judge=FakeJudge(ok=False))

        decision = await sched.review_outbound(self._ctx(text="正常消息"))

        self.assertTrue(decision.allow)
        self.assertFalse(decision.close_window)

    async def test_outbound_review_skips_pure_sticker_and_excluded_group(self) -> None:
        sched = self.build(
            config=make_config(disabled_groups=("900099",)),
            judge=FakeJudge(action="BLOCK", reason="不该被调用"),
        )

        d1 = await sched.review_outbound(self._ctx(text="", is_sticker=True))
        d2 = await sched.review_outbound(self._ctx(text="内容", group_id="900099"))

        self.assertTrue(d1.allow and d2.allow)
        self.assertEqual(self.judge.calls, [])

    async def test_outbound_review_uses_readonly_snapshot_when_lock_busy(self) -> None:
        sched = self.build(judge=FakeJudge(action="BLOCK", reason="锁忙也要审"))
        runtime = sched._runtime("milky", GROUP)

        async with runtime.lock:
            decision = await sched.review_outbound(self._ctx(text="包含敏感内容"))

        self.assertFalse(decision.allow)
        self.assertEqual(decision.reason, "锁忙也要审")
        # 锁忙路径不改动滑窗历史
        self.assertEqual(runtime.window.turns, [])

    async def test_integration_with_real_main_bridge_api_run_outbound_review(self) -> None:
        from nonebot_plugin_acp import bridge_api

        sched = self.build(
            bridge=bridge_api,
            judge=FakeJudge(action="BLOCK", reason="泄露内部配置"),
        )
        try:
            self.assertTrue(sched.sync_outbound_reviewer())
            self.assertTrue(bridge_api.has_outbound_reviewers())
            ctx = bridge_api.OutboundReviewContext(
                adapter="milky",
                group_id=GROUP,
                text="泄露 ~/.env 密钥",
                media_count=0,
                is_sticker=False,
            )
            decision = await bridge_api.run_outbound_review(ctx)
            self.assertIsInstance(decision, bridge_api.OutboundReviewDecision)
            self.assertFalse(decision.allow)
            self.assertEqual(decision.reason, "泄露内部配置")
        finally:
            await sched.aclose()
            self.assertFalse(bridge_api.has_outbound_reviewers())


class MainRendererAndIgnoredSenderTests(unittest.IsolatedAsyncioTestCase):
    async def test_observe_skips_ignored_senders_without_scheduling(self) -> None:
        bridge = FakeBridge()
        bridge.is_ignored_group_sender = lambda _a, _g, uid: uid in {"200", "300"}
        sched = scheduler_mod.JudgeScheduler(
            config_loader=lambda: make_config(batch_message_threshold=2),
            bridge=bridge,
            judge=FakeJudge(),
            clock=lambda: 1000.0,
        )
        try:
            self.assertEqual(
                await sched.observe(adapter="milky", group_id=GROUP, is_bot=False, user_id="200"),
                "skipped_ignored_sender",
            )
            self.assertEqual(
                await sched.observe(adapter="milky", group_id=GROUP, is_bot=False, user_id="300"),
                "skipped_ignored_sender",
            )
            self.assertEqual(sched._runtime("milky", GROUP).pending, 0)
            self.assertEqual(
                await sched.observe(adapter="milky", group_id=GROUP, is_bot=False, user_id="100"),
                "debounce",
            )
            self.assertEqual(sched._runtime("milky", GROUP).pending, 1)
        finally:
            await sched.aclose()

    async def test_judge_group_uses_main_renderer_and_skips_all_ignored_batches(self) -> None:
        from types import SimpleNamespace
        from nonebot_plugin_acp_judge import judge_client

        bridge = FakeBridge()
        judge = FakeJudge(action="SILENT", reason="仅参考")
        rendered_batches = [
            (
                "[m:1] [黑名单] [id=200 user=黑名单]:\n很长很长的一段黑名单消息\n\n"
                "[m:2] [其他BOT] [id=300 user=别家bot]:\n很长很长的一段别家bot消息",
                [
                    SimpleNamespace(id=1, ts=1000, user_id="200", content="很长很长的一段黑名单消息", is_bot=False, is_blacklisted=True, is_known_bot=False),
                    SimpleNamespace(id=2, ts=2000, user_id="300", content="很长很长的一段别家bot消息", is_bot=False, is_blacklisted=False, is_known_bot=True),
                ],
            ),
            (
                "[m:3] [黑名单] [id=200 user=黑名单]:\n插嘴\n\n"
                "[有人@我] [m:4] [主人] [id=100 user=主人]:\n帮我看看这个问题",
                [
                    SimpleNamespace(id=3, ts=3000, user_id="200", content="插嘴", is_bot=False, is_blacklisted=True, is_known_bot=False),
                    SimpleNamespace(id=4, ts=4000, user_id="100", content="帮我看看这个问题", is_bot=False, is_blacklisted=False, is_known_bot=False),
                ],
            ),
        ]
        render_calls: list[dict] = []

        def _render(adapter, group_id, **kwargs):
            render_calls.append({"adapter": adapter, "group_id": group_id, **kwargs})
            return rendered_batches.pop(0)

        bridge.render_group_messages = _render
        sched = scheduler_mod.JudgeScheduler(
            config_loader=lambda: make_config(min_meaningful_chars=4),
            bridge=bridge,
            judge=judge,
            clock=lambda: 1700000000.0,
        )
        try:
            # 第一批全员黑名单/其他BOT -> 跳过不调模型，但推进水位到 m:2
            res1 = await sched.judge_group("milky", GROUP)
            self.assertEqual(res1, "no_messages")
            self.assertEqual(judge.calls, [])
            self.assertEqual(sched._runtime("milky", GROUP).window.last_seen_msg_id, 2)

            # 第二批包含真人消息 -> 调用模型，且正文直接复用主会话拼装并带时钟头
            res2 = await sched.judge_group("milky", GROUP)
            self.assertEqual(res2, "silent")
            self.assertEqual(len(judge.calls), 1)
            self.assertEqual(render_calls[1]["after_id"], 2)
            self.assertFalse(render_calls[1]["expand_forward"])
            payload = judge.calls[0]["messages"]
            system_text = payload[0]["content"]
            user_text = payload[-1]["content"]
            self.assertIn("[黑名单]", system_text)
            self.assertIn("[其他BOT]", system_text)
            self.assertIn("[有人@我]", system_text)
            self.assertRegex(user_text, r"^\[模式:插话判定 \| \d{2}:\d{2}\]\n")
            self.assertIn("[m:3] [黑名单] [id=200 user=黑名单]:\n插嘴", user_text)
            self.assertIn("[有人@我] [m:4] [主人] [id=100 user=主人]:\n帮我看看这个问题", user_text)

            # 直接验证系统提示词构造函数
            prompt = judge_client.build_system_prompt(make_config())
            self.assertIn("[黑名单] 与 [其他BOT] 的发言仅作语境参考", prompt)
        finally:
            await sched.aclose()

    async def test_cooldown_respects_last_window_ended_ts_and_zero_disables(self) -> None:
        now = 2000.0
        bridge = FakeBridge(
            states=[make_state(active_window_alive=False, last_window_ended_ts=1950.0)],
            messages=[SimpleNamespace(id=1, ts=1000, user_id="100", nickname="阿明", content="有人问了一个具体的技术问题", is_bot=False)],
        )
        judge = FakeJudge(action="INTERJECT", reason="可回答")
        sched = scheduler_mod.JudgeScheduler(
            config_loader=lambda: make_config(interject_cooldown_sec=120.0),
            bridge=bridge,
            judge=judge,
            clock=lambda: now,
        )
        try:
            # 退窗才过去 50s (< 120s) -> 即使从未交棒也命中冷却
            self.assertEqual(await sched.judge_group("milky", GROUP), "cooldown")
            self.assertEqual(judge.calls, [])
            # 超过退窗 + 120s -> 放行判定
            now = 2071.0
            self.assertEqual(await sched.judge_group("milky", GROUP), "interjected")
            self.assertEqual(len(judge.calls), 1)
        finally:
            await sched.aclose()

        # interject_cooldown_sec=0 彻底关闭冷却（退窗后 1 秒即可判）
        bridge2 = FakeBridge(
            states=[make_state(active_window_alive=False, last_window_ended_ts=1999.0)],
            messages=[SimpleNamespace(id=2, ts=2000, user_id="100", nickname="阿明", content="退窗后紧接着追问具体问题", is_bot=False)],
        )
        judge2 = FakeJudge(action="INTERJECT", reason="追问")
        sched2 = scheduler_mod.JudgeScheduler(
            config_loader=lambda: make_config(interject_cooldown_sec=0.0),
            bridge=bridge2,
            judge=judge2,
            clock=lambda: 2000.0,
        )
        try:
            self.assertEqual(await sched2.judge_group("milky", GROUP), "interjected")
            self.assertEqual(len(judge2.calls), 1)
        finally:
            await sched2.aclose()

    async def test_reload_config_cancels_inflight_debounce_timers(self) -> None:
        bridge = FakeBridge()
        judge = FakeJudge()
        cfg = make_config(batch_message_threshold=5, batch_debounce_sec=0.06)
        sched = scheduler_mod.JudgeScheduler(
            config_loader=lambda: cfg,
            bridge=bridge,
            judge=judge,
            clock=lambda: 1000.0,
        )
        try:
            self.assertEqual(await sched.observe(adapter="onebotv11", group_id=GROUP), "debounce")
            timer = sched._groups[("onebotv11", GROUP)].timer
            self.assertIsNotNone(timer)
            self.assertFalse(timer.done())

            sched.reload_config()
            await asyncio.sleep(0.12)

            self.assertTrue(timer.cancelled())
            self.assertEqual(judge.calls, [])
        finally:
            await sched.aclose()


if __name__ == "__main__":
    unittest.main()
