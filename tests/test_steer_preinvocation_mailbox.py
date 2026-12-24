"""AGY PreInvocation 工具间隙信箱 + 通用延迟 steer 轮尾对账补发回归测试。"""

from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import _bootstrap  # noqa: E402,F401

from nonebot_plugin_acp import mcp as _mcp  # noqa: E402
from nonebot_plugin_acp.core.acp.adapters.agy_stdio import (  # noqa: E402
    CAP_STEER,
    CAP_STEER_RECONCILE,
    AgyStdioClient,
)
from nonebot_plugin_acp.core.acp.adapters.agy_stdio.steer_mailbox import (  # noqa: E402
    AgySteerMailbox,
)
from nonebot_plugin_acp.core.acp.steer import SteerAck  # noqa: E402
from nonebot_plugin_acp.core.active_session import (  # noqa: E402
    ActiveSessionManager,
    AnchorRecord,
    Participant,
)
from nonebot_plugin_acp.core.inflight import (  # noqa: E402
    InflightRegistry,
    PendingRoute,
    make_inflight_key,
)
from nonebot_plugin_acp.core.message_buffer import BufferedMessage  # noqa: E402
from nonebot_plugin_acp.core.message_origin import MessageOrigin  # noqa: E402
from nonebot_plugin_acp.core.session import SessionManager  # noqa: E402
from nonebot_plugin_acp.core.steer_seen import (  # noqa: E402
    _steer_seen_filter,
    _steer_seen_reset_for_test,
)
from nonebot_plugin_acp.handlers import message_relay as relay  # noqa: E402


def _msg(
    content: str,
    *,
    user_id: str = "1000000101",
    nickname: str = "UserA",
    group_id: str | None = None,
    msg_id: int | None = 101,
    ts: int = 1000,
    image_urls: list[str] | None = None,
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
        sticker_urls=[],
        reply_to_ts=None,
        is_bot=False,
    )


class AgySteerMailboxTests(unittest.TestCase):
    def test_hook_install_consume_no_metadata_and_empty_drain(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = AgySteerMailbox(Path(tmp))
            hook_dir = box.ensure_hook_installed()
            hooks_file = hook_dir / ".agents" / "hooks.json"
            self.assertTrue(hooks_file.is_file())
            cfg = json.loads(hooks_file.read_text(encoding="utf-8"))
            cmd = cfg["nonebot-acp-steer"]["PreInvocation"][0]["command"]

            # 空信箱直接返回 {}。
            res_empty = subprocess.run(
                shlex.split(cmd),
                input=json.dumps({"conversationId": "conv-1", "invocationNum": 1}),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(res_empty.stdout), {})

            # 连续投递两条：按顺序合并消费，injectSteps.systemMessage 不含 metadata。
            id1 = box.deposit("conv-1", "第一条补充")
            id2 = box.deposit("conv-1", "第二条补充")
            self.assertNotEqual(id1, id2)

            res = subprocess.run(
                shlex.split(cmd),
                input=json.dumps({"conversationId": "conv-1", "invocationNum": 1}),
                text=True,
                capture_output=True,
                check=True,
            )
            payload = json.loads(res.stdout)
            steps = payload["injectSteps"]
            self.assertEqual(len(steps), 1)
            sys_msg = steps[0]["systemMessage"]
            self.assertNotIn("metadata", sys_msg)
            body = sys_msg["systemMessage"]
            self.assertLess(body.index("第一条补充"), body.index("第二条补充"))

            # 消费完后再次触发钩子返回 {}，轮尾 drain 也返回空集。
            res_again = subprocess.run(
                shlex.split(cmd),
                input=json.dumps({"conversationId": "conv-1", "invocationNum": 2}),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(res_again.stdout), {})
            self.assertEqual(box.drain_unconsumed("conv-1"), set())

    def test_unconsumed_drain_and_discard_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            box_a = AgySteerMailbox(Path(tmp))
            box_b = AgySteerMailbox(Path(tmp))
            id_a = box_a.deposit("conv-a", "未消费纸条")
            id_b = box_b.deposit("conv-b", "另一会话纸条")

            # drain 原子回收并返回未消费 id；第二次 drain 为空。
            self.assertEqual(box_a.drain_unconsumed("conv-a"), {id_a})
            self.assertEqual(box_a.drain_unconsumed("conv-a"), set())

            # box_a 关闭清理触碰过的会话，绝不误删 box_b 正在跑的 conv-b。
            id_a2 = box_a.deposit("conv-a", "待清理")
            self.assertTrue(id_a2)
            box_a.discard_touched()
            self.assertEqual(box_a.drain_unconsumed("conv-a"), set())
            self.assertEqual(box_b.drain_unconsumed("conv-b"), {id_b})

    def test_agy_client_declares_steer_reconcile_and_adds_hook_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = AgyStdioClient(
                cli_path="/bin/true",
                cli_args=("acp", "--process-per-session"),
                workspace=tmp,
                sandbox_shell_dir=Path(tmp) / "shell",
                agy_settings_file=Path(tmp) / "settings.json",
            )
            self.assertIn(CAP_STEER, client.extension.capabilities)
            self.assertIn(CAP_STEER_RECONCILE, client.extension.capabilities)
            hook_dir = client._steer_mailbox.ensure_hook_installed()
            self.assertTrue((hook_dir / ".agents" / "hooks.json").is_file())

    def test_post_finish_preinvocation_skips_claim_and_leaves_pending_for_drain(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = AgySteerMailbox(Path(tmp))
            hook_dir = box.ensure_hook_installed()
            cfg = json.loads((hook_dir / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            entry = cfg["nonebot-acp-steer"]
            post_groups = entry["PostToolUse"]
            self.assertEqual(len(post_groups), 1)
            self.assertEqual(post_groups[0]["matcher"], "finish")
            post_cmd = post_groups[0]["hooks"][0]["command"]
            pre_cmd = entry["PreInvocation"][0]["command"]
            self.assertEqual(post_cmd, pre_cmd)

            deferred_id = box.deposit("conv-finish", "收尾前晚到的带图消息")

            # finish 执行完成触发 PostToolUse：写步骤标记且不消费信箱。
            res_post = subprocess.run(
                shlex.split(post_cmd),
                input=json.dumps({
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-finish",
                    "stepIdx": 4,
                    "toolCall": {"id": "tc-1", "name": "finish", "args": {}},
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(res_post.stdout), {})

            # 紧随 finish 的纯总结 PreInvocation：跳过认领，纸条保留在信箱内。
            res_pre = subprocess.run(
                shlex.split(pre_cmd),
                input=json.dumps({
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-finish",
                    "invocationNum": 2,
                    "initialNumSteps": 5,
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(res_pre.stdout), {})

            # 轮尾 drain 原子回收该纸条，交宿主补发新轮。
            self.assertEqual(box.drain_unconsumed("conv-finish"), {deferred_id})
            self.assertFalse(box.session_dir("conv-finish").exists())

    def test_post_finish_parallel_batch_new_turn_reset_and_non_finish_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = AgySteerMailbox(Path(tmp))
            hook_dir = box.ensure_hook_installed()
            cfg = json.loads((hook_dir / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            cmd = cfg["nonebot-acp-steer"]["PreInvocation"][0]["command"]

            # 1) 并行工具批里 finish 在前（stepIdx=4，下一次 PreInvocation initialNumSteps=6）：同样跳过认领。
            deferred_parallel = box.deposit("conv-par", "并行收尾晚到消息")
            subprocess.run(
                shlex.split(cmd),
                input=json.dumps({
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-par",
                    "stepIdx": 4,
                    "toolCall": {"id": "tc-par", "name": "finish", "args": {}},
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            res_par = subprocess.run(
                shlex.split(cmd),
                input=json.dumps({
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-par",
                    "invocationNum": 2,
                    "initialNumSteps": 6,
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(res_par.stdout), {})
            self.assertEqual(box.drain_unconsumed("conv-par"), {deferred_parallel})

            # 2) 上一轮异常中断留下 finish 标记时，下一轮 invocationNum=0 会清掉残留并正常消费。
            subprocess.run(
                shlex.split(cmd),
                input=json.dumps({
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-reset",
                    "stepIdx": 4,
                    "toolCall": {"id": "tc-old", "name": "finish", "args": {}},
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            box.deposit("conv-reset", "新轮正常消息")
            res_new_turn = subprocess.run(
                shlex.split(cmd),
                input=json.dumps({
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-reset",
                    "invocationNum": 0,
                    "initialNumSteps": 7,
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            payload = json.loads(res_new_turn.stdout)
            self.assertIn("新轮正常消息", payload["injectSteps"][0]["systemMessage"]["systemMessage"])
            self.assertEqual(box.drain_unconsumed("conv-reset"), set())

            # 3) 非 finish 工具的 PostToolUse 不写标记；无 steer 轮走完 finish 后也不残留空目录。
            box.deposit("conv-other", "普通工具间隙消息")
            subprocess.run(
                shlex.split(cmd),
                input=json.dumps({
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-other",
                    "stepIdx": 2,
                    "toolCall": {"id": "tc-cmd", "name": "run_command", "args": {}},
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            res_other = subprocess.run(
                shlex.split(cmd),
                input=json.dumps({
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-other",
                    "invocationNum": 1,
                    "initialNumSteps": 3,
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("普通工具间隙消息", json.loads(res_other.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])

            subprocess.run(
                shlex.split(cmd),
                input=json.dumps({
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-clean",
                    "stepIdx": 4,
                    "toolCall": {"id": "tc-clean", "name": "finish", "args": {}},
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            res_clean = subprocess.run(
                shlex.split(cmd),
                input=json.dumps({
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-clean",
                    "invocationNum": 1,
                    "initialNumSteps": 5,
                }),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(res_clean.stdout), {})
            self.assertFalse(box.session_dir("conv-clean").exists())


class DeferredSteerReconcileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _steer_seen_reset_for_test()
        self.inflight = InflightRegistry()
        self.active = ActiveSessionManager()
        self.sessions = SessionManager()

    def tearDown(self):
        _steer_seen_reset_for_test()

    async def test_private_deferred_steer_unconsumed_refires_and_preserves_media(self):
        uid = "1000000101"
        key = make_inflight_key("milky", True, uid, None)
        bot = SimpleNamespace(self_id="1000000111")
        target = SimpleNamespace(private=True, id=uid)

        first = _msg("第一句", user_id=uid, msg_id=1, ts=1000)
        second = _msg("第二句补图", user_id=uid, msg_id=2, ts=1000, image_urls=["https://img/a.png"])

        refired: list[tuple] = []
        turn_started = asyncio.Event()
        release_turn = asyncio.Event()

        async def fake_passive_turn(**kwargs):
            turn_started.set()
            await release_turn.wait()
            return SimpleNamespace(is_transport_error=False)

        async def fake_steer(_session_key: str, _content):
            return SteerAck(True, deferred_id="st-unconsumed-1")

        async def fake_drain(_session_key: str):
            return {"st-unconsumed-1"}

        def fake_spawn(k, entry, *, depth: int):
            refired.append((k, entry, depth))
            self.inflight.exit(k)

        with patch.object(_mcp, "inflight", self.inflight), \
                patch.object(relay, "session_manager", self.sessions), \
                patch.object(relay, "_run_passive_turn", side_effect=fake_passive_turn), \
                patch.object(relay, "_spawn_pending_refire", side_effect=fake_spawn), \
                patch.object(relay, "_QUEUE_AGGREGATE_WINDOW_SEC", 0.0), \
                patch.object(relay.acp_client, "steer_acp", side_effect=fake_steer), \
                patch.object(relay.acp_client, "drain_unconsumed_steers", side_effect=fake_drain):
            task = asyncio.create_task(
                relay._handle_passive_path(
                    bot=bot, target=target, adapter_name="milky", user_id=uid, group_id=None,
                    text="第一句", image_urls=[], is_private=True, now_ms=1000,
                    origin=MessageOrigin.human(), trigger_db_id=1, rows=[first],
                )
            )
            await turn_started.wait()
            res = await relay._maybe_steer_direct(
                bot=bot, target=target, adapter_name="milky", user_id=uid, nickname="UserA",
                group_id=None, msg_text="第二句补图", is_direct=True, addressed_to_bot=False,
                now_ms=1000, origin=MessageOrigin.human(), event_msg_id="p2",
                image_urls=["https://img/a.png"], rows=[second], bot_self_id="1000000111",
            )
            self.assertTrue(res)
            # 延迟模式投递当下不提前打 _steer_seen。
            self.assertEqual(_steer_seen_filter(key, [second]), [second])

            release_turn.set()
            await task

        # 未被钩子消费 -> 未打 _steer_seen，且完整恢复原条目触发接力（含同毫秒 ts 与图片）。
        self.assertEqual(_steer_seen_filter(key, [second]), [second])
        self.assertEqual(len(refired), 1)
        _rk, entry, depth = refired[0]
        self.assertEqual(depth, 1)
        self.assertEqual(entry.fragments[0].content, "第二句补图")
        self.assertEqual(entry.fragments[0].image_urls, ["https://img/a.png"])
        self.assertIs(entry.route.bot, bot)

    async def test_mixed_consumed_and_unconsumed_preserves_order_and_steer_seen(self):
        uid = "1000000101"
        key = make_inflight_key("milky", True, uid, None)
        bot = SimpleNamespace(self_id="1000000111")
        target = SimpleNamespace(private=True, id=uid)
        route = PendingRoute(bot=bot, target=target, mode="passive")

        first = _msg("主轮", user_id=uid, msg_id=1, ts=1000)
        s1 = _msg("间隙已读", user_id=uid, msg_id=2, ts=1010)
        s2 = _msg("尾段未读", user_id=uid, msg_id=3, ts=1020)
        s3 = _msg("发送闸排队后到", user_id=uid, msg_id=4, ts=1030)

        self.assertEqual(
            self.inflight.try_enter(key, first, is_direct=True, original_msg_id="p1", now_ms=1000, commission=True, route=route),
            "entered",
        )
        acks = iter([SteerAck(True, "st-1"), SteerAck(True, "st-2")])

        async def fake_steer(_sk: str, _content):
            return next(acks)

        async def fake_drain(_sk: str):
            return {"st-2"}

        with patch.object(_mcp, "inflight", self.inflight), \
                patch.object(relay, "session_manager", self.sessions), \
                patch.object(relay.acp_client, "steer_acp", side_effect=fake_steer), \
                patch.object(relay.acp_client, "drain_unconsumed_steers", side_effect=fake_drain):
            self.assertTrue(await relay._maybe_steer_direct(
                bot=bot, target=target, adapter_name="milky", user_id=uid, nickname="UserA",
                group_id=None, msg_text="间隙已读", is_direct=True, now_ms=1010,
                origin=MessageOrigin.human(), rows=[s1], bot_self_id="1000000111",
            ))
            self.assertTrue(await relay._maybe_steer_direct(
                bot=bot, target=target, adapter_name="milky", user_id=uid, nickname="UserA",
                group_id=None, msg_text="尾段未读", is_direct=True, now_ms=1020,
                origin=MessageOrigin.human(), rows=[s2], bot_self_id="1000000111",
            ))
            # 更晚到达的一条在槽里排队。
            self.inflight.try_enter(key, s3, is_direct=True, original_msg_id="p4", now_ms=1030, commission=True, fragments=[s3], route=route)

            await relay._reconcile_deferred_steers(key, "milky", True, uid, None, requeue=True)

        # s1 已消费 -> 记入 _steer_seen；s2 未消费 -> 不记 _steer_seen，且恢复排在 s3 之前。
        self.assertEqual(_steer_seen_filter(key, [s1, s2]), [s2])
        next_entry = self.inflight.pop_next_pending(key, after_ts=1000)
        self.assertIsNotNone(next_entry)
        self.assertEqual([f.content for f in next_entry.fragments], ["尾段未读", "发送闸排队后到"])

    async def test_maintenance_discard_does_not_resurrect_deferred_steer(self):
        uid = "1000000101"
        key = make_inflight_key("milky", True, uid, None)
        bot = SimpleNamespace(self_id="1000000111")
        target = SimpleNamespace(private=True, id=uid)
        route = PendingRoute(bot=bot, target=target, mode="passive")
        self.inflight.try_enter(key, _msg("主轮", msg_id=1), is_direct=True, original_msg_id="p1", now_ms=1000, commission=True, route=route)
        discard_mock = AsyncMock()
        with patch.object(_mcp, "inflight", self.inflight), \
                patch.object(relay, "session_manager", self.sessions), \
                patch.object(relay.acp_client, "steer_acp", return_value=SteerAck(True, "st-drop")), \
                patch.object(relay.acp_client, "discard_steers", discard_mock):
            self.assertTrue(await relay._maybe_steer_direct(
                bot=bot, target=target, adapter_name="milky", user_id=uid, nickname="UserA",
                group_id=None, msg_text="取消前补话", is_direct=True, now_ms=1010,
                origin=MessageOrigin.human(), rows=[_msg("取消前补话", msg_id=2, ts=1010)], bot_self_id="1000000111",
            ))
            await relay._reconcile_deferred_steers(key, "milky", True, uid, None, requeue=False)
        discard_mock.assert_awaited_once()
        self.assertIsNone(self.inflight.pop_next_pending(key, after_ts=0))

    async def test_group_bystander_toggle_option_a_and_option_b(self):
        gid = "1000000121"
        owner = "1000000101"
        pinned = "1000000102"
        bystander = "1000000103"
        key = make_inflight_key("milky", False, owner, gid)
        bot = SimpleNamespace(self_id="1000000111")
        target = SimpleNamespace(private=False, id=gid)
        route = PendingRoute(bot=bot, target=target, mode="reactive")

        self.inflight.try_enter(
            key, _msg("主任务", user_id=owner, group_id=gid, msg_id=10, ts=1000),
            is_direct=True, original_msg_id="p10", now_ms=1000, commission=True, route=route,
        )
        session = self.active.trigger("milky", gid, owner, now_ms=1000)
        self.active.pin_anchor(
            session,
            AnchorRecord(
                participants=[Participant(user_id=pinned, nickname="PeerB", joined_ts=1000)],
                text="任务", ts=1000, m_id=10,
            ),
            master_ids=set(), max_age_ms=600_000, now_ms=1000,
        )

        steered: list[str] = []

        async def fake_steer(_sk: str, content):
            steered.append(content)
            return SteerAck(True, deferred_id=f"st-{len(steered)}")

        with patch.object(_mcp, "inflight", self.inflight), \
                patch.object(_mcp, "active_sessions", self.active), \
                patch.object(relay, "session_manager", self.sessions), \
                patch.object(relay.acp_client, "steer_acp", side_effect=fake_steer):
            # 方案 B（_STEER_ALLOW_GROUP_BYSTANDER=False）：路人非 @ 留 followup 槽不进 steer，在钉锚参与者允许进。
            with patch.object(relay, "_STEER_ALLOW_GROUP_BYSTANDER", False):
                await relay._handle_reactive_path(
                    bot=bot, target=target, adapter_name="milky", user_id=bystander, nickname="PeerC",
                    group_id=gid, text="路人闲聊", image_urls=[], is_direct=False,
                    addressed_to_bot=False, now_ms=1010, origin=MessageOrigin.human(), trigger_db_id=11,
                )
                self.assertEqual(steered, [])
                self.assertIsNotNone(self.inflight.peek_followup(key))

                # _release_acp_batch_inputs 在方案 B 下也不释放路人的 followup 槽。
                await relay._release_acp_batch_inputs(key, "milky", False, owner, gid)
                self.assertEqual(steered, [])

                # 清掉路人槽后验证在钉锚参与者非 @ 跟帖允许进入 steer。
                self.inflight.pop_next_pending(key, after_ts=0)
                await relay._handle_reactive_path(
                    bot=bot, target=target, adapter_name="milky", user_id=pinned, nickname="PeerB",
                    group_id=gid, text="参与者补一句", image_urls=[], is_direct=False,
                    addressed_to_bot=False, now_ms=1020, origin=MessageOrigin.human(), trigger_db_id=12,
                )
                self.assertEqual(len(steered), 1)
                self.assertIn("参与者补一句", steered[0])

            # 方案 A（默认 True）：路人非 @ 允许进工具间隙 steer；路人 @ 委托依然进 commissions 排队。
            with patch.object(relay, "_STEER_ALLOW_GROUP_BYSTANDER", True):
                await relay._handle_reactive_path(
                    bot=bot, target=target, adapter_name="milky", user_id=bystander, nickname="PeerC",
                    group_id=gid, text="新委托排队", image_urls=[], is_direct=True,
                    addressed_to_bot=True, now_ms=1030, origin=MessageOrigin.human(), trigger_db_id=13,
                )
                self.assertEqual(len(steered), 1)  # 新 @ 委托未进 steer

                await relay._handle_reactive_path(
                    bot=bot, target=target, adapter_name="milky", user_id=bystander, nickname="PeerC",
                    group_id=gid, text="普通闲聊进信箱", image_urls=[], is_direct=False,
                    addressed_to_bot=False, now_ms=1040, origin=MessageOrigin.human(), trigger_db_id=14,
                )
                self.assertEqual(len(steered), 2)
                self.assertIn("普通闲聊进信箱", steered[1])


if __name__ == "__main__":
    unittest.main()
