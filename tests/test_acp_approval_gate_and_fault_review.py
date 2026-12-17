"""审批期间消息钳制、超时自动拒绝＋日志、排队聚合放行与熔断器审核排除专项回归。"""
from __future__ import annotations

import asyncio
import json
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
from nonebot_plugin_acp.core import approvals  # noqa: E402
from nonebot_plugin_acp.core import fault_breaker as fb  # noqa: E402
from nonebot_plugin_acp.core.acp import candidate as candidate_module  # noqa: E402
from nonebot_plugin_acp.core.acp.adapters.agy_stdio import AgyStdioClient  # noqa: E402
from nonebot_plugin_acp.core.acp.candidate import Candidate, _Turn  # noqa: E402
from nonebot_plugin_acp.core.active_session import ActiveSessionManager  # noqa: E402
from nonebot_plugin_acp.core.inflight import (  # noqa: E402
    InflightRegistry,
    MAX_PENDING_COMMISSIONS,
    PendingRoute,
    make_inflight_key,
)
from nonebot_plugin_acp.core.message_buffer import BufferedMessage  # noqa: E402
from nonebot_plugin_acp.core.message_origin import MessageOrigin  # noqa: E402
from nonebot_plugin_acp.handlers import message_feedback as feedback_module  # noqa: E402
from nonebot_plugin_acp.handlers import message_relay as relay  # noqa: E402


# 独立合成 stdio ACP peer：Turn 1 触发 session/request_permission，期间若收到并发
# session/prompt 则按真实协议返回 -32603；收到权限应答（reject_once）后正常收尾，
# 随后接受 Turn 2 并回显收到的全部排队聚合正文。
_APPROVAL_PEER_CODE = r"""
import json, sys, threading

lock = threading.Lock()
state = {
    "prompts": [],
    "waiting_permission": False,
    "permission_outcomes": [],
    "perm_event": threading.Event(),
}

def emit(obj):
    with lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

def update(sid, body):
    emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": body}})

def handle_prompt(rid, params):
    sid = params["sessionId"]
    blocks = params.get("prompt") or []
    text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
    with lock:
        if state["waiting_permission"]:
            emit({
                "jsonrpc": "2.0",
                "id": rid,
                "error": {
                    "code": -32603,
                    "message": (
                        f"Can't add this prompt to session {sid}: "
                        "the running prompt is waiting for a permission or question answer; "
                        "answer it or send session/cancel, then send this prompt again"
                    ),
                },
            })
            return
        state["prompts"].append((rid, text))
        idx = len(state["prompts"])
        if idx == 1:
            state["waiting_permission"] = True
            state["perm_event"].clear()

    if idx == 1:
        emit({
            "jsonrpc": "2.0",
            "id": 9001,
            "method": "session/request_permission",
            "params": {
                "sessionId": sid,
                "toolCall": {
                    "toolCallId": "tc-approval-1",
                    "name": "run_command",
                    "kind": "execute",
                    "title": "echo danger",
                    "rawInput": {"CommandLine": "sudo echo danger"},
                },
                "options": [
                    {"optionId": "allow-1", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "deny-1", "name": "Reject once", "kind": "reject_once"},
                ],
            },
        })
        state["perm_event"].wait(timeout=5.0)
        with lock:
            outcome = state["permission_outcomes"][-1] if state["permission_outcomes"] else None
            state["waiting_permission"] = False
        update(sid, {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": f"§\n审批结果:{json.dumps(outcome, ensure_ascii=False)}\n§"},
        })
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    else:
        update(sid, {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": f"§\n续跑收到:{text}\n§"},
        })
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method is None and rid == 9001:
        with lock:
            state["permission_outcomes"].append((msg.get("result") or {}).get("outcome"))
            state["perm_event"].set()
        continue
    if method == "initialize":
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "synthetic-approval", "version": "1.5.28"},
                "agentCapabilities": {
                    "promptCapabilities": {"image": False},
                    "mcpCapabilities": {"http": True},
                    "sessionCapabilities": {"resume": {}, "close": {}},
                    "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
                },
            },
        })
    elif method == "session/new":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "live-approval-1", "models": {}, "modes": {}}})
    elif method == "session/close":
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        threading.Thread(target=handle_prompt, args=(rid, params), daemon=True).start()
"""


def _human_msg(
    content: str,
    *,
    user_id: str = "100001",
    nickname: str = "UserA",
    group_id: str | None = None,
    msg_id: int = 101,
    ts: int = 1000,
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
        image_urls=[],
        sticker_urls=[],
        reply_to_ts=None,
        is_bot=False,
    )


class TestApprovalGateAndQueueAggregation(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._orig_inflight = _mcp.inflight
        self._orig_active = _mcp.active_sessions
        self._orig_buffer = _mcp.message_buffer
        self.inflight = InflightRegistry()
        self.active = ActiveSessionManager()
        _mcp.inflight = self.inflight
        _mcp.active_sessions = self.active
        _mcp.message_buffer = None

    def tearDown(self) -> None:
        _mcp.inflight = self._orig_inflight
        _mcp.active_sessions = self._orig_active
        _mcp.message_buffer = self._orig_buffer

    async def test_private_approval_blocks_steer_and_aggregates_all_queued_messages(self) -> None:
        key = make_inflight_key("milky", True, "100001", None)
        bot = SimpleNamespace(self_id="900001", adapter=SimpleNamespace(get_name=lambda: "milky"))
        target = SimpleNamespace(id="100001", private=True)
        route = PendingRoute(bot, target, "passive")

        # Turn 1 占位并开启审批钳制
        first = _human_msg("帮我执行一下", user_id="100001", msg_id=10, ts=1000)
        self.assertEqual(
            self.inflight.try_enter(key, first, is_direct=True, original_msg_id="q10", now_ms=1000, commission=True, route=route),
            "entered",
        )
        self.inflight.set_approval_busy(key, True)
        self.assertTrue(self.inflight.is_approval_busy(key))

        # 审批期间连续 3 条新消息：steer 全部被拦（blocked_by_batch=False），零触碰 acp_client.steer_acp
        steer_mock = AsyncMock(return_value=True)
        with patch.object(relay.acp_client, "steer_acp", steer_mock):
            for idx, (mid, ts, text) in enumerate([(11, 2000, "第一句补充"), (12, 3000, "第二句补充"), (13, 4000, "第三句补充")], start=1):
                msg = _human_msg(text, user_id="100001", msg_id=mid, ts=ts)
                res = await relay._maybe_steer_direct(
                    target=target,
                    adapter_name="milky",
                    user_id="100001",
                    nickname="UserA",
                    group_id=None,
                    msg_text=text,
                    is_direct=True,
                    now_ms=ts,
                    origin=MessageOrigin.human(),
                    rows=[msg],
                    bot_self_id="900001",
                )
                self.assertFalse(res.ok)
                self.assertFalse(res.blocked_by_batch)
                # 落入 inflight 排队
                qres = self.inflight.try_enter(
                    key, msg, is_direct=True, original_msg_id=f"q{mid}", now_ms=ts,
                    commission=True, fragments=[msg], route=route,
                )
                self.assertEqual(qres, "queued")
        steer_mock.assert_not_awaited()

        # 发送批排空钩子在审批期间也绝不抢先 steer
        with patch.object(relay.acp_client, "steer_acp", steer_mock):
            await relay._release_acp_batch_inputs(key, "milky", True, "100001", None)
        steer_mock.assert_not_awaited()

        # 验证全部 3 条私聊消息聚合进同一条 commission 条目，fragments 保留逐条原文与真 m:id
        pending = self.inflight.pop_next_pending(key, after_ts=1000)
        self.assertIsNotNone(pending)
        self.assertEqual([f.id for f in pending.fragments], [11, 12, 13])
        self.assertEqual([f.content for f in pending.fragments], ["第一句补充", "第二句补充", "第三句补充"])
        self.assertEqual(pending.msg.content, "第一句补充\n第二句补充\n第三句补充")
        self.assertIsNone(self.inflight.pop_next_pending(key, after_ts=4000))

        self.inflight.set_approval_busy(key, False)
        self.assertFalse(self.inflight.is_approval_busy(key))

    async def test_group_approval_aggregates_same_user_overflow_commissions_and_followups(self) -> None:
        group_id = "239411361"
        key = make_inflight_key("milky", False, "200001", group_id)
        bot = SimpleNamespace(self_id="900001", adapter=SimpleNamespace(get_name=lambda: "milky"))
        target = SimpleNamespace(id=group_id, private=False)
        route = PendingRoute(bot, target, "reactive")

        t0 = _human_msg("@bot 跑个脚本", user_id="200001", nickname="甲", group_id=group_id, msg_id=100, ts=1000)
        self.assertEqual(
            self.inflight.try_enter(
                key, t0, is_direct=True, addressed_to_bot=True, original_msg_id="m100",
                now_ms=1000, commission=True, fragments=[t0], route=route,
            ),
            "entered",
        )
        self.inflight.set_approval_busy(key, True)

        # 1) 同人甲连发 2 条 @ 委托 → 聚合进 commissions[0]
        a1 = _human_msg("@bot 进度咋样", user_id="200001", nickname="甲", group_id=group_id, msg_id=101, ts=2000)
        a2 = _human_msg("@bot 顺便看下日志", user_id="200001", nickname="甲", group_id=group_id, msg_id=102, ts=2500)
        # 2) 乙发 1 条 @ 委托 → commissions[1]（达到 MAX_PENDING_COMMISSIONS=2）
        b1 = _human_msg("@bot 帮我也查查", user_id="200002", nickname="乙", group_id=group_id, msg_id=103, ts=3000)
        # 3) 丙发 1 条 @ 委托（超过 MAX_PENDING_COMMISSIONS）→ 审批钳制期不丢，溢出并入 followup 槽
        c1 = _human_msg("@bot 我还有第三件事", user_id="200003", nickname="丙", group_id=group_id, msg_id=104, ts=3500)
        # 4) 丁发 2 条活跃窗非 @ 旁观追问 → 也聚合进 followup 槽，零 steer
        d1 = _human_msg("完成了吗", user_id="200004", nickname="丁", group_id=group_id, msg_id=105, ts=4000)
        d2 = _human_msg("怎么没动静了", user_id="200004", nickname="丁", group_id=group_id, msg_id=106, ts=4500)

        self.assertEqual(MAX_PENDING_COMMISSIONS, 2)
        for msg, is_comm in ((a1, True), (a2, True), (b1, True), (c1, True), (d1, False), (d2, False)):
            res = self.inflight.try_enter(
                key, msg, is_direct=is_comm, addressed_to_bot=is_comm,
                original_msg_id=f"q{msg.id}", now_ms=msg.ts,
                commission=is_comm, fragments=[msg], route=route,
            )
            self.assertEqual(res, "queued")

        # followup 尝试 steer 必须被审批钳制挡住，条目留在槽里不消失
        steer_mock = AsyncMock(return_value=True)
        with patch.object(relay.acp_client, "steer_acp", steer_mock):
            steered = await relay._try_steer_followup(key, "milky", "200004", group_id)
        self.assertFalse(steered)
        steer_mock.assert_not_awaited()

        # 依次放行校验：先甲（聚合 101+102）、再乙（103）、再 followup（聚合 104+105+106），全部 6 条零丢失！
        e1 = self.inflight.pop_next_pending(key, after_ts=1000)
        self.assertIsNotNone(e1)
        self.assertEqual([f.id for f in e1.fragments], [101, 102])
        self.assertEqual(e1.msg.content, "@bot 进度咋样\n@bot 顺便看下日志")

        e2 = self.inflight.pop_next_pending(key, after_ts=2500)
        self.assertIsNotNone(e2)
        self.assertEqual([f.id for f in e2.fragments], [103])

        e3 = self.inflight.pop_next_pending(key, after_ts=3000)
        self.assertIsNotNone(e3)
        self.assertEqual([f.id for f in e3.fragments], [104, 105, 106])
        self.assertEqual([f.user_id for f in e3.fragments], ["200003", "200004", "200004"])
        self.assertIsNone(self.inflight.pop_next_pending(key, after_ts=4500))

    async def test_group_approval_overflow_addressed_commission_survives_later_after_ts(self) -> None:
        """审批期间溢出并入 followup 的 @ 委托，即使前序委托后来续发抬高了 after_ts 也不被误当陈旧跟帖丢弃。"""
        group_id = "239411361"
        key = make_inflight_key("milky", False, "200001", group_id)
        bot = SimpleNamespace(self_id="900001", adapter=SimpleNamespace(get_name=lambda: "milky"))
        target = SimpleNamespace(id=group_id, private=False)
        route = PendingRoute(bot, target, "reactive")

        t0 = _human_msg("@bot 初始", user_id="200001", group_id=group_id, msg_id=200, ts=1000)
        self.inflight.try_enter(key, t0, is_direct=True, addressed_to_bot=True, original_msg_id="m200", now_ms=1000, commission=True, route=route)
        self.inflight.set_approval_busy(key, True)

        a1 = _human_msg("@bot A1", user_id="200001", group_id=group_id, msg_id=201, ts=2000)
        b1 = _human_msg("@bot B1", user_id="200002", group_id=group_id, msg_id=202, ts=3000)
        c1 = _human_msg("@bot C1溢出委托", user_id="200003", group_id=group_id, msg_id=203, ts=4000)
        # B 在 C 之后又补发了一句，把 B 的 msg.ts 抬高到 5000（高于 C 的 4000）
        b2 = _human_msg("@bot B2补一句", user_id="200002", group_id=group_id, msg_id=204, ts=5000)

        for msg in (a1, b1, c1, b2):
            self.assertEqual(
                self.inflight.try_enter(
                    key, msg, is_direct=True, addressed_to_bot=True,
                    original_msg_id=f"m{msg.id}", now_ms=msg.ts,
                    commission=True, fragments=[msg], route=route,
                ),
                "queued",
            )

        e1 = self.inflight.pop_next_pending(key, after_ts=1000)
        self.assertEqual([f.id for f in e1.fragments], [201])
        e2 = self.inflight.pop_next_pending(key, after_ts=2000)
        self.assertEqual([f.id for f in e2.fragments], [202, 204])
        # B 结束后 after_ts=5000 > C 的 ts=4000，C 仍必须被 peek 和 pop 出来放行
        self.assertIsNotNone(self.inflight.peek_next_pending(key, after_ts=5000))
        e3 = self.inflight.pop_next_pending(key, after_ts=5000)
        self.assertIsNotNone(e3)
        self.assertEqual([f.id for f in e3.fragments], [203])

    async def test_passive_path_refire_delivers_all_aggregated_messages_after_approval(self) -> None:
        """真实 _handle_passive_path 链路：审批期间连发 3 条排队消息，本轮结束后由 refire 一次性聚合放行。"""
        bot = SimpleNamespace(self_id="900001", adapter=SimpleNamespace(get_name=lambda: "milky"))
        target = SimpleNamespace(id="100001", private=True)
        key = make_inflight_key("milky", True, "100001", None)
        turn1_in_approval = asyncio.Event()
        release_turn1 = asyncio.Event()
        turn2_done = asyncio.Event()
        observed_turns: list[tuple[str, list[int]]] = []

        async def fake_passive_turn(**kwargs):
            rows = kwargs.get("current_rows") or []
            observed_turns.append((kwargs["text"], [r.id for r in rows if r.id is not None]))
            if len(observed_turns) == 1:
                self.inflight.set_approval_busy(key, True)
                turn1_in_approval.set()
                await release_turn1.wait()
                self.inflight.set_approval_busy(key, False)
            else:
                turn2_done.set()
            return SimpleNamespace(is_transport_error=False)

        with (
            patch.object(relay, "_run_passive_turn", side_effect=fake_passive_turn),
            patch.object(relay, "_QUEUE_AGGREGATE_WINDOW_SEC", 0.01),
            patch.object(relay, "_current_delivery_generation", return_value=1),
        ):
            t1 = asyncio.create_task(
                relay._handle_passive_path(
                    bot=bot, target=target, adapter_name="milky", user_id="100001", group_id=None,
                    text="第一轮触发审批", image_urls=[], is_private=True, now_ms=1000,
                    origin=MessageOrigin.human(), trigger_db_id=500,
                )
            )
            await asyncio.wait_for(turn1_in_approval.wait(), 1.0)
            for mid, ts, text in ((501, 2000, "排队1"), (502, 2500, "排队2"), (503, 3000, "排队3")):
                await relay._handle_passive_path(
                    bot=bot, target=target, adapter_name="milky", user_id="100001", group_id=None,
                    text=text, image_urls=[], is_private=True, now_ms=ts,
                    origin=MessageOrigin.human(), trigger_db_id=mid,
                )
            release_turn1.set()
            await asyncio.wait_for(t1, 1.0)
            await asyncio.wait_for(turn2_done.wait(), 1.0)

        self.assertEqual(len(observed_turns), 2)
        self.assertEqual(observed_turns[1][0], "排队1\n排队2\n排队3")
        self.assertEqual(observed_turns[1][1], [501, 502, 503])

    async def test_l2_evaluation_phase_holds_busy_gate_and_blocks_candidate_steer(self) -> None:
        l2_entered = asyncio.Event()
        l2_release = asyncio.Event()
        busy_trace: list[bool] = []

        async def slow_l2(_preview: str, _params: dict):
            l2_entered.set()
            await l2_release.wait()
            return "allow", "safe"

        cand = Candidate("ws://unused.invalid/acp", "/tmp", 10, "")
        fake_ext = SimpleNamespace(capabilities=frozenset({"steer"}), steer=AsyncMock(return_value=True))
        cand._client = SimpleNamespace(disconnected=False, extension=fake_ext)
        cand._session_ids["skey"] = "sid-1"
        turn = _Turn(
            approval=AsyncMock(),
            activity=None,
            terminal_rpc=True,
            session_key="skey",
            permission_evaluator=slow_l2,
            on_permission_busy=busy_trace.append,
        )
        cand._turns["sid-1"] = turn

        params = {
            "options": [
                {"optionId": "allow-1", "kind": "allow_once", "name": "Allow"},
                {"optionId": "deny-1", "kind": "reject_once", "name": "Deny"},
            ],
            "subject": {"type": "command", "command": "ls"},
        }
        perm_task = asyncio.create_task(cand._permission("sid-1", params))
        await asyncio.wait_for(l2_entered.wait(), 1.0)

        # L2 评估期间：busy 钩子已拉起，Candidate.steer 拦截且不触发扩展 steer
        self.assertEqual(busy_trace, [True])
        self.assertFalse(await cand.steer("skey", "L2期间插话"))
        fake_ext.steer.assert_not_awaited()

        l2_release.set()
        self.assertEqual(await perm_task, "allow-1")
        self.assertEqual(busy_trace, [True, False])
        # L2 结束后恢复允许 steer
        self.assertTrue(await cand.steer("skey", "审批结束后插话"))
        fake_ext.steer.assert_awaited_once()

    async def test_approval_timeout_returns_reject_once_with_log_and_falls_back_when_absent(self) -> None:
        cand = Candidate("ws://unused.invalid/acp", "/tmp", 10, "")
        turn = _Turn(approval=AsyncMock(), activity=None, terminal_rpc=True, session_key="skey")
        cand._turns["sid-timeout"] = turn

        params_with_deny = {
            "options": [
                {"optionId": "allow-1", "kind": "allow_once", "name": "Allow"},
                {"optionId": "deny-1", "kind": "reject_once", "name": "Deny"},
            ],
            "subject": {"type": "command", "command": "echo hi"},
        }
        params_no_deny = {
            "options": [{"optionId": "allow-1", "kind": "allow_once", "name": "Allow"}],
            "subject": {"type": "command", "command": "echo hi"},
        }
        logged: list[str] = []
        with (
            patch.object(approvals, "_approval_expiry_sec", return_value=0.05),
            patch.object(candidate_module.logger, "info", side_effect=lambda msg: logged.append(str(msg))),
        ):
            out1 = await cand._permission("sid-timeout", params_with_deny)
            out2 = await cand._permission("sid-timeout", params_no_deny)

        self.assertEqual(out1, "deny-1")
        self.assertIsNone(out2)
        self.assertTrue(any("审批超时自动拒绝" in m and "outcome=reject_once" in m for m in logged), logged)
        self.assertTrue(any("审批超时自动拒绝" in m and "outcome=cancelled" in m for m in logged), logged)

    async def test_e2e_agy_stdio_approval_clamp_timeout_reject_and_queued_refire(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            peer_script = Path(tmp) / "fake_approval_peer.py"
            peer_script.write_text(_APPROVAL_PEER_CODE, encoding="utf-8")

            approval_published = asyncio.Event()
            key = make_inflight_key("milky", False, "200001", "239411361")
            bot = SimpleNamespace(self_id="900001", adapter=SimpleNamespace(get_name=lambda: "milky"))
            target = SimpleNamespace(id="239411361", private=False)
            route = PendingRoute(bot, target, "reactive")

            notify_fn = feedback_module._make_approval_notify(
                bot, "milky", "群 239411361", is_private=False, group_id="239411361", inflight_key=key,
            )

            async def wrapped_notify(payload: dict) -> None:
                approval_published.set()
                await notify_fn(payload)

            wrapped_notify.set_busy = notify_fn.set_busy  # type: ignore[attr-defined]

            async def connect_agy(_url, *, timeout, bearer, on_update, on_permission):
                return AgyStdioClient(
                    cli_path=sys.executable,
                    cli_args=(str(peer_script),),
                    workspace=tmp,
                    prompt_timeout=timeout,
                    on_update=on_update,
                    on_permission=on_permission,
                    commands_wait_timeout=0.0,
                )

            cand = Candidate("agy-stdio://local", tmp, 10.0, "", connect=connect_agy)
            t0 = _human_msg("执行高危操作", user_id="200001", group_id="239411361", msg_id=1, ts=1000)
            self.assertEqual(
                self.inflight.try_enter(key, t0, is_direct=True, original_msg_id="m1", now_ms=1000, commission=True, route=route),
                "entered",
            )

            with (
                patch.object(approvals, "_pending", {}),
                patch.object(approvals, "_approval_expiry_sec", return_value=0.18),
                patch.object(feedback_module, "approvals_notify_admins", AsyncMock(return_value=1)),
                patch.object(approvals, "load_misc_config", return_value=SimpleNamespace(approval_expiry_sec=0.18)),
            ):
                try:
                    turn1_task = asyncio.create_task(
                        cand.chat(
                            session_key="skey-e2e",
                            content="执行高危操作",
                            system_prompt="",
                            idempotency_key="idem-1",
                            approval_callback=wrapped_notify,
                            on_permission_busy=wrapped_notify.set_busy,
                        )
                    )
                    await asyncio.wait_for(approval_published.wait(), 2.0)

                    # 审批挂起中：inflight、Candidate、AgyStdioClient 三层全部挡住 steer，不会向子进程发并发 prompt
                    self.assertTrue(self.inflight.is_approval_busy(key))
                    self.assertFalse(await cand.steer("skey-e2e", "完成了吗"))
                    sid = cand._session_ids["skey-e2e"]
                    self.assertFalse(await cand._client.steer(sid, "直接调传输层也不行"))

                    # 期间两条排队消息写入 inflight 并聚合
                    m2 = _human_msg("完成了吗", user_id="200001", group_id="239411361", msg_id=2, ts=2000)
                    m3 = _human_msg("顺便把结果发我", user_id="200001", group_id="239411361", msg_id=3, ts=3000)
                    self.assertEqual(
                        self.inflight.try_enter(key, m2, is_direct=True, original_msg_id="m2", now_ms=2000, commission=True, fragments=[m2], route=route),
                        "queued",
                    )
                    self.assertEqual(
                        self.inflight.try_enter(key, m3, is_direct=True, original_msg_id="m3", now_ms=3000, commission=True, fragments=[m3], route=route),
                        "queued",
                    )

                    # 等待审批自动超时拒绝（reject_once）并让 Turn 1 正常无错收尾（零 -32603）
                    raw1, _ = await asyncio.wait_for(turn1_task, 3.0)
                    self.assertIn('"outcome": "selected"', raw1)
                    self.assertIn('"optionId": "deny-1"', raw1)
                    self.assertFalse(self.inflight.is_approval_busy(key))

                    # 本轮结束后取出聚合排队消息放行跑 Turn 2
                    queued = self.inflight.pop_next_pending(key, after_ts=1000)
                    self.assertIsNotNone(queued)
                    self.assertEqual([f.content for f in queued.fragments], ["完成了吗", "顺便把结果发我"])
                    raw2, _ = await asyncio.wait_for(
                        cand.chat(
                            session_key="skey-e2e",
                            content=queued.msg.content,
                            system_prompt="",
                            idempotency_key="idem-2",
                            approval_callback=wrapped_notify,
                            on_permission_busy=wrapped_notify.set_busy,
                        ),
                        3.0,
                    )
                    self.assertIn("完成了吗", raw2)
                    self.assertIn("顺便把结果发我", raw2)
                finally:
                    await cand.close()


class TestFaultBreakerReviewExclusions(unittest.TestCase):
    def test_moderation_and_approval_errors_never_trip_group_breaker(self) -> None:
        non_breaking_cases = [
            # 单会话审批／提问等待状态冲突
            (
                -32603,
                "Can't add this prompt to session dadd88cf: the running prompt is waiting for a permission or question answer; answer it or send session/cancel",
            ),
            (-32603, "tool approval denied by operator"),
            (400, "approval_timeout: waiting for confirmation"),
            (-32603, "等待审批超时，操作未执行"),
            # 上游内容审核／安全风控拦截（哪怕外层带 400/403/422 或 invalid_request_error）
            (400, "HTTP 400 invalid_request_error: content_policy_violation: Your request was rejected as a result of our safety system"),
            (400, "HTTP 400 Bad Request: Content Exists Risk"),
            (400, "HTTP 400: data_inspection_failed: Input data may contain inappropriate content"),
            (-32603, "Response blocked due to PROHIBITED_CONTENT safety filter"),
            (400, "Blocked by safety settings: HARM_CATEGORY_SEXUALLY_EXPLICIT"),
            (422, "Request blocked: violates our usage policy"),
            (403, "HTTP 403: content_management_policy violation"),
            (-32603, "Output blocked by moderation filter (recitation)"),
            (400, "请求触发内容安全审核未通过，风控拦截"),
            (-32603, "检测到敏感内容，审核拦截"),
            (400, "HTTP 400 invalid_request_error: context_length_exceeded"),
            (-32603, "maximum context length exceeded for this session"),
        ]
        for code, detail in non_breaking_cases:
            with self.subTest(code=code, detail=detail):
                self.assertFalse(fb.is_circuit_breaking_fault(code, detail))

    def test_true_account_auth_quota_and_infra_faults_still_trip_breaker(self) -> None:
        breaking_cases = [
            # 账号封禁／停用哪怕附带 policy violation 词样也必须熔断
            (403, "account_banned due to repeated content_policy_violation"),
            (403, "account_suspended: safety policy violation"),
            (401, "HTTP 401 Unauthorized: invalid_api_key"),
            (402, "HTTP 402 payment_required: insufficient_quota"),
            (429, "HTTP 429 quota_exceeded: credit_balance is zero"),
            (403, "HTTP 403 Forbidden: permission_denied"),
            (-32603, "Failed to start process: starting worker: fork/exec /tmp/bin: no such file or directory"),
            (-32601, "Method not found"),
            (-32603, "Internal server crash without details"),
        ]
        for code, detail in breaking_cases:
            with self.subTest(code=code, detail=detail):
                self.assertTrue(fb.is_circuit_breaking_fault(code, detail))


if __name__ == "__main__":
    unittest.main()
