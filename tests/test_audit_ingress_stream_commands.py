"""Domain B 审计修复回归测试：防抖、静默控制、流式切分、/clear、多域审批与熔断加固。"""

from __future__ import annotations

import asyncio
from collections import deque
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from tests import _bootstrap  # noqa: F401
from tests import test_acp_terminal_delivery as e2

from nonebot_plugin_alconna import Target
from nonebot_plugin_acp import mcp as _mcp
from nonebot_plugin_acp.core import approvals, control_intent, delivery_plan, fault_breaker as fb, task_notes
from nonebot_plugin_acp.core.acp import host as host_module
from nonebot_plugin_acp.core.active_session import ActiveSessionManager, AnchorRecord, Participant
from nonebot_plugin_acp.core.bot_registry import BotRegistry
from nonebot_plugin_acp.core.chat_config import ChatConfig
from nonebot_plugin_acp.core.chat_result import ChatResult
from nonebot_plugin_acp.core.delivery_ledger import DeliveryLedger
from nonebot_plugin_acp.core.inflight import InflightRegistry, PendingRoute, make_inflight_key
from nonebot_plugin_acp.core.message_buffer import BufferedMessage, MessageBuffer
from nonebot_plugin_acp.core.message_origin import MessageOrigin
from nonebot_plugin_acp.core.reply_sections import SectionStreamSplitter, split_text_units
from nonebot_plugin_acp.core.session import SessionManager
from nonebot_plugin_acp.core.storage.image_cache import ImageCache
from nonebot_plugin_acp.core.storage.image_fetcher import ImageFetcher
from nonebot_plugin_acp.core.storage.message_store import MessageStore
from nonebot_plugin_acp.core.storage.session_key_store import SessionKeyStore
from nonebot_plugin_acp.handlers import commands, message, message_relay as relay, message_turns as turns, notices
from nonebot_plugin_acp.tasks import proactive_activation as patrol


def _msg(
    content: str,
    *,
    user_id: str = "u1",
    nickname: str = "Alice",
    group_id: str | None = "g1",
    msg_id: int | None = 1,
    ts: int = 1000,
    image_urls: list[str] | None = None,
    sticker_urls: list[str] | None = None,
    delivery_generation: int | None = 0,
) -> BufferedMessage:
    return BufferedMessage(
        id=msg_id,
        ts=ts,
        adapter="milky",
        group_id=group_id,
        user_id=user_id,
        nickname=nickname,
        content=content,
        origin=MessageOrigin.human(),
        image_urls=list(image_urls or []),
        sticker_urls=list(sticker_urls or []),
        reply_to_ts=None,
        is_bot=False,
        delivery_generation=delivery_generation,
    )


def _host_cfg(cwd: str, *, mcp_enabled: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        agent_acp_backend="standard",
        agent_acp_url="ws://127.0.0.1:9999/acp",
        agent_acp_cwd=cwd,
        agent_api_timeout=30.0,
        agent_acp_bearer=SimpleNamespace(get_secret_value=lambda: ""),
        agent_acp_env={},
        agent_acp_argv=[],
        agent_acp_model="",
        agent_acp_elicitation_form=False,
        agent_mcp_enabled=mcp_enabled,
        agent_mcp_host="127.0.0.1",
        agent_mcp_port=8643,
        compat_mode="off",
        compat_include=[],
    )


class DebounceRegressionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        message._debounce_states.clear()
        self.addCleanup(message._debounce_states.clear)

    def test_cross_user_merge_preserves_media_and_direct_commission_ownership(self) -> None:
        key = ("qqtpc", "group:g1")
        frag_a = _msg("帮我查一下这张图", user_id="uA", nickname="Alice", msg_id=10, image_urls=["https://img/1.png"])
        frag_b = _msg("我也顺便看看", user_id="uB", nickname="Bob", msg_id=11, image_urls=["https://img/1.png", "https://img/2.png"], sticker_urls=["https://stk/1.gif"])

        st, is_new = message._debounce_arrive(
            key,
            {
                "user_id": "uA",
                "nickname": "Alice",
                "is_direct": True,
                "addressed_to_bot": True,
                "msg_text": "帮我查一下这张图",
                "replied_msg_id": "p-10",
                "trigger_db_id": 10,
                "ephemeral": False,
                "image_urls": ["https://img/1.png"],
                "sticker_urls": ["https://stk/0.gif"],
                "fragments": [frag_a],
                "now_ms": 1000,
            },
            debounce_sec=3.0,
            max_wait_sec=9.0,
            now_mono=100.0,
            replaceable=True,
            fixed_window_sec=3.0,
            fire_on_cross_human=True,
        )
        self.assertTrue(is_new)

        st2, is_new2 = message._debounce_arrive(
            key,
            {
                "user_id": "uB",
                "nickname": "Bob",
                "is_direct": False,
                "addressed_to_bot": False,
                "msg_text": "我也顺便看看",
                "replied_msg_id": None,
                "trigger_db_id": 11,
                "ephemeral": True,
                "image_urls": ["https://img/1.png", "https://img/2.png"],
                "sticker_urls": ["https://stk/1.gif"],
                "fragments": [frag_b],
                "now_ms": 2000,
            },
            debounce_sec=3.0,
            max_wait_sec=9.0,
            now_mono=101.0,
            replaceable=True,
            fixed_window_sec=3.0,
            fire_on_cross_human=True,
        )
        self.assertFalse(is_new2)
        self.assertIs(st2, st)
        # 保留先到直说委托的触发归属
        self.assertEqual(st.payload["user_id"], "uA")
        self.assertEqual(st.payload["nickname"], "Alice")
        self.assertTrue(st.payload["is_direct"])
        self.assertTrue(st.payload["addressed_to_bot"])
        self.assertEqual(st.payload["msg_text"], "帮我查一下这张图")
        self.assertEqual(st.payload["replied_msg_id"], "p-10")
        self.assertEqual(st.payload["trigger_db_id"], 10)
        self.assertFalse(st.payload["ephemeral"])
        # 碎片与媒体保序合并去重
        self.assertEqual([f.user_id for f in st.payload["fragments"]], ["uA", "uB"])
        self.assertEqual(st.payload["image_urls"], ["https://img/1.png", "https://img/2.png"])
        self.assertEqual(st.payload["sticker_urls"], ["https://stk/0.gif", "https://stk/1.gif"])

    def test_cross_user_non_direct_replacement_still_merges_media(self) -> None:
        key = ("qqtpc", "group:g2")
        frag_a = _msg("图A", user_id="uA", msg_id=1, image_urls=["https://img/a.png"])
        frag_b = _msg("图B", user_id="uB", msg_id=2, image_urls=["https://img/b.png"])
        message._debounce_arrive(
            key,
            {
                "user_id": "uA", "is_direct": False, "addressed_to_bot": False,
                "image_urls": ["https://img/a.png"], "sticker_urls": ["https://stk/a.gif"],
                "fragments": [frag_a], "now_ms": 1000,
            },
            debounce_sec=3.0, max_wait_sec=9.0, now_mono=100.0,
            replaceable=True, fixed_window_sec=3.0, fire_on_cross_human=True,
        )
        st, _ = message._debounce_arrive(
            key,
            {
                "user_id": "uB", "is_direct": False, "addressed_to_bot": False,
                "image_urls": ["https://img/b.png", "https://img/a.png"], "sticker_urls": [],
                "fragments": [frag_b], "now_ms": 2000,
            },
            debounce_sec=3.0, max_wait_sec=9.0, now_mono=101.0,
            replaceable=True, fixed_window_sec=3.0, fire_on_cross_human=True,
        )
        self.assertEqual(st.payload["user_id"], "uB")
        self.assertEqual(st.payload["image_urls"], ["https://img/a.png", "https://img/b.png"])
        self.assertEqual(st.payload["sticker_urls"], ["https://stk/a.gif"])

    async def test_debounce_finally_does_not_delete_newer_active_state(self) -> None:
        from nonebot.matcher import Matcher
        from nonebot_plugin_alconna import UniMessage

        cfg = ChatConfig(reply_debounce_sec=1.0)
        target = SimpleNamespace(id="u1", private=True)
        bot = SimpleNamespace(self_id="SELF")
        key = make_inflight_key("onebotv11", True, "u1", None)
        clock = SimpleNamespace(now=100.0)
        clock.time = lambda: clock.now
        newer_state = message._DebounceState(102.0, 105.0, {"user_id": "u1", "msg_text": "newer"})

        async def fake_sleep(duration: float) -> None:
            clock.now += duration

        async def fake_dispatch(**_payload) -> None:
            # 模拟上一发刚进 dispatch 后，同一会话的新消息打开了新的防抖状态。
            message._debounce_states[key] = newer_state

        event = SimpleNamespace(
            message=UniMessage("first"),
            get_user_id=lambda: "u1",
            is_tome=lambda: True,
        )
        with (
            patch.object(message, "asyncio", SimpleNamespace(get_running_loop=lambda: clock, sleep=fake_sleep)),
            patch.object(message, "load_chat_config", return_value=cfg),
            patch.object(message.alconna, "get_target", return_value=target),
            patch.object(UniMessage, "generate_without_reply", return_value=event.message),
            patch.object(message, "get_adapter_name", return_value="onebotv11"),
            patch.object(message, "check_isolation", return_value=True),
            patch.object(message, "_now_ms", return_value=100_000),
            patch.object(message, "_dispatch_chat", side_effect=fake_dispatch),
            patch.object(message._mcp, "message_buffer", object()),
            patch.object(message._mcp, "active_sessions", ActiveSessionManager()),
            patch.object(message.user_lists, "is_known_bot", return_value=False),
            patch.object(message.user_lists, "is_blacklisted", return_value=False),
            patch.object(message.session_manager, "get_delivery_generation", return_value=0),
        ):
            await message.handle_message(bot, event, Matcher)

        self.assertIs(message._debounce_states.get(key), newer_state)


class SilentControlAndStreamHostTests(e2._ReactiveHarness):
    def setUp(self) -> None:
        super().setUp()
        from nonebot_plugin_acp.core import chat_config as _cc
        self.enterContext(patch.object(_cc, "output_mode", return_value="section"))

    async def test_host_binds_silent_controls_and_reactive_executes_exit_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = DeliveryLedger(Path(tmp) / "ledger.db")
            self.addCleanup(ledger.close)
            host = host_module.ProductionHost(_host_cfg(tmp, mcp_enabled=True))
            fake_wire = SimpleNamespace(
                supports_images=False,
                supports_system_prompt=True,
                supports_tool_receipts=True,
                supports_turn_context=False,
                plain_content=False,
            )
            host.candidate._connection = AsyncMock(return_value=fake_wire)

            async def fake_candidate_chat(**kwargs):
                on_tool = kwargs["on_tool"]
                on_completed = kwargs["on_completed"]
                fg = SimpleNamespace(text_messages=lambda: ["§\n§"])
                on_tool("sid-1", fg, {
                    "toolCallId": "tc-1",
                    "name": "submit_control",
                    "status": "in_progress",
                })
                on_tool("sid-1", fg, {
                    "toolCallId": "tc-1",
                    "name": "submit_control",
                    "status": "completed",
                    "rawOutput": {
                        "ok": True,
                        "registered": True,
                        "scope": "group",
                        "target_id": "g1",
                        "domain": "qqtpc",
                        "error": None,
                        "fields": ["release_anchor", "should_exit_active"],
                        "control": {"release_anchor": "u1", "should_exit_active": True},
                    },
                })
                on_completed("sid-1", "end_turn", None, fg)
                return "§\n§", []

            host.candidate.chat = AsyncMock(side_effect=fake_candidate_chat)
            res = await host.chat(
                tracker=ledger,
                session_key="qqtpc+group+g1",
                content="hi",
                prompt_blocks=[{"type": "text", "text": "sys"}],
                scope={
                    "adapter": "onebotv11",
                    "is_private": False,
                    "user_id": "u1",
                    "group_id": "g1",
                    "bot_self_id": "999",
                    "delivery_generation": 0,
                    "source_event_id": "m:1",
                    "expect_structured": True,
                },
                approval_callback=None,
                activity_callback=None,
            )
            self.assertFalse(res.parse_failed)
            self.assertEqual(len(res.terminal_decisions or []), 1)
            self.assertFalse(res.terminal_decisions[0]["should_reply"])
            self.assertEqual(delivery_plan.units_from_decisions(res.terminal_decisions), [])
            self.assertTrue(control_intent.control_value(res.terminal_decisions[0], "should_exit_active"))
            self.assertEqual(control_intent.control_value(res.terminal_decisions[0], "release_anchor"), "u1")

            # 下游 _run_reactive_turn 消费该静默控制：零发送、先松锚再退窗。
            now = int(time.time() * 1000)
            manager = ActiveSessionManager()
            session = manager.trigger("onebotv11", "g1", "u1", now_ms=now)
            manager.pin_anchor(
                session,
                AnchorRecord(
                    participants=[Participant(user_id="u1", nickname="u1", joined_ts=now)],
                    text="旧任务", ts=now, m_id=1,
                ),
                master_ids=set(), max_age_ms=3600_000, now_ms=now,
            )
            released_calls: list[str] = []
            orig_release = manager.release_anchor

            def spy_release(adapter, gid, who):
                released_calls.append(who)
                return orig_release(adapter, gid, who)

            manager.release_anchor = spy_release
            res_for_turn = ChatResult(
                raw_text=res.raw_text,
                terminal_decisions=list(res.terminal_decisions or []),
                structured=res.structured,
                run_id="run-e2-h",
            )
            calls = await self._run(res_for_turn, tracker=self._tracker(), sessions=manager, now_ms=now)
            self.assertEqual(calls["send"], [])
            self.assertEqual(calls["settle"], [("silent", "empty_output")])
            self.assertEqual(released_calls, ["u1"])
            self.assertIsNone(manager.get("onebotv11", "g1"))

    def test_splitter_flush_tail_empty_envelope_and_reset_segment_unclosed(self) -> None:
        # 1. 空信封 §\n§ 无尾换行，经 flush_tail 消费后必须补换行，下一段 § 不能粘成 §§。
        emitted: list[str] = []
        splitter = SectionStreamSplitter(lambda u: emitted.append(u["body"]))
        self.assertEqual(splitter.feed("§\n§"), [])
        self.assertEqual(splitter.flush_tail(), [])
        self.assertTrue(splitter.tail_flushed)
        self.assertEqual(splitter.feed("§\n你好\n§"), [])
        splitter.finalize()
        self.assertEqual(emitted, ["你好"])
        self.assertEqual(split_text_units(splitter.canonical_text), emitted)

        # 2. reset_segment 含未闭合半截文本，后续新段绝不与旧开口 § 错配。
        emitted2: list[str] = []
        splitter2 = SectionStreamSplitter(lambda u: emitted2.append(u["body"]))
        splitter2.feed("§\n第一句\n§\n§\n半截未闭合")
        splitter2.reset_segment()
        splitter2.feed("§\n第二句\n§")
        splitter2.finalize()
        self.assertEqual(emitted2, ["第一句", "第二句"])
        self.assertEqual(split_text_units(splitter2.canonical_text), emitted2)

    async def test_host_on_stream_unit_preserves_control_on_disable_and_populates_reply_to_on_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = DeliveryLedger(Path(tmp) / "ledger.db")
            self.addCleanup(ledger.close)
            host = host_module.ProductionHost(_host_cfg(tmp, mcp_enabled=True))
            fake_wire = SimpleNamespace(
                supports_images=False,
                supports_system_prompt=True,
                supports_tool_receipts=True,
                supports_turn_context=False,
                plain_content=False,
            )
            host.candidate._connection = AsyncMock(return_value=fake_wire)

            # 场景 A：第 0 份流式 prepare 抛错关闭流式，控制必须保留给终态交付，第 1 份控制也不丢失。
            async def fake_chat_disable(**kwargs):
                on_tool = kwargs["on_tool"]
                on_unit = kwargs["on_unit"]
                on_completed = kwargs["on_completed"]
                texts: list[str] = []
                fg = SimpleNamespace(text_messages=lambda: list(texts))
                # 在正文输出前先登记两份控制（FIFO 对应接下来的甲、乙）
                for idx, ref in enumerate(("m:10", "m:20")):
                    on_tool("sid-a", fg, {"toolCallId": f"c{idx}", "name": "submit_control", "status": "in_progress"})
                    on_tool("sid-a", fg, {
                        "toolCallId": f"c{idx}", "name": "submit_control", "status": "completed",
                        "rawOutput": {
                            "ok": True, "registered": True, "scope": "private", "target_id": "u1",
                            "domain": "qqtpc", "error": None,
                            "fields": ["reply_to"], "control": {"reply_to": ref},
                        },
                    })
                texts.append("§\n甲\n§")
                on_unit({"body": "甲", "should_reply": True})
                texts.append("§\n乙\n§")
                on_unit({"body": "乙", "should_reply": True})
                on_completed("sid-a", "end_turn", None, fg)
                return "§\n甲\n§\n§\n乙\n§", []

            async def stream_cb_fail(_decision, _run_id):
                pass

            def bad_prepare(_decision, _run_id):
                raise RuntimeError("ledger write failed")

            stream_cb_fail.prepare = bad_prepare
            stream_cb_fail.interval_sec = 0.0
            host.candidate.chat = AsyncMock(side_effect=fake_chat_disable)

            res_a = await host.chat(
                tracker=ledger,
                session_key="qqtpc+private+u1",
                content="hi",
                prompt_blocks=[{"type": "text", "text": "sys"}],
                scope={
                    "adapter": "milky", "is_private": True, "user_id": "u1", "group_id": None,
                    "bot_self_id": "999", "delivery_generation": 0, "source_event_id": None,
                    "expect_structured": True,
                },
                approval_callback=None,
                activity_callback=None,
                stream_callback=stream_cb_fail,
            )
            self.assertFalse(res_a.parse_failed)
            self.assertEqual([d["reply_to"] for d in res_a.terminal_decisions], ["m:10", "m:20"])

            # 场景 B：before_control 复用分支必须在 stream_queue.put 前补齐 decision["reply_to"]。
            prepared_reply_to: list[str] = []

            async def fake_chat_reuse(**kwargs):
                on_tool = kwargs["on_tool"]
                on_unit = kwargs["on_unit"]
                on_completed = kwargs["on_completed"]
                texts: list[str] = []
                fg = SimpleNamespace(text_messages=lambda: list(texts))
                # 先登记控制 m:77 给第 0 份
                on_tool("sid-b", fg, {"toolCallId": "c0", "name": "submit_control", "status": "in_progress"})
                on_tool("sid-b", fg, {
                    "toolCallId": "c0", "name": "submit_control", "status": "completed",
                    "rawOutput": {
                        "ok": True, "registered": True, "scope": "private", "target_id": "u1",
                        "domain": "qqtpc", "error": None,
                        "fields": ["reply_to"], "control": {"reply_to": "m:77"},
                    },
                })
                # 第 0 份正文已进 foreground，但在 on_unit 回调前先完成了第二次 submit_control(m:88)，
                # 触发 _accept_control_receipt 将第 0 份装入 before_control[0]（尚未写 decision['reply_to']）。
                texts.append("§\n先到正文\n§")
                on_tool("sid-b", fg, {"toolCallId": "c1", "name": "submit_control", "status": "in_progress"})
                on_tool("sid-b", fg, {
                    "toolCallId": "c1", "name": "submit_control", "status": "completed",
                    "rawOutput": {
                        "ok": True, "registered": True, "scope": "private", "target_id": "u1",
                        "domain": "qqtpc", "error": None,
                        "fields": ["reply_to"], "control": {"reply_to": "m:88"},
                    },
                })
                on_unit({"body": "先到正文", "should_reply": True})
                texts.append("§\n第二正文\n§")
                on_unit({"body": "第二正文", "should_reply": True})
                on_completed("sid-b", "end_turn", None, fg)
                return "§\n先到正文\n§\n§\n第二正文\n§", []

            async def stream_cb_ok(_decision, _run_id):
                pass

            def record_prepare(decision, _run_id):
                prepared_reply_to.append(str(decision.get("reply_to") or ""))

            stream_cb_ok.prepare = record_prepare
            stream_cb_ok.interval_sec = 0.0
            host.candidate.chat = AsyncMock(side_effect=fake_chat_reuse)
            res_b = await host.chat(
                tracker=ledger,
                session_key="qqtpc+private+u1",
                content="hi",
                prompt_blocks=[{"type": "text", "text": "sys"}],
                scope={
                    "adapter": "milky", "is_private": True, "user_id": "u1", "group_id": None,
                    "bot_self_id": "999", "delivery_generation": 0, "source_event_id": None,
                    "expect_structured": True,
                },
                approval_callback=None,
                activity_callback=None,
                stream_callback=stream_cb_ok,
            )
            self.assertFalse(res_b.parse_failed)
            self.assertEqual(prepared_reply_to, ["m:77", "m:88"])

    async def test_host_failure_returns_attach_streamed_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = DeliveryLedger(Path(tmp) / "ledger.db")
            self.addCleanup(ledger.close)
            host = host_module.ProductionHost(_host_cfg(tmp, mcp_enabled=True))
            fake_wire = SimpleNamespace(
                supports_images=False,
                supports_system_prompt=True,
                supports_tool_receipts=True,
                supports_turn_context=False,
                plain_content=False,
            )
            host.candidate._connection = AsyncMock(return_value=fake_wire)

            async def stream_cb(_decision, _run_id):
                pass

            stream_cb.interval_sec = 0.0

            # 1) acp_binary_output_unsupported
            async def fake_binary(**kwargs):
                kwargs["on_unit"]({"body": "已先流出一句", "should_reply": True})
                return "§\n已先流出一句\n§", ["data:image/png;base64,AAAA"]

            host.candidate.chat = AsyncMock(side_effect=fake_binary)
            res1 = await host.chat(
                tracker=ledger, session_key="s-bin", content="hi",
                prompt_blocks=[{"type": "text", "text": "sys"}],
                scope={
                    "adapter": "milky", "is_private": True, "user_id": "u1", "group_id": None,
                    "bot_self_id": "999", "delivery_generation": 0, "source_event_id": None,
                    "expect_structured": True,
                },
                approval_callback=None, activity_callback=None, stream_callback=stream_cb,
            )
            self.assertTrue(res1.parse_failed)
            self.assertEqual(res1.parse_failed_reason, "acp_binary_output_unsupported")
            self.assertEqual([d["body"] for d in (res1.streamed_decisions or [])], ["已先流出一句"])
            self.assertIsNotNone(res1.run_id)

            # 2) acp_control_boundary_changed
            async def fake_changed(**kwargs):
                kwargs["on_unit"]({"body": "旧前缀", "should_reply": True})
                return "§\n完全不同的终态\n§", []

            host.candidate.chat = AsyncMock(side_effect=fake_changed)
            res2 = await host.chat(
                tracker=ledger, session_key="s-chg", content="hi",
                prompt_blocks=[{"type": "text", "text": "sys"}],
                scope={
                    "adapter": "milky", "is_private": True, "user_id": "u1", "group_id": None,
                    "bot_self_id": "999", "delivery_generation": 0, "source_event_id": None,
                    "expect_structured": True,
                },
                approval_callback=None, activity_callback=None, stream_callback=stream_cb,
            )
            self.assertTrue(res2.parse_failed)
            self.assertEqual(res2.parse_failed_reason, "acp_control_boundary_changed")
            self.assertEqual([d["body"] for d in (res2.streamed_decisions or [])], ["旧前缀"])
            self.assertIsNotNone(res2.run_id)


class ClearAndApprovalCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        message._debounce_states.clear()
        commands._clear_in_progress.clear()
        self.addCleanup(message._debounce_states.clear)
        self.addCleanup(commands._clear_in_progress.clear)

    async def test_clear_concurrent_guard_early_cancel_anchor_notes_and_debounce_promotion(self) -> None:
        inflight = InflightRegistry()
        manager = SessionManager()
        active = ActiveSessionManager()
        now = int(time.time() * 1000)
        sess = active.trigger("milky", "g1", "u1", now_ms=now)
        active.pin_anchor(
            sess,
            AnchorRecord(
                participants=[Participant(user_id="u1", nickname="Alice", joined_ts=now)],
                text="旧任务", ts=now, m_id=10,
            ),
            master_ids=set(), max_age_ms=3600_000, now_ms=now,
        )
        key = make_inflight_key("milky", False, "u1", "g1")
        task_notes.push_plugin_note(key, "test-kind", "旧便签", cooldown_sec=0)

        # 清场前在窗防抖消息（应被淘汰），清场期间到达的防抖消息（应随新代提升）。
        pre_frag = _msg("旧防抖消息", group_id="g1", delivery_generation=0)
        pre_st = message._DebounceState(10.0, 13.0, {"delivery_generation": 0, "fragments": [pre_frag]})
        message._debounce_states[key] = pre_st

        flush_started = asyncio.Event()
        flush_release = asyncio.Event()
        events_order: list[str] = []

        async def fake_cancel(session_key: str) -> bool:
            events_order.append(f"cancel:{session_key}")
            return True

        async def fake_flush(**_kw) -> bool:
            events_order.append("flush_start")
            flush_started.set()
            await flush_release.wait()
            events_order.append("flush_end")
            return True

        clear_acp = AsyncMock(return_value=True)
        sent_replies: list[str] = []

        async def fake_send(self_msg, **_kw):
            sent_replies.append(str(self_msg))

        target = Target("g1", private=False)
        bot = SimpleNamespace(self_id="999")
        ev1 = SimpleNamespace(get_user_id=lambda: "u1", message_id=50)
        ev2 = SimpleNamespace(get_user_id=lambda: "u1", message_id=51)
        mcp_stub = SimpleNamespace(inflight=inflight, active_sessions=active, message_store=None)

        with (
            patch.object(commands, "_mcp", mcp_stub),
            patch.object(commands, "session_manager", manager),
            patch.object(commands, "acp_client", SimpleNamespace(cancel_acp=AsyncMock(side_effect=fake_cancel), clear_acp_session=clear_acp)),
            patch.object(commands.alconna, "get_target", return_value=target),
            patch.object(commands, "check_isolation", return_value=True),
            patch.object(commands, "get_adapter_name", return_value="milky"),
            patch.object(commands, "_is_admin", return_value=True),
            patch.object(commands.alconna.UniMessage, "send", fake_send),
            patch.object(turns, "flush_scope_memory", side_effect=fake_flush),
            patch("nonebot_plugin_acp.handlers.message_perception._claim_event_db_id", return_value=50),
        ):
            t1 = asyncio.create_task(commands.handle_clear(bot, ev1, None))
            await asyncio.wait_for(flush_started.wait(), 2.0)

            # 1) flush 之前已立即取消前台回合、清锚、清便签、淘汰旧防抖。
            self.assertEqual(events_order[0].split(":")[0], "cancel")
            self.assertEqual(events_order[1], "flush_start")
            self.assertEqual(active.pinned_commissioners("milky", "g1"), set())
            self.assertEqual(task_notes.pop_plugin_notes(key), [])
            self.assertTrue(pre_st.retired)
            self.assertNotIn(key, message._debounce_states)

            # 2) 维护闸期间进入防抖的新消息（初始读到旧世代 0）。
            during_frag = _msg("清场后防抖新消息", group_id="g1", delivery_generation=0)
            during_st = message._DebounceState(12.0, 15.0, {"delivery_generation": 0, "fragments": [during_frag]})
            message._debounce_states[key] = during_st

            # 3) 并发第二发 /clear 被守卫拦截，不得重复旋转世代。
            await commands.handle_clear(bot, ev2, None)
            self.assertTrue(any("正在重置中" in s for s in sent_replies))

            flush_release.set()
            await asyncio.wait_for(t1, 2.0)

        # 世代只旋转一次（0 -> 1），且清场后防抖消息已提升至世代 1，不会撞 StaleGenerationError。
        self.assertEqual(manager.get_delivery_generation("milky", False, "u1", "g1"), 1)
        self.assertEqual(during_st.payload["delivery_generation"], 1)
        self.assertEqual(during_frag.delivery_generation, 1)
        # 提前已取消，clear_acp_session 不重复发送 cancel。
        clear_acp.assert_awaited_once()
        self.assertFalse(clear_acp.await_args.kwargs["cancel"])

    async def test_allow_and_deny_all_refuse_multi_scope_pending_entries(self) -> None:
        t1 = "acp-" + "1" * 32
        t2 = "acp-" + "2" * 32
        sent: list[str] = []

        async def fake_send(self_msg, **_kw):
            sent.append(str(self_msg))

        respond = AsyncMock(return_value=(True, "session"))
        target = Target("100001", private=True)
        with (
            patch.object(approvals, "_pending", {}),
            patch.object(commands.alconna, "get_target", return_value=target),
            patch.object(commands, "check_isolation", return_value=True),
            patch.object(commands, "_is_admin", return_value=True),
            patch.object(commands.acp_client, "respond_approval", respond),
            patch.object(commands.alconna.UniMessage, "send", fake_send),
        ):
            e1 = approvals.add_pending(
                run_id=t1, request_id=t1, adapter="milky", scope_desc="群 200001",
                is_private=False, group_id="200001",
                command="ls", choices=["once", "session", "deny", "deny_all"],
            )
            e2_entry = approvals.add_pending(
                run_id=t2, request_id=t2, adapter="milky", scope_desc="群 200002",
                is_private=False, group_id="200002",
                command="pwd", choices=["once", "session", "deny", "deny_all"],
            )
            for verb, handler in (("allow", commands.handle_allow), ("deny", commands.handle_deny)):
                sent.clear()
                ev = SimpleNamespace(
                    get_user_id=lambda: "100001",
                    get_plaintext=lambda v=verb: f"{commands._display_cmd(v)} all",
                )
                await handler(SimpleNamespace(), ev, None)
                respond.assert_not_awaited()
                self.assertEqual(approvals.pending_count(), 2)
                self.assertEqual(len(sent), 1)
                self.assertIn(f"#{e1.approval_id}", sent[0])
                self.assertIn("群 200001", sent[0])
                self.assertIn(f"#{e2_entry.approval_id}", sent[0])
                self.assertIn("群 200002", sent[0])


class FaultBreakerAndMiscHardeningTests(e2._ReactiveHarness):
    def setUp(self) -> None:
        fb.group_fault_breaker.reset()
        self.addCleanup(fb.group_fault_breaker.reset)

    def test_fault_classifier_ignores_context_overflow_and_bare_enoent(self) -> None:
        self.assertFalse(fb.is_circuit_breaking_fault(None, "context_length_exceeded: too many tokens"))
        self.assertFalse(fb.is_circuit_breaking_fault(None, "open /tmp/missing.txt: no such file or directory"))
        self.assertTrue(fb.is_circuit_breaking_fault(None, "starting worker: fork/exec /tmp/agy: no such file or directory"))
        self.assertTrue(fb.is_circuit_breaking_fault(None, "无法启动 /usr/local/bin/agy"))
        self.assertTrue(fb.is_circuit_breaking_fault(None, "cannot start backend worker"))

    async def test_reactive_and_silent_passive_success_reset_opaque_fail_count(self) -> None:
        # 1) reactive 成功回合重置 _opaque_fail_count
        self.assertFalse(fb.group_fault_breaker.record_opaque_failure(now=100.0))
        self.assertEqual(fb.group_fault_breaker._opaque_fail_count, 1)
        res = ChatResult(raw_text="§\n§", structured={"should_reply": False})
        res.terminal_decisions = []
        res.run_id = "run-silent-r"
        await self._run(res, tracker=self._tracker())
        self.assertEqual(fb.group_fault_breaker._opaque_fail_count, 0)

        # 2) silent passive 回合也重置 _opaque_fail_count
        self.assertFalse(fb.group_fault_breaker.record_opaque_failure(now=101.0))
        self.assertEqual(fb.group_fault_breaker._opaque_fail_count, 1)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = DeliveryLedger(Path(tmp) / "ledger.db")
            self.addCleanup(ledger.close)
            passive_res = ChatResult(raw_text="§\n§", structured={"should_reply": False})
            passive_res.terminal_decisions = []
            passive_res.run_id = "run-silent-p"
            ledger.register_intent(
                delivery_id="run-silent-p", idempotency_key="idem-p",
                scope_key="qqtpc:private:u1", session_key="sess-p",
                delivery_generation=0, source_event_id=None, transport="standard",
            )
            row = _msg("hi", group_id=None, msg_id=1)
            with (
                patch.object(_mcp, "delivery_ledger", ledger),
                patch.object(_mcp, "message_buffer", None),
                patch.object(turns, "_recall_memory", AsyncMock(return_value="")),
                patch.object(turns.acp_client, "chat", AsyncMock(return_value=passive_res)),
            ):
                await turns._run_passive_turn(
                    bot=SimpleNamespace(self_id="999"),
                    target=Target("u1", private=True),
                    adapter_name="milky",
                    user_id="u1",
                    group_id=None,
                    text="hi",
                    image_urls=[],
                    is_private=True,
                    now_ms=1000,
                    current_buffered=row,
                    current_rows=[row],
                )
        self.assertEqual(fb.group_fault_breaker._opaque_fail_count, 0)

    async def test_image_fetcher_enables_follow_redirects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MessageStore(root / "msg.db")
            self.addCleanup(store.close)
            cache = ImageCache(root / "cache", quota_bytes=1024 * 1024)
            fetcher = ImageFetcher(store=store, cache=cache)
            await fetcher.start()
            try:
                self.assertIsNotNone(fetcher._client)
                self.assertTrue(fetcher._client.follow_redirects)
            finally:
                await fetcher.stop()

    async def test_notices_skips_blacklisted_group_poke(self) -> None:
        from nonebot_plugin_acp.core import qqtpc_api

        poke = qqtpc_api.PokeNotice(user_id="bad_user", group_id="g1")
        route_mock = AsyncMock()
        with (
            patch.object(qqtpc_api, "decode_notice", return_value=poke),
            patch.object(notices, "_is_blacklisted", return_value=True),
            patch.object(notices, "route_synthesized_input", route_mock),
        ):
            await notices.dispatch(SimpleNamespace(self_id="999"), SimpleNamespace())
        route_mock.assert_not_awaited()

    async def test_steer_followup_keeps_colon_lines_and_settles_sticker_remnants(self) -> None:
        inflight = InflightRegistry()
        key = make_inflight_key("milky", False, "u1", "g1")
        bot = SimpleNamespace(self_id="999")
        target = Target("g1", private=False)
        route = PendingRoute(bot=bot, target=target, mode="reactive")

        live = _msg("主任务", msg_id=1, ts=1000)
        self.assertEqual(
            inflight.try_enter(key, live, is_direct=True, original_msg_id="p1", now_ms=1000, commission=True, route=route),
            "entered",
        )
        colon_row = _msg("帮我看看下面这条：", user_id="u2", nickname="Bob", msg_id=2, ts=1010)
        sticker_row = _msg("[表情包]", user_id="u2", nickname="Bob", msg_id=3, ts=1011, sticker_urls=["https://stk/1.gif"])
        self.assertEqual(
            inflight.try_enter(
                key, colon_row, is_direct=False, original_msg_id="p2", now_ms=1010,
                commission=False, fragments=[colon_row, sticker_row], route=route,
            ),
            "queued",
        )
        steered_texts: list[str] = []

        async def fake_steer(_sk: str, content: str) -> bool:
            steered_texts.append(content)
            return True

        with (
            patch.object(_mcp, "inflight", inflight),
            patch.object(relay.acp_client, "steer_acp", side_effect=fake_steer),
        ):
            ok = await relay._try_steer_followup(key, "milky", "u2", "g1")
        self.assertTrue(ok)
        self.assertEqual(len(steered_texts), 1)
        self.assertIn("帮我看看下面这条：", steered_texts[0])
        # 仅剩已跳过纯表情包碎片时，条目必须干净摘槽，不再触发无意义接力。
        self.assertIsNone(inflight.peek_followup(key))

    async def test_aggregate_window_cancellation_releases_inflight_slot(self) -> None:
        inflight = InflightRegistry()
        key = make_inflight_key("milky", True, "u1", None)
        bot = SimpleNamespace(self_id="999")
        target = Target("u1", private=True)
        route = PendingRoute(bot=bot, target=target, mode="passive")
        first = _msg("first", group_id=None, msg_id=1, ts=1000)
        second = _msg("second", group_id=None, msg_id=2, ts=1010)

        # 1) _handle_passive_path 在 4s 聚合窗被取消时必须释放 inflight 槽
        async def fake_passive_turn(**_kw):
            inflight.try_enter(key, second, is_direct=True, original_msg_id="p2", now_ms=1010, commission=True, route=route)
            return ChatResult(raw_text="§\nok\n§")

        sleep_started = asyncio.Event()

        async def blocking_sleep(_sec: float):
            sleep_started.set()
            await asyncio.Future()

        with (
            patch.object(_mcp, "inflight", inflight),
            patch.object(relay, "_run_passive_turn", side_effect=fake_passive_turn),
            patch.object(relay.asyncio, "sleep", side_effect=blocking_sleep),
        ):
            task = asyncio.create_task(
                relay._handle_passive_path(
                    bot=bot, target=target, adapter_name="milky", user_id="u1", group_id=None,
                    text="first", image_urls=[], is_private=True, now_ms=1000,
                    origin=MessageOrigin.human(), trigger_db_id=1, rows=[first],
                )
            )
            await asyncio.wait_for(sleep_started.wait(), 2.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(inflight.is_inflight(key))

        # 2) _refire 在 4s 聚合窗被取消时也必须释放 inflight 槽
        sleep_started.clear()
        self.assertEqual(
            inflight.try_enter(key, first, is_direct=True, original_msg_id="p1", now_ms=1000, commission=True, route=route),
            "entered",
        )
        with (
            patch.object(_mcp, "inflight", inflight),
            patch.object(relay, "_run_passive_turn", side_effect=fake_passive_turn),
            patch.object(relay.asyncio, "sleep", side_effect=blocking_sleep),
        ):
            task2 = asyncio.create_task(
                relay._refire(
                    key=key, trigger_msg=first, is_direct=True, original_msg_id="p1",
                    depth=1, mode="passive", bot=bot, target=target, adapter_name="milky", group_id=None,
                )
            )
            await asyncio.wait_for(sleep_started.wait(), 2.0)
            task2.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task2
        self.assertFalse(inflight.is_inflight(key))

    def test_session_key_store_migration_preserves_push_watermark_is_cutoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionKeyStore(Path(tmp) / "sk.db")
            self.addCleanup(store.close)
            store.put("onebotv11+group+g1", "onebotv11+group+g1-g1", 1, now=100.0)
            store.set_push_watermark("onebotv11+group+g1", "onebotv11+group+g1-g1", 42, is_cutoff=True)
            report = store.migrate_session_domain({"onebotv11": "qqtpc"})
            self.assertEqual(report.session_keys_migrated, 1)
            states = store.load_context_states()
            self.assertIn("qqtpc+group+g1", states)
            pw_key, pw_val, is_cutoff, _fl_key, _fl_val = states["qqtpc+group+g1"]
            self.assertEqual((pw_key, pw_val, is_cutoff), ("onebotv11+group+g1-g1", 42, True))

    async def test_proactive_activation_fault_recheck_online_route_and_last_check_cursor(self) -> None:
        # 1) _drain_patrol_queue 在执行前复查熔断，已熔断时直接弃掉队列中剩余群。
        ran: list[str] = []

        async def fake_run_one(**kwargs):
            ran.append(kwargs["group_id"])
            fb.group_fault_breaker.trip(adapter_name="milky", group_id=kwargs["group_id"], error_code=403, error_detail="403")

        q = deque([
            ("milky", "g1", {"group_id": "g1"}),
            ("milky", "g2", {"group_id": "g2"}),
        ])
        with (
            patch.object(patrol, "_patrol_queue", q),
            patch.object(patrol, "_patrol_queued", {("milky", "g1"), ("milky", "g2")}),
            patch.object(patrol, "_patrol_running", True),
            patch.object(_mcp, "active_sessions", ActiveSessionManager()),
            patch.object(_mcp, "inflight", InflightRegistry()),
        ):
            await patrol._drain_patrol_queue(fake_run_one)
        self.assertEqual(ran, ["g1"])
        fb.group_fault_breaker.reset()

        # 2) QQTPC 路由去重优先选在线 bot；全离线时不推进 _last_check_at。
        with tempfile.TemporaryDirectory() as tmp:
            store = MessageStore(Path(tmp) / "m.db")
            self.addCleanup(store.close)
            buf = MessageBuffer(store=store, fetcher=None)
            now_ms = int(time.time() * 1000)
            buf.append(_msg("新消息", group_id="g9", ts=now_ms))

            reg = BotRegistry()
            # 旧路由 onebotv11 在线（last_seen=1000），新路由 milky 离线（last_seen=2000）
            reg.upsert("onebotv11", "group", "g9", "bot-online", Target("g9", private=False), 1000)
            reg.upsert("milky", "group", "g9", "bot-offline", Target("g9", private=False), 2000)

            online_bot = SimpleNamespace(self_id="bot-online")

            def fake_get_bot(self_id: str):
                if self_id == "bot-online":
                    return online_bot
                raise KeyError(self_id)

            cfg = ChatConfig(proactive_interval_sec=1, proactive_jitter_sec=0)
            last_check: dict = {}
            pq: deque = deque()
            ps: set = set()
            spawned: list = []

            with (
                patch.multiple(_mcp, bot_registry=reg, message_buffer=buf, active_sessions=ActiveSessionManager(), inflight=InflightRegistry()),
                patch.multiple(
                    patrol,
                    load_chat_config=lambda: cfg,
                    _next_check_at={},
                    _last_check_at=last_check,
                    _patrol_queue=pq,
                    _patrol_queued=ps,
                    _patrol_running=False,
                    spawn_bg_task=lambda coro: (spawned.append(coro), coro.close()),
                ),
                patch("nonebot.get_bot", side_effect=fake_get_bot),
            ):
                patrol.register_proactive_activation()
                try:
                    await patrol.scheduler.get_job("acp_proactive_activation").func()
                finally:
                    patrol.scheduler.remove_job("acp_proactive_activation")

            self.assertEqual(len(pq), 1)
            self.assertEqual(pq[0][0], "onebotv11")
            self.assertIn(("qqtpc", "g9"), last_check)

            # 全部 bot 离线时：不入队且绝不推进 _last_check_at。
            last_check2: dict = {}
            pq2: deque = deque()
            ps2: set = set()
            with (
                patch.multiple(_mcp, bot_registry=reg, message_buffer=buf, active_sessions=ActiveSessionManager(), inflight=InflightRegistry()),
                patch.multiple(
                    patrol,
                    load_chat_config=lambda: cfg,
                    _next_check_at={},
                    _last_check_at=last_check2,
                    _patrol_queue=pq2,
                    _patrol_queued=ps2,
                    _patrol_running=False,
                    spawn_bg_task=lambda coro: coro.close(),
                ),
                patch("nonebot.get_bot", side_effect=KeyError("offline")),
            ):
                patrol.register_proactive_activation()
                try:
                    await patrol.scheduler.get_job("acp_proactive_activation").func()
                finally:
                    patrol.scheduler.remove_job("acp_proactive_activation")

            self.assertEqual(len(pq2), 0)
            self.assertNotIn(("qqtpc", "g9"), last_check2)

    async def test_proactive_activation_filters_blacklisted_and_known_bots(self) -> None:
        from nonebot_plugin_acp.core import user_lists

        lists = user_lists.parse_user_lists({
            "blacklist": ["20001"],
            "known_bots": ["30001"],
        })
        with tempfile.TemporaryDirectory() as tmp:
            store = MessageStore(Path(tmp) / "m.db")
            self.addCleanup(store.close)
            buf = MessageBuffer(store=store, fetcher=None)
            now_ms = int(time.time() * 1000)
            buf.append(_msg("黑名单发言", group_id="g10", user_id="20001", ts=now_ms))
            buf.append(_msg("其他bot发言", group_id="g10", user_id="30001", ts=now_ms + 1))

            reg = BotRegistry()
            reg.upsert("milky", "group", "g10", "bot-online", Target("g10", private=False), now_ms)
            online_bot = SimpleNamespace(self_id="bot-online")
            cfg = ChatConfig(proactive_interval_sec=1, proactive_jitter_sec=0)

            async def run_tick():
                pq: deque = deque()
                ps: set = set()
                with (
                    patch.multiple(
                        _mcp,
                        bot_registry=reg,
                        message_buffer=buf,
                        active_sessions=ActiveSessionManager(),
                        inflight=InflightRegistry(),
                    ),
                    patch.multiple(
                        patrol,
                        load_chat_config=lambda: cfg,
                        _next_check_at={},
                        _last_check_at={},
                        _patrol_queue=pq,
                        _patrol_queued=ps,
                        _patrol_running=False,
                        spawn_bg_task=lambda coro: coro.close(),
                    ),
                    patch.object(user_lists, "load_user_lists", return_value=lists),
                    patch("nonebot.get_bot", return_value=online_bot),
                ):
                    patrol.register_proactive_activation()
                    try:
                        await patrol.scheduler.get_job("acp_proactive_activation").func()
                    finally:
                        patrol.scheduler.remove_job("acp_proactive_activation")
                return pq

            # 1) 仅有黑名单与已知 bot 发言时不入队
            pq_ignored = await run_tick()
            self.assertEqual(len(pq_ignored), 0)

            # 2) 追加真实非屏蔽人类发言后正常入队，且 recent_override 仅保留该人类消息
            buf.append(_msg("真实群友提问", group_id="g10", user_id="10001", ts=now_ms + 2))
            pq_human = await run_tick()
            self.assertEqual(len(pq_human), 1)
            recent_override = pq_human[0][2]["recent_override"]
            self.assertEqual([m.user_id for m in recent_override], ["10001"])


if __name__ == "__main__":
    unittest.main()
