"""Comprehensive tests for `output_mode: tool` (default) vs `output_mode: section`."""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_SCRATCH = tempfile.TemporaryDirectory()
_ROOT = Path(_SCRATCH.name)
os.environ.setdefault("LOCALSTORE_DATA_DIR", str(_ROOT / "data"))
os.environ.setdefault("AGENT_PLUGIN_CUSTOM_DIR", str(_ROOT / "cfg"))
(_ROOT / "cfg").mkdir(exist_ok=True)

from tests import _bootstrap  # noqa: F401,E402
from tests._acp_scopes import attached_scope  # noqa: E402

from nonebot_plugin_acp.config import Config  # noqa: E402
from nonebot_plugin_acp.core import chat_config, control_intent, delivery_plan, prompt_builder  # noqa: E402
from nonebot_plugin_acp.core.acp import host as host_module  # noqa: E402
from nonebot_plugin_acp.core.acp import prompt_blocks  # noqa: E402
from nonebot_plugin_acp.core.acp.host import ProductionHost  # noqa: E402
from nonebot_plugin_acp.core.delivery_ledger import DeliveryLedger  # noqa: E402
from nonebot_plugin_acp.core.message_buffer import BufferedMessage  # noqa: E402
from nonebot_plugin_acp.core.message_origin import MessageOrigin  # noqa: E402
from nonebot_plugin_acp.core.routing import CallerScope  # noqa: E402
from nonebot_plugin_acp.core.session import ACPMcpCredential  # noqa: E402
from nonebot_plugin_acp.core.tool_output import ToolOutputRegistry, ToolTurnSink  # noqa: E402
from nonebot_plugin_acp.mcp import server  # noqa: E402
from nonebot_plugin_acp.mcp.tools.reply import SendReplyInput, send_reply_impl  # noqa: E402


def _make_scope(
    *,
    session_key: str = "sess-tool-1",
    adapter: str = "milky",
    is_private: bool = True,
    user_id: str = "1581124503",
    group_id: str | None = None,
    generation: int = 1,
    session_id: str = "acp-sid-1",
) -> CallerScope:
    cred = ACPMcpCredential(
        token="nb-acp-test-token",
        session_key=session_key,
        route=(adapter, is_private, user_id, group_id),
        generation=generation,
        bot_self_id="2968545011",
        session_id=session_id,
    )
    return CallerScope("acp-session", cred)


class OutputModeConfigAndMcpTests(unittest.TestCase):
    def tearDown(self) -> None:
        chat_config.output_mode.cache_clear()
        chat_config.gemini_strict_mode.cache_clear()

    def test_chat_config_output_mode_default_valid_and_fallback(self) -> None:
        self.assertEqual(chat_config.ChatConfig().output_mode, "tool")
        self.assertEqual(chat_config.parse_chat_config({}).output_mode, "tool")
        self.assertEqual(chat_config.parse_chat_config({"output_mode": "tool"}).output_mode, "tool")
        self.assertEqual(chat_config.parse_chat_config({"output_mode": "section"}).output_mode, "section")
        self.assertEqual(chat_config.parse_chat_config({"output_mode": "direct"}).output_mode, "tool")
        self.assertEqual(chat_config.parse_chat_config({"output_mode": 123}).output_mode, "tool")

    def test_output_mode_startup_snapshot_is_cached(self) -> None:
        chat_config.output_mode.cache_clear()
        with patch.object(chat_config, "load_chat_config", return_value=chat_config.ChatConfig(output_mode="section")):
            self.assertEqual(chat_config.output_mode(), "section")
        # Subsequent config reload does not change cached startup snapshot.
        with patch.object(chat_config, "load_chat_config", return_value=chat_config.ChatConfig(output_mode="tool")):
            self.assertEqual(chat_config.output_mode(), "section")

    def _list_mcp_tools(self, mode: str) -> dict:
        real_factory = server.FastMCP
        holder = {}

        def capture(*args, **kwargs):
            instance = real_factory(*args, **kwargs)
            holder["mcp"] = instance
            return instance

        with patch.object(server, "FastMCP", new=capture), patch.object(chat_config, "output_mode", return_value=mode):
            server.build_mcp_app(
                message_buffer=None,
                active_sessions=None,
                bot_registry=None,
                message_store=None,
                image_cache=None,
            )
        tools = asyncio.run(holder["mcp"].list_tools())
        return {tool.name: tool for tool in tools}

    def test_mcp_tool_registration_is_mutually_exclusive(self) -> None:
        tool_mode_tools = self._list_mcp_tools("tool")
        self.assertIn("send_reply", tool_mode_tools)
        self.assertNotIn("submit_control", tool_mode_tools)

        section_mode_tools = self._list_mcp_tools("section")
        self.assertIn("submit_control", section_mode_tools)
        self.assertNotIn("send_reply", section_mode_tools)

    def test_output_or_control_tool_payload_matches_both_tools(self) -> None:
        self.assertTrue(control_intent.is_output_or_control_tool_payload({"name": "nonebot__send_reply"}))
        self.assertTrue(control_intent.is_output_or_control_tool_payload({"name": "nonebot__submit_control"}))
        self.assertTrue(
            control_intent.is_output_or_control_tool_payload(
                {"name": "call_mcp_tool", "rawInput": {"ToolName": "send_reply"}}
            )
        )
        self.assertFalse(control_intent.is_output_or_control_tool_payload({"name": "read_file"}))
        self.assertFalse(control_intent.is_control_tool_payload({"name": "nonebot__send_reply"}))


class SendReplyToolUnitTests(unittest.TestCase):
    def _mount_sink(
        self,
        registry: ToolOutputRegistry,
        *,
        session_key: str = "sess-tool-1",
        generation: int = 1,
        scope_kind: str = "private",
        target_id: str = "1581124503",
        domain: str = "qqtpc",
        enqueued: list[dict] | None = None,
    ) -> ToolTurnSink:
        sink = ToolTurnSink(
            session_key=session_key,
            delivery_generation=generation,
            scope_kind=scope_kind,  # type: ignore[arg-type]
            target_id=target_id,
            domain=domain,
            run_id="run-1",
            enqueue=(enqueued.append if enqueued is not None else None),
        )
        registry.register(sink)
        return sink

    def test_multi_bubble_and_control_attachment(self) -> None:
        reg = ToolOutputRegistry()
        enqueued: list[dict] = []
        sink = self._mount_sink(reg, scope_kind="group", target_id="462540549", enqueued=enqueued)
        scope = _make_scope(is_private=False, user_id="1581124503", group_id="462540549")

        inp = SendReplyInput(
            adapter="milky",
            group_id="462540549",
            messages=["第一句", "第二句", "第三句"],
            reply_to="m:42",
            should_exit_active=True,
            not_final=True,
        )
        res = send_reply_impl(inp, scope=scope, interface="acp-agy_stdio", registry=reg)
        self.assertTrue(res.ok)
        self.assertEqual(res.queued, 3)
        self.assertFalse(res.silent)
        self.assertEqual(len(sink.decisions), 3)
        self.assertEqual(len(enqueued), 3)
        # reply_to binds ONLY to first bubble
        self.assertEqual(sink.decisions[0]["reply_to"], "m:42")
        self.assertEqual(control_intent.control_value(sink.decisions[0], "reply_to"), "m:42")
        self.assertFalse(control_intent.control_value(sink.decisions[0], "should_exit_active"))
        self.assertFalse(sink.decisions[0].get("not_final", False))
        # middle bubble has no reply_to or exit control
        self.assertEqual(sink.decisions[1]["reply_to"], "")
        self.assertFalse(control_intent.control_value(sink.decisions[1], "should_exit_active"))
        # post-send controls bind ONLY to last bubble
        self.assertEqual(sink.decisions[2]["reply_to"], "")
        self.assertTrue(control_intent.control_value(sink.decisions[2], "should_exit_active"))
        self.assertTrue(sink.decisions[2].get("not_final"))

    def test_empty_messages_silent_and_space_only_preserved(self) -> None:
        reg = ToolOutputRegistry()
        enqueued: list[dict] = []
        sink = self._mount_sink(reg, enqueued=enqueued)
        scope = _make_scope()

        # Empty list / empty string / pure newline => silent
        for msgs in ([], [""], ["", "\n\t"]):
            res = send_reply_impl(
                SendReplyInput(adapter="milky", user_id="1581124503", messages=msgs),
                scope=scope,
                interface="acp-standard_stdio",
                registry=reg,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.queued, 0)
            self.assertTrue(res.silent)
        self.assertEqual(sink.decisions, [])
        self.assertEqual(enqueued, [])

        # Single space or multiple spaces => preserved as valid QQ message!
        res_space = send_reply_impl(
            SendReplyInput(adapter="milky", user_id="1581124503", messages=[" ", "   "]),
            scope=scope,
            interface="acp-standard_stdio",
            registry=reg,
        )
        self.assertTrue(res_space.ok)
        self.assertEqual(res_space.queued, 2)
        self.assertFalse(res_space.silent)
        self.assertEqual([d["body"] for d in sink.decisions], [" ", "   "])
        self.assertTrue(all(d.get("_preserve_spaces") for d in sink.decisions))

        # delivery_plan._decision_unit preserves space-only body when _preserve_spaces=True
        pairs = delivery_plan.units_from_decisions(sink.decisions)
        self.assertEqual(len(pairs), 2)
        self.assertEqual([u["body"] for _, u in pairs], [" ", "   "])

        # Meanwhile plain section decision without _preserve_spaces still drops whitespace-only
        self.assertIsNone(delivery_plan._decision_unit({"body": "   ", "should_reply": True}))

    def test_silent_control_only_queues_non_reply_decision(self) -> None:
        reg = ToolOutputRegistry()
        enqueued: list[dict] = []
        sink = self._mount_sink(reg, scope_kind="group", target_id="462540549", enqueued=enqueued)
        scope = _make_scope(is_private=False, group_id="462540549")

        res = send_reply_impl(
            SendReplyInput(adapter="milky", group_id="462540549", messages=[], should_exit_active=True),
            scope=scope,
            interface="acp-standard",
            registry=reg,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.queued, 0)
        self.assertTrue(res.silent)
        self.assertEqual(res.fields, ["should_exit_active"])
        self.assertEqual(len(sink.decisions), 1)
        self.assertFalse(sink.decisions[0]["should_reply"])
        self.assertTrue(control_intent.control_value(sink.decisions[0], "should_exit_active"))
        self.assertEqual(enqueued, [])
        self.assertEqual(delivery_plan.units_from_decisions(sink.decisions), [])

    def test_rejects_off_turn_stale_generation_and_invalid_inputs(self) -> None:
        reg = ToolOutputRegistry()
        scope = _make_scope(generation=2)

        # No active turn
        res = send_reply_impl(
            SendReplyInput(adapter="milky", user_id="1581124503", messages=["你好"]),
            scope=scope,
            interface="acp-agy_stdio",
            registry=reg,
        )
        self.assertFalse(res.ok)
        self.assertIn("no active turn", res.error or "")

        # Stale generation
        sink = self._mount_sink(reg, generation=1)
        res = send_reply_impl(
            SendReplyInput(adapter="milky", user_id="1581124503", messages=["你好"]),
            scope=scope,
            interface="acp-agy_stdio",
            registry=reg,
        )
        self.assertFalse(res.ok)
        self.assertIn("stale", res.error or "")
        reg.unregister(sink)

        # Over-length message rejected atomically
        sink2 = self._mount_sink(reg, generation=2)
        res_big = send_reply_impl(
            SendReplyInput(adapter="milky", user_id="1581124503", messages=["短", "a" * 5000]),
            scope=scope,
            interface="acp-agy_stdio",
            registry=reg,
        )
        self.assertFalse(res_big.ok)
        self.assertEqual(sink2.decisions, [])

        # Unbound dev caller rejected
        res_dev = send_reply_impl(
            SendReplyInput(adapter="milky", user_id="1581124503", messages=["你好"]),
            scope=CallerScope.dev(),
            interface="acp-standard",
            registry=reg,
        )
        self.assertFalse(res_dev.ok)


class ToolModeHostIntegrationTests(unittest.TestCase):
    def tearDown(self) -> None:
        chat_config.output_mode.cache_clear()

    def _make_host(self, *, mcp_enabled: bool = True) -> ProductionHost:
        cfg = Config(
            agent_acp_backend="standard",
            agent_acp_url="ws://127.0.0.1:8765/acp",
            agent_acp_cwd="/tmp",
            agent_mcp_enabled=mcp_enabled,
            agent_mcp_host="127.0.0.1",
            agent_mcp_port=8643,
        )
        return ProductionHost(cfg)

    def test_tool_mode_refuses_when_mcp_disabled(self) -> None:
        host = self._make_host(mcp_enabled=False)
        fake_wire = SimpleNamespace(supports_images=True, supports_system_prompt=True, plain_content=False)

        async def _conn():
            return fake_wire

        host.candidate._connection = _conn  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as td:
            ledger = DeliveryLedger(Path(td) / "ledger.db")
            scope = {
                "adapter": "milky",
                "is_private": True,
                "user_id": "1581124503",
                "group_id": None,
                "bot_self_id": "2968545011",
                "delivery_generation": 1,
                "source_event_id": "ev-1",
                "expect_structured": True,
            }
            with patch.object(chat_config, "output_mode", return_value="tool"):
                res = asyncio.run(
                    host.chat(
                        tracker=ledger,
                        session_key="sess-no-mcp",
                        content="hello",
                        prompt_blocks=[{"type": "text", "text": "sys"}],
                        scope=scope,
                        approval_callback=None,
                        activity_callback=None,
                    )
                )
        self.assertTrue(res.is_local_refusal)
        self.assertIn("AGENT_MCP_ENABLED", res.parse_failed_reason or "")

    def test_tool_mode_delivers_without_acp_receipts_and_discards_raw_text(self) -> None:
        host = self._make_host(mcp_enabled=True)
        # Peer does NOT have V2Client and supports_tool_receipts=False!
        fake_wire = SimpleNamespace(
            supports_images=True,
            supports_system_prompt=True,
            plain_content=False,
            supports_tool_receipts=False,
        )
        host.candidate._client = None

        async def _conn():
            return fake_wire

        delivered: list[str] = []

        async def fake_stream_cb(decision, run_id):
            delivered.append(decision["body"])

        fake_stream_cb.interval_sec = 0.0  # type: ignore[attr-defined]

        async def fake_candidate_chat(**kwargs):
            # Model invokes send_reply via MCP during the turn
            caller = _make_scope(session_key="sess-tool-live", generation=3)
            r1 = send_reply_impl(
                SendReplyInput(adapter="milky", user_id="1581124503", messages=["第一条", " "]),
                scope=caller,
                interface="acp-standard",
            )
            self.assertTrue(r1.ok)
            self.assertEqual(r1.queued, 2)
            # Mark observation completed
            kwargs["on_completed"]("sid-1", {"stopReason": "end_turn"}, "rcpt-1", None)
            # Model also emits raw chatter/narration after tool call — must be ignored!
            return "好的，我已经发送完了。\n§\n这段裸信封也不能发\n§", []

        host.candidate._connection = _conn  # type: ignore[method-assign]
        host.candidate.chat = fake_candidate_chat  # type: ignore[method-assign]

        with tempfile.TemporaryDirectory() as td:
            ledger = DeliveryLedger(Path(td) / "ledger.db")
            scope = {
                "adapter": "milky",
                "is_private": True,
                "user_id": "1581124503",
                "group_id": None,
                "bot_self_id": "2968545011",
                "delivery_generation": 3,
                "source_event_id": "ev-2",
                "expect_structured": True,
            }
            with patch.object(chat_config, "output_mode", return_value="tool"):
                res = asyncio.run(
                    host.chat(
                        tracker=ledger,
                        session_key="sess-tool-live",
                        content="hello",
                        prompt_blocks=[{"type": "text", "text": "sys"}],
                        scope=scope,
                        approval_callback=None,
                        activity_callback=None,
                        stream_callback=fake_stream_cb,
                    )
                )

        # Only send_reply messages were delivered; raw text and raw § were discarded
        self.assertEqual(delivered, ["第一条", " "])
        self.assertEqual([d["body"] for d in (res.terminal_decisions or [])], ["第一条", " "])
        self.assertEqual(len(res.streamed_decisions or []), 2)

        # After turn ends, sink is unregistered -> late send_reply is rejected
        late = send_reply_impl(
            SendReplyInput(adapter="milky", user_id="1581124503", messages=["迟到消息"]),
            scope=_make_scope(session_key="sess-tool-live", generation=3),
            interface="acp-standard",
        )
        self.assertFalse(late.ok)
        self.assertIn("no active turn", late.error or "")

    def test_tool_mode_unlocks_reply_batch_busy_without_subsequent_tool_boundary(self) -> None:
        """Regression: send_reply closes its own batch so reply_batch_busy unlocks
        while the turn stays open (e.g. waiting on a background task) without
        needing another working tool boundary or turn finish."""
        host = self._make_host(mcp_enabled=True)
        fake_wire = SimpleNamespace(
            supports_images=True,
            supports_system_prompt=True,
            plain_content=False,
            supports_tool_receipts=False,
        )
        host.candidate._client = None

        async def _conn():
            return fake_wire

        delivered: list[str] = []
        busy_states: list[bool] = []
        sleep_calls: list[float] = []
        drained_evt: asyncio.Event | None = None
        drained_count = 0

        async def fake_stream_cb(decision, run_id):
            delivered.append(decision["body"])

        def set_busy(value: bool) -> None:
            busy_states.append(bool(value))

        async def on_drained() -> None:
            nonlocal drained_count
            drained_count += 1
            if drained_evt is not None:
                drained_evt.set()

        now_val = 100.0

        def fake_clock() -> float:
            return now_val

        async def fake_sleep(sec: float) -> None:
            nonlocal now_val
            sleep_calls.append(sec)
            now_val += sec
            await asyncio.sleep(0)

        fake_stream_cb.interval_sec = 3.0  # type: ignore[attr-defined]
        fake_stream_cb.set_busy = set_busy  # type: ignore[attr-defined]
        fake_stream_cb.on_drained = on_drained  # type: ignore[attr-defined]
        fake_stream_cb.clock = fake_clock  # type: ignore[attr-defined]
        fake_stream_cb.sleep = fake_sleep  # type: ignore[attr-defined]

        mid_turn_busy_after_drain: list[bool] = []
        mid_turn_drained_count: list[int] = []

        async def fake_candidate_chat(**kwargs):
            nonlocal drained_evt
            drained_evt = asyncio.Event()
            caller = _make_scope(session_key="sess-tool-bg", generation=7)
            r1 = send_reply_impl(
                SendReplyInput(adapter="milky", user_id="1581124503", messages=["气泡1", "气泡2"]),
                scope=caller,
                interface="acp-agy_stdio",
            )
            self.assertTrue(r1.ok)
            self.assertEqual(r1.queued, 2)
            # Do NOT fire on_tool_boundary and do NOT return yet — simulate an open turn
            # waiting on a background task. reply_batch_busy must unlock once both bubbles send.
            await asyncio.wait_for(drained_evt.wait(), timeout=2.0)
            mid_turn_busy_after_drain.append(busy_states[-1])
            mid_turn_drained_count.append(drained_count)
            kwargs["on_completed"]("sid-bg", {"stopReason": "end_turn"}, "rcpt-bg", None)
            return "Done.", []

        host.candidate._connection = _conn  # type: ignore[method-assign]
        host.candidate.chat = fake_candidate_chat  # type: ignore[method-assign]

        with tempfile.TemporaryDirectory() as td:
            ledger = DeliveryLedger(Path(td) / "ledger.db")
            scope = {
                "adapter": "milky",
                "is_private": True,
                "user_id": "1581124503",
                "group_id": None,
                "bot_self_id": "2968545011",
                "delivery_generation": 7,
                "source_event_id": "ev-bg",
                "expect_structured": True,
            }
            with patch.object(chat_config, "output_mode", return_value="tool"):
                res = asyncio.run(
                    host.chat(
                        tracker=ledger,
                        session_key="sess-tool-bg",
                        content="start bg task",
                        prompt_blocks=[{"type": "text", "text": "sys"}],
                        scope=scope,
                        approval_callback=None,
                        activity_callback=None,
                        stream_callback=fake_stream_cb,
                    )
                )

        self.assertEqual(delivered, ["气泡1", "气泡2"])
        # Same-batch 3s pacing between bubbles inside one send_reply is preserved
        self.assertEqual(sleep_calls, [3.0])
        # Busy gate went True during send and unlocked to False BEFORE candidate.chat returned
        self.assertIn(True, busy_states)
        self.assertEqual(mid_turn_busy_after_drain, [False])
        self.assertEqual(mid_turn_drained_count, [1])
        self.assertEqual(len(res.streamed_decisions or []), 2)

    def test_agy_backend_injects_background_task_daemon_guidance_only_for_agy(self) -> None:
        async def _run_for(backend: str) -> str:
            if backend == "agy_stdio":
                cfg = Config(
                    agent_acp_backend="agy_stdio",
                    agent_acp_argv=["/bin/true", "acp"],
                    agent_acp_cwd="/tmp",
                    agent_mcp_enabled=True,
                    agent_mcp_host="127.0.0.1",
                    agent_mcp_port=8643,
                )
            else:
                cfg = Config(
                    agent_acp_backend="standard",
                    agent_acp_url="ws://127.0.0.1:8765/acp",
                    agent_acp_cwd="/tmp",
                    agent_mcp_enabled=True,
                    agent_mcp_host="127.0.0.1",
                    agent_mcp_port=8643,
                )
            host = ProductionHost(cfg)
            fake_wire = SimpleNamespace(
                supports_images=True,
                supports_system_prompt=True,
                plain_content=False,
                supports_tool_receipts=False,
            )

            async def _conn():
                return fake_wire

            captured: list[str] = []

            async def fake_candidate_chat(**kwargs):
                blocks = kwargs["system_prompt"]
                captured.append(blocks[-1]["text"])
                kwargs["on_completed"]("sid-p", {"stopReason": "end_turn"}, "rcpt-p", None)
                return "", []

            host.candidate._connection = _conn  # type: ignore[method-assign]
            host.candidate.chat = fake_candidate_chat  # type: ignore[method-assign]

            with tempfile.TemporaryDirectory() as td:
                ledger = DeliveryLedger(Path(td) / "ledger.db")
                scope = {
                    "adapter": "milky",
                    "is_private": True,
                    "user_id": "1581124503",
                    "group_id": None,
                    "bot_self_id": "2968545011",
                    "delivery_generation": 1,
                    "source_event_id": "ev-p",
                    "expect_structured": True,
                }
                with patch.object(chat_config, "output_mode", return_value="tool"):
                    await host.chat(
                        tracker=ledger,
                        session_key=f"sess-bg-prompt-{backend}",
                        content="hi",
                        prompt_blocks=[{"type": "text", "text": "base"}],
                        scope=scope,
                        approval_callback=None,
                        activity_callback=None,
                        project_policy=True,
                    )
            return captured[0]

        agy_text = asyncio.run(_run_for("agy_stdio"))
        std_text = asyncio.run(_run_for("standard"))
        self.assertIn("IsDaemon=true", agy_text)
        self.assertIn("长耗时后台任务纪律", agy_text)
        self.assertNotIn("IsDaemon=true", std_text)
        self.assertNotIn("长耗时后台任务纪律", std_text)


class ToolModePromptAssemblyTests(unittest.TestCase):
    def tearDown(self) -> None:
        chat_config.output_mode.cache_clear()
        chat_config.gemini_strict_mode.cache_clear()

    def test_tool_mode_prompts_contain_send_reply_and_no_section_or_submit_control(self) -> None:
        with patch.object(chat_config, "output_mode", return_value="tool"):
            g_blocks = prompt_blocks.reactive(adapter="milky", group_id="462540549", self_id="2968545011")
            p_blocks = prompt_blocks.passive(
                adapter="milky", is_private=True, user_id="1581124503", group_id=None, private_decision=True
            )
            s_blocks = prompt_blocks.strict_passive()
            for label, blks in (("reactive", g_blocks), ("passive", p_blocks), ("strict", s_blocks)):
                joined = "\n".join(b["text"] for b in blks)
                with self.subTest(kind=label):
                    self.assertIn("send_reply", joined)
                    self.assertIn("messages=[]", joined)
                    self.assertNotIn("§", joined)
                    self.assertNotIn("submit_control", joined)

            # Reactive closing reminder in tool mode
            row = BufferedMessage(
                id=1,
                adapter="milky",
                group_id="462540549",
                ts=1000,
                user_id="1581124503",
                nickname="Neonsky",
                content="hi",
                origin=MessageOrigin.human(),
            )
            rendered = prompt_builder.build_reactive_user_content(
                addressed_to_bot=True,
                recent_messages=[],
                rows=[row],
                current_image_urls=[],
            )
            self.assertIn("send_reply", rendered.closing_reminder)
            self.assertNotIn("§", rendered.closing_reminder)
            self.assertNotIn("submit_control", rendered.closing_reminder)

    def test_tool_mode_task_anchor_disabled_strips_anchor_mentions(self) -> None:
        with patch.object(chat_config, "output_mode", return_value="tool"), patch.object(
            prompt_builder, "task_anchor_enabled", return_value=False
        ):
            grp = prompt_builder._reactive_protocol_block()
            prv = prompt_builder._private_protocol_block()
            for txt in (grp, prv):
                self.assertIn("send_reply", txt)
                self.assertNotIn("pin_anchor", txt)
                self.assertNotIn("release_anchor", txt)
                self.assertNotIn("<pinned_tasks>", txt)
                self.assertNotIn("任务锚", txt)


if __name__ == "__main__":
    unittest.main()
