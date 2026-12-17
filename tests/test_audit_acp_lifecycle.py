"""ACP 生命周期、并发竞态与资源回收专项回归测试。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from tests import _bootstrap  # noqa: F401

from nonebot_plugin_acp.core.acp import candidate as candidate_module
from nonebot_plugin_acp.core.acp import internal_task
from nonebot_plugin_acp.core.acp.adapters.agy_stdio import AgySession, AgyStdioClient
from nonebot_plugin_acp.core.acp.adapters.standard_stdio import _Stdio
from nonebot_plugin_acp.core.acp.candidate import Candidate, _ChatLifetime, _Turn
from nonebot_plugin_acp.core.acp.rpc import ACPDisconnected, ACPRequestError, ACPTimeout
from nonebot_plugin_acp.core.inflight import InflightRegistry, PendingRoute, make_inflight_key
from nonebot_plugin_acp.core.message_buffer import BufferedMessage
from nonebot_plugin_acp.core.message_origin import MessageOrigin
from nonebot_plugin_acp.core.reply_sections import SectionStreamSplitter
from nonebot_plugin_acp.core.session import SessionManager
from nonebot_plugin_acp.core.storage.session_key_store import SessionKeyStore


_MODEL_TRACKING_PEER = r"""#!{python}
import json, os, sys
from pathlib import Path

state_file = Path(os.environ["PEER_STATE_FILE"])

def load_state():
    if state_file.exists():
        return json.loads(state_file.read_text("utf-8"))
    return {"starts": 0, "set_models": [], "resumes": []}

def save_state(data):
    state_file.write_text(json.dumps(data), encoding="utf-8")

st = load_state()
st["starts"] += 1
start_num = st["starts"]
save_state(st)

models_payload = {
    "availableModels": [
        {"modelId": "model-default", "current": True},
        {"modelId": "model-pro"},
    ]
}

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "sessionCapabilities": {"resume": {}, "close": {}},
                    "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
                },
            },
        }
    elif method == "session/new":
        resp = {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"sessionId": f"s-{start_num}", "models": models_payload},
        }
    elif method == "session/resume":
        st = load_state()
        st["resumes"].append(params.get("sessionId"))
        save_state(st)
        resp = {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"models": models_payload},
        }
    elif method == "session/set_model":
        st = load_state()
        st["set_models"].append((start_num, params.get("sessionId"), params.get("modelId")))
        save_state(st)
        resp = {"jsonrpc": "2.0", "id": rid, "result": {}}
    elif method == "session/close":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {}}
    else:
        resp = {"jsonrpc": "2.0", "id": rid, "result": {}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
"""

_SLEEP_COMPACT_SCRIPT = r"""#!{python}
import json, os, sys, time
from pathlib import Path

marker = os.environ.get("COMPACT_STARTED_MARKER")
gate = os.environ.get("COMPACT_GATE_FILE")
if marker:
    Path(marker).write_text(str(os.getpid()), encoding="utf-8")

live = ""
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "-r" and i + 1 < len(args):
        live = args[i + 1]

if gate:
    deadline = time.monotonic() + 10.0
    while not Path(gate).exists() and time.monotonic() < deadline:
        time.sleep(0.02)
else:
    time.sleep(30.0)

print(json.dumps({"status": "SUCCESS", "conversation_id": live, "response": ""}))
"""

_INSTANT_COMPACT_SCRIPT = r"""#!{python}
import json, sys
live = ""
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "-r" and i + 1 < len(args):
        live = args[i + 1]
print(json.dumps({"status": "SUCCESS", "conversation_id": live, "response": ""}))
"""


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestCandidateIdleTurnFixes(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = SessionKeyStore(self.root / "session_keys.db")
        self.addCleanup(self.store.close)
        self.manager = SessionManager()
        self.manager.bind_store(self.store)
        self.enterContext(patch.object(candidate_module, "session_manager", self.manager))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_idle_turn_resumes_persisted_binding_after_restart_without_cached_prompt(self) -> None:
        key = self.manager.get_session_key("milky", True, "1001", None)
        self.manager.bind_acp_session(key, "persisted-sid", "digest-abc")

        resumed_calls: list[tuple] = []
        prompted_calls: list[tuple] = []
        remembered_digests: list[tuple[str, str]] = []
        sessions: dict[str, SimpleNamespace] = {}

        async def resume_session(sid, cwd, *, system_prompt="", mcp_bearer=None):
            resumed_calls.append((sid, cwd, system_prompt, mcp_bearer))
            sessions[sid] = SimpleNamespace(state="idle", available_commands=[{"name": "compact"}])
            return sid

        async def prompt_to_completion(sid, blocks):
            prompted_calls.append((sid, blocks))
            return ("end_turn", ("", []))

        wire = SimpleNamespace(
            disconnected=False,
            persists_acp_session=True,
            sessions=sessions,
            extension=SimpleNamespace(capabilities=frozenset({"native_compact"})),
            remember_system_digest=lambda sid, d: remembered_digests.append((sid, d)),
            live_session_id=lambda sid: sid,
            system_prompt_digest=lambda sid: "digest-abc",
            resume_session=resume_session,
            prompt_to_completion=prompt_to_completion,
        )

        cand = Candidate("ws://unused.invalid/acp", str(self.root), 5.0, "")
        cand._client = wire
        # 重启后内存无 _session_ids 与 _system_prompts，但持久绑定存在。
        self.assertNotIn(key, cand._session_ids)
        self.assertNotIn(key, cand._system_prompts)

        await cand.idle_turn(key, "compress")

        self.assertEqual(remembered_digests, [("persisted-sid", "digest-abc")])
        self.assertEqual(resumed_calls, [("persisted-sid", str(self.root), "", None)])
        self.assertEqual(cand._session_ids[key], "persisted-sid")
        self.assertEqual(len(prompted_calls), 1)
        self.assertEqual(prompted_calls[0][0], "persisted-sid")
        self.assertEqual(prompted_calls[0][1][0]["text"], "/compact")

    async def test_idle_turn_preserves_mcp_bearer_and_handles_rebuild_session_id(self) -> None:
        route = ("milky", True, "1002", None)
        key = self.manager.get_session_key(*route)
        cred = self.manager.issue_acp_mcp(key, route, 0, "9999")
        cred.session_id = "old-sid"
        self.addCleanup(self.manager.revoke_acp_mcp, cred)

        resumed_bearers: list[str | None] = []
        prompted_sids: list[str] = []
        sessions: dict[str, SimpleNamespace] = {}

        async def resume_session(sid, cwd, *, system_prompt="", mcp_bearer=None):
            resumed_bearers.append(mcp_bearer)
            # 模拟 -32602 重建：旧 sid 不存在，只登记新 sid。
            sessions.pop(sid, None)
            sessions["rebuilt-sid"] = SimpleNamespace(state="idle", available_commands=[{"name": "compact"}])
            return "rebuilt-sid"

        async def prompt_to_completion(sid, blocks):
            prompted_sids.append(sid)
            return ("end_turn", ("", []))

        wire = SimpleNamespace(
            disconnected=False,
            persists_acp_session=True,
            sessions=sessions,
            extension=SimpleNamespace(capabilities=frozenset({"native_compact"})),
            live_session_id=lambda sid: sid,
            system_prompt_digest=lambda sid: "d1",
            resume_session=resume_session,
            prompt_to_completion=prompt_to_completion,
        )

        cand = Candidate("ws://unused.invalid/acp", str(self.root), 5.0, "")
        cand._client = wire
        cand._session_ids[key] = "old-sid"
        cand._system_prompts[key] = "sys-prompt"
        cand._mcp_credentials["old-sid"] = cred

        await cand.idle_turn(key, "compress")

        self.assertEqual(resumed_bearers, [cred.token])
        self.assertEqual(cand._session_ids[key], "rebuilt-sid")
        self.assertNotIn("old-sid", cand._mcp_credentials)
        self.assertIsNone(self.manager.resolve_acp_mcp(cred.token))
        self.assertEqual(self.manager.get_acp_binding(key), ("rebuilt-sid", "d1"))
        self.assertEqual(prompted_sids, ["rebuilt-sid"])


class TestAgyStdioLifecycleFixes(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.ws = self.tmp_dir / "ws"
        self.ws.mkdir()
        self.state_file = self.tmp_dir / "peer_state.json"
        self.peer_bin = self.tmp_dir / "fake_agy_peer"
        _write_exec(self.peer_bin, _MODEL_TRACKING_PEER.replace("{python}", sys.executable))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _state(self) -> dict:
        if not self.state_file.exists():
            return {"starts": 0, "set_models": [], "resumes": []}
        return json.loads(self.state_file.read_text("utf-8"))

    async def test_restart_keeps_disconnected_false_and_close_race_never_reopens(self) -> None:
        client = AgyStdioClient(
            cli_path=str(self.peer_bin),
            cli_args=(),
            workspace=str(self.ws),
            env_overrides={"PEER_STATE_FILE": str(self.state_file)},
            commands_wait_timeout=0.0,
        )
        observed_disconnected_mid_restart: list[bool] = []
        orig_start_locked = client._start_locked

        async def spy_start_locked():
            # 此时 _terminate_process 已将 _disconnected 置位，但 _restarting=True，
            # disconnected 属性必须保持 False。
            observed_disconnected_mid_restart.append(client.disconnected)
            return await orig_start_locked()

        try:
            await client.new_session(str(self.ws))
            old_proc = client._proc
            with patch.object(client, "_start_locked", side_effect=spy_start_locked):
                restarted = await client._restart_stale_process(stale_proc=old_proc, reason="test_stale")
            self.assertTrue(restarted)
            self.assertEqual(observed_disconnected_mid_restart, [False])
            self.assertFalse(client.disconnected)
        finally:
            await client.close()

        # 竞态测试：create_subprocess_exec 期间 close() 并发执行，必须立即杀掉新进程且绝不把 _closed 改回 False。
        client2 = AgyStdioClient(
            cli_path=str(self.peer_bin),
            cli_args=(),
            workspace=str(self.ws),
            env_overrides={"PEER_STATE_FILE": str(self.state_file)},
            commands_wait_timeout=0.0,
        )
        spawn_entered = asyncio.Event()
        allow_spawn_return = asyncio.Event()
        spawned_procs: list[asyncio.subprocess.Process] = []
        real_create = asyncio.create_subprocess_exec

        async def slow_create(*args, **kwargs):
            proc = await real_create(*args, **kwargs)
            spawned_procs.append(proc)
            spawn_entered.set()
            await allow_spawn_return.wait()
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=slow_create):
            start_task = asyncio.create_task(client2._ensure_started())
            await asyncio.wait_for(spawn_entered.wait(), 2.0)
            close_task = asyncio.create_task(client2.close())
            await asyncio.sleep(0.02)
            self.assertTrue(client2._closed)
            self.assertTrue(client2.disconnected)
            allow_spawn_return.set()
            with self.assertRaises(ACPDisconnected):
                await asyncio.wait_for(start_task, 3.0)
            await asyncio.wait_for(close_task, 3.0)

        self.assertTrue(client2._closed)
        self.assertTrue(client2.disconnected)
        self.assertIsNone(client2._proc)
        self.assertEqual(len(spawned_procs), 1)
        self.assertIsNotNone(spawned_procs[0].returncode)

    async def test_headless_compact_cancel_kills_proc_immediately(self) -> None:
        compact_bin = self.tmp_dir / "sleep_compact"
        _write_exec(compact_bin, _SLEEP_COMPACT_SCRIPT.replace("{python}", sys.executable))
        marker = self.tmp_dir / "compact_started"

        client = AgyStdioClient(
            cli_path=str(self.peer_bin),
            cli_args=(),
            agent="custom_agent",
            workspace=str(self.ws),
            env_overrides={
                "PEER_STATE_FILE": str(self.state_file),
                "COMPACT_STARTED_MARKER": str(marker),
            },
            headless_compact_argv_prefix=(str(compact_bin),),
            commands_wait_timeout=0.0,
        )
        try:
            sid = await client.new_session(str(self.ws))
            task = asyncio.create_task(client.prompt_to_completion(sid, [{"type": "text", "text": "/compact"}]))
            for _ in range(100):
                if marker.exists():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(marker.exists(), "headless compact 子进程应已启动")
            self.assertIn(sid, client._compact_procs)
            cproc = client._compact_procs[sid]

            cancelled = await client.cancel(sid)
            self.assertTrue(cancelled)
            with self.assertRaises(ACPRequestError) as ctx:
                await asyncio.wait_for(task, 3.0)
            self.assertEqual(ctx.exception.code, -32800)
            self.assertIsNotNone(cproc.returncode)
            self.assertNotIn(sid, client._compact_procs)
            self.assertNotIn(sid, client._uncertain)
        finally:
            await client.close()

    async def test_headless_compact_retire_does_not_resurrect_cleared_session(self) -> None:
        compact_bin = self.tmp_dir / "gated_compact"
        _write_exec(compact_bin, _SLEEP_COMPACT_SCRIPT.replace("{python}", sys.executable))
        marker = self.tmp_dir / "compact_started_retire"
        gate = self.tmp_dir / "compact_gate"

        client = AgyStdioClient(
            cli_path=str(self.peer_bin),
            cli_args=(),
            agent="custom_agent",
            workspace=str(self.ws),
            env_overrides={
                "PEER_STATE_FILE": str(self.state_file),
                "COMPACT_STARTED_MARKER": str(marker),
                "COMPACT_GATE_FILE": str(gate),
            },
            headless_compact_argv_prefix=(str(compact_bin),),
            commands_wait_timeout=0.0,
        )
        try:
            sid = await client.new_session(str(self.ws))
            task = asyncio.create_task(client.prompt_to_completion(sid, [{"type": "text", "text": "/compact"}]))
            for _ in range(100):
                if marker.exists():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(marker.exists())

            # 模拟 /clear：先标记退役并移除会话，再放行 headless 进程退出。
            gate.write_text("go", encoding="utf-8")
            client.retire_session(sid)
            client.forget_session(sid)

            with self.assertRaises(ACPRequestError) as ctx:
                await asyncio.wait_for(task, 3.0)
            self.assertEqual(ctx.exception.code, -32800)
            self.assertNotIn(sid, client.sessions)
            self.assertEqual(self._state()["resumes"], [])
        finally:
            await client.close()

    async def test_non_default_model_reapplied_after_compact_and_stale_restart(self) -> None:
        compact_bin = self.tmp_dir / "instant_compact"
        _write_exec(compact_bin, _INSTANT_COMPACT_SCRIPT.replace("{python}", sys.executable))

        client = AgyStdioClient(
            cli_path=str(self.peer_bin),
            cli_args=(),
            agent="custom_agent",
            model="model-pro",
            workspace=str(self.ws),
            env_overrides={"PEER_STATE_FILE": str(self.state_file)},
            headless_compact_argv_prefix=(str(compact_bin),),
            commands_wait_timeout=0.0,
        )
        try:
            sid = await client.new_session(str(self.ws))
            self.assertEqual(len(self._state()["set_models"]), 1)

            # 1. headless /compact 接回后必须重设非默认模型。
            stop, _ = await client.prompt_to_completion(sid, [{"type": "text", "text": "/compact"}])
            self.assertEqual(stop, "end_turn")
            self.assertEqual(len(self._state()["set_models"]), 2)

            # 2. 常驻进程重启后 _models 已清空，resume_session 必须重设非默认模型。
            await client._restart_stale_process(stale_proc=client._proc, reason="test_model_reapply")
            self.assertEqual(client._models, {})
            await client.resume_session(sid, str(self.ws))
            self.assertEqual(len(self._state()["set_models"]), 3)
            self.assertTrue(all(item[2] == "model-pro" for item in self._state()["set_models"]))
        finally:
            await client.close()

    async def test_start_new_session_and_killpg_reaps_worker_children(self) -> None:
        client = AgyStdioClient(
            cli_path=str(self.peer_bin),
            cli_args=(),
            workspace=str(self.ws),
            env_overrides={"PEER_STATE_FILE": str(self.state_file)},
            commands_wait_timeout=0.0,
        )
        try:
            await client._ensure_started()
            assert client._proc is not None
            self.assertEqual(os.getpgid(client._proc.pid), client._proc.pid)
        finally:
            await client.close()

        # 验证 _kill_subprocess 会通过 os.killpg 清理同进程组残留子进程。
        child_pid_file = self.tmp_dir / "grandchild.pid"
        spawner_code = (
            "import os, signal, subprocess, sys, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open({str(child_pid_file)!r}, 'w').write(str(p.pid)); "
            "time.sleep(60)"
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", spawner_code,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(100):
            if child_pid_file.exists() and child_pid_file.read_text("utf-8").strip():
                break
            await asyncio.sleep(0.02)
        grandchild_pid = int(child_pid_file.read_text("utf-8").strip())

        real_wait_for = asyncio.wait_for

        async def fast_timeout(coro, timeout):
            return await real_wait_for(coro, timeout=0.05)

        with patch("asyncio.wait_for", side_effect=fast_timeout):
            await AgyStdioClient._kill_subprocess(proc)

        # 给内核极短时间回收进程组信号结果。
        alive = True
        for _ in range(50):
            try:
                os.kill(grandchild_pid, 0)
                await asyncio.sleep(0.02)
            except ProcessLookupError:
                alive = False
                break
        self.assertFalse(alive, "os.killpg 应一并终止同进程组残留 worker 子进程")

    async def test_cancel_and_retire_cancel_per_sid_permission_tasks(self) -> None:
        gate1 = asyncio.Event()
        gate2 = asyncio.Event()
        cancelled_sids: list[str] = []

        async def slow_perm(sid, params):
            try:
                await (gate1 if sid == "s1" else gate2).wait()
                return "allow"
            except asyncio.CancelledError:
                cancelled_sids.append(sid)
                raise

        client = AgyStdioClient(
            cli_path=str(self.peer_bin),
            cli_args=(),
            workspace=str(self.ws),
            on_permission=slow_perm,
            commands_wait_timeout=0.0,
        )
        for sid in ("s1", "s2"):
            client.sessions[sid] = AgySession(state="running")
            client._live[sid] = sid
            client._sid_of_live[sid] = sid
            client._new_turn(sid=sid, live=sid, stream_here=True)

        req_tpl = lambda rid, sid: {
            "jsonrpc": "2.0",
            "id": rid,
            "method": "session/request_permission",
            "params": {
                "sessionId": sid,
                "options": [{"optionId": "allow", "kind": "allow_once"}],
                "toolCall": {"toolCallId": f"tc-{rid}", "name": "run_command"},
            },
        }
        await client._answer_agent_request(req_tpl(1, "s1"))
        await client._answer_agent_request(req_tpl(2, "s2"))
        await asyncio.sleep(0.02)

        self.assertEqual(len(client._permission_tasks_by_sid["s1"]), 1)
        self.assertEqual(len(client._permission_tasks_by_sid["s2"]), 1)
        t1 = next(iter(client._permission_tasks_by_sid["s1"]))
        t2 = next(iter(client._permission_tasks_by_sid["s2"]))

        # cancel("s1") 只取消 s1 的审批任务，不影响 s2。
        await client.cancel("s1")
        await asyncio.gather(t1, return_exceptions=True)
        self.assertTrue(t1.cancelled())
        self.assertFalse(t2.done())
        self.assertEqual(cancelled_sids, ["s1"])

        # retire_session("s2") 取消 s2 的审批任务。
        client.retire_session("s2")
        await asyncio.gather(t2, return_exceptions=True)
        self.assertTrue(t2.cancelled())
        self.assertEqual(cancelled_sids, ["s1", "s2"])
        self.assertEqual(client._permission_tasks_by_sid, {})

    async def test_send_bounds_stdin_drain_with_timeout(self) -> None:
        client = AgyStdioClient(
            cli_path=str(self.peer_bin),
            cli_args=(),
            workspace=str(self.ws),
            rpc_timeout=0.05,
        )

        class StalledStdin:
            def write(self, _data: bytes) -> None:
                pass

            async def drain(self) -> None:
                await asyncio.sleep(10.0)

        client._proc = SimpleNamespace(stdin=StalledStdin(), returncode=None)
        with self.assertRaises(ACPTimeout):
            await asyncio.wait_for(client._send({"jsonrpc": "2.0", "method": "ping"}), timeout=1.0)


class TestStandardStdioWriteLock(unittest.IsolatedAsyncioTestCase):
    async def test_standard_stdio_send_serializes_concurrent_writes(self) -> None:
        events: list[str] = []
        first_drain_entered = asyncio.Event()
        release_first_drain = asyncio.Event()

        class FakeStdin:
            def __init__(self) -> None:
                self._current = ""

            def write(self, data: bytes) -> None:
                self._current = data.decode("utf-8").strip()
                events.append(f"write:{self._current}")

            async def drain(self) -> None:
                tag = self._current
                events.append(f"drain_start:{tag}")
                if tag == "first":
                    first_drain_entered.set()
                    await release_first_drain.wait()
                events.append(f"drain_end:{tag}")

        stdio = _Stdio(SimpleNamespace(stdin=FakeStdin()), timeout=2.0)
        t1 = asyncio.create_task(stdio.send("first"))
        await asyncio.wait_for(first_drain_entered.wait(), 1.0)
        t2 = asyncio.create_task(stdio.send("second"))
        await asyncio.sleep(0.02)
        # 在 first 尚未完成 drain 之前，second 不得写入 stdin。
        self.assertEqual(events, ["write:first", "drain_start:first"])
        release_first_drain.set()
        await asyncio.gather(t1, t2)
        self.assertEqual(
            events,
            [
                "write:first", "drain_start:first", "drain_end:first",
                "write:second", "drain_start:second", "drain_end:second",
            ],
        )


class TestAuxPoolAndCandidateOrderingFixes(unittest.IsolatedAsyncioTestCase):
    async def test_aux_session_pool_background_idle_sweep_and_lock_cleanup(self) -> None:
        pool = internal_task.AuxSessionPool()
        closed: list[str] = []

        async def fake_open(config, timeout, *, model):
            aid = f"aux-{len(closed) + 1}"

            class FakeCand:
                _client = SimpleNamespace(disconnected=False)

                async def chat(self, **kwargs):
                    return ('{"decision":"allow"}', [])

                async def clear_session(self, key, *, cancel=True):
                    return True

                async def close(self):
                    closed.append(aid)

            return internal_task._AuxEntry(
                candidate=FakeCand(), aux_key=aid, sid=aid, model=model, last_used=internal_task.time.monotonic()
            )

        # 关闭不存在的 scope_key 不会制造孤立锁。
        await pool.close_session("never-existed")
        self.assertEqual(pool._locks, {})

        with patch.object(pool, "_open_entry", side_effect=fake_open):
            await pool.ask(scope_key="g:sweep", config=None, text="hi", timeout=2.0, idle_ttl_sec=0.05)
            self.assertIn("g:sweep", pool._entries)
            self.assertIsNotNone(pool._sweep_handle)

            # 不发第二次请求，等待后台定时清扫自动关闭并停掉定时器。
            for _ in range(50):
                if "g:sweep" not in pool._entries and closed:
                    break
                await asyncio.sleep(0.02)

        self.assertEqual(closed, ["aux-1"])
        self.assertEqual(pool._entries, {})
        self.assertEqual(pool._locks, {})
        self.assertIsNone(pool._sweep_handle)

    async def test_aux_dispose_entry_closes_candidate_even_when_clear_cancelled(self) -> None:
        pool = internal_task.AuxSessionPool()
        close_called = False

        class FakeCand:
            async def clear_session(self, key, *, cancel=True):
                raise asyncio.CancelledError()

            async def close(self):
                nonlocal close_called
                close_called = True

        entry = internal_task._AuxEntry(
            candidate=FakeCand(), aux_key="aux-k", sid="s", model="", last_used=0.0
        )
        with self.assertRaises(asyncio.CancelledError):
            await pool._dispose_entry(entry)
        self.assertTrue(close_called)

    async def test_clear_session_retires_state_before_awaiting_aux_pool_close(self) -> None:
        cand = Candidate("ws://unused.invalid/acp", "/tmp", 5.0, "")
        cred = SimpleNamespace(token="acp-mcp-tok", closing=False)
        lifetime = _ChatLifetime(entered=True)
        lifetime.setup_done.set()
        turn = _Turn(approval=AsyncMock(), activity=None, terminal_rpc=True, session_key="k1")
        cand._session_ids["k1"] = "sid-1"
        cand._mcp_credentials["sid-1"] = cred
        cand._active_chats["k1"] = lifetime
        cand._turns["sid-1"] = turn
        cand._client = SimpleNamespace(
            disconnected=False,
            sessions={"sid-1": SimpleNamespace(state="running")},
            retire_session=lambda _sid: None,
            cancel=AsyncMock(return_value=True),
            close_session=AsyncMock(return_value=None),
            forget_session=lambda _sid: None,
        )

        aux_entered = asyncio.Event()
        aux_release = asyncio.Event()
        snapshot_at_aux: dict[str, bool] = {}

        async def slow_aux_close(scope_key: str) -> None:
            snapshot_at_aux["scope_ok"] = scope_key == "approval:k1"
            snapshot_at_aux["cred_closing"] = cred.closing
            snapshot_at_aux["lifetime_retired"] = lifetime.retired
            snapshot_at_aux["turn_retired"] = turn.retired
            snapshot_at_aux["turn_done"] = turn.done.is_set()
            snapshot_at_aux["perms_closed"] = turn.permissions_closed
            aux_entered.set()
            await aux_release.wait()

        with patch.object(internal_task.aux_session_pool, "close_session", side_effect=slow_aux_close):
            clear_task = asyncio.create_task(cand.clear_session("k1", cancel=True))
            await asyncio.wait_for(aux_entered.wait(), 1.0)
            self.assertEqual(
                snapshot_at_aux,
                {
                    "scope_ok": True,
                    "cred_closing": True,
                    "lifetime_retired": True,
                    "turn_retired": True,
                    "turn_done": True,
                    "perms_closed": True,
                },
            )
            aux_release.set()
            ok = await asyncio.wait_for(clear_task, 1.0)
            self.assertTrue(ok)

    async def test_cancel_current_suppresses_late_streaming_chunks(self) -> None:
        # 1. 终态 RPC 路径（v1 / AGY）：cancel_current 后迟到 chunk 与刷尾定时器均不吐出。
        units_v1: list[str] = []
        cand_v1 = Candidate("ws://unused.invalid/acp", "/tmp", 5.0, "")
        cand_v1._client = SimpleNamespace(disconnected=False, cancel=AsyncMock(return_value=True))
        cand_v1._session_ids["k1"] = "s1"
        turn_v1 = _Turn(
            approval=None,
            activity=None,
            terminal_rpc=True,
            splitter=SectionStreamSplitter(units_v1.append),
        )
        cand_v1._turns["s1"] = turn_v1

        cand_v1._update("s1", {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "§\n先到段\n§"}})
        self.assertTrue(await cand_v1.cancel_current("k1"))
        self.assertTrue(turn_v1.stream_suppressed)
        cand_v1._update("s1", {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "\n§\n迟到段\n§\n"}})
        turn_v1.stream_flush_tail()
        self.assertEqual(units_v1, [])

        # 2. v2 路径：cancel_current 后 _sync_v2_message 同样静音。
        units_v2: list[str] = []
        cand_v2 = Candidate("ws://unused.invalid/acp", "/tmp", 5.0, "")
        cand_v2._client = SimpleNamespace(disconnected=False, cancel=AsyncMock(return_value=True))
        cand_v2._session_ids["k2"] = "s2"
        turn_v2 = _Turn(
            approval=None,
            activity=None,
            splitter=SectionStreamSplitter(units_v2.append),
        )
        turn_v2.foreground.active = True
        turn_v2.matched = turn_v2.foreground
        cand_v2._turns["s2"] = turn_v2

        self.assertTrue(await cand_v2.cancel_current("k2"))
        cand_v2._update("s2", {
            "sessionUpdate": "agent_message_chunk",
            "messageId": "m1",
            "content": {"type": "text", "text": "§\n迟到v2段\n§\n"},
        })
        self.assertEqual(units_v2, [])

    async def test_detached_permission_evaluator_finally_cannot_decrement_newer_turn_busy_depth(self) -> None:
        inflight = InflightRegistry()
        key = make_inflight_key("milky", False, "1001", "2001")
        msg = BufferedMessage(
            id=1, ts=1000, adapter="milky", group_id="2001", user_id="1001",
            nickname="U", content="hi", origin=MessageOrigin.human(),
            image_urls=[], sticker_urls=[], reply_to_ts=None, is_bot=False,
        )
        route = PendingRoute(SimpleNamespace(self_id="9"), SimpleNamespace(id="2001", private=False), "reactive")
        self.assertEqual(
            inflight.try_enter(key, msg, is_direct=True, original_msg_id="m1", now_ms=1000, commission=True, route=route),
            "entered",
        )
        busy_cb = lambda busy: inflight.set_approval_busy(key, busy)

        eval1_entered = asyncio.Event()
        eval1_release = asyncio.Event()
        eval2_entered = asyncio.Event()
        eval2_release = asyncio.Event()

        async def slow_eval1(_preview: str, _params: dict):
            eval1_entered.set()
            await eval1_release.wait()
            return "allow", "late"

        async def slow_eval2(_preview: str, _params: dict):
            eval2_entered.set()
            await eval2_release.wait()
            return "allow", "fresh"

        params = {
            "options": [
                {"optionId": "allow", "kind": "allow_once", "name": "Allow"},
                {"optionId": "deny", "kind": "reject_once", "name": "Deny"},
            ],
            "subject": {"type": "command", "command": "ls"},
        }

        cand = Candidate("ws://unused.invalid/acp", "/tmp", 5.0, "")
        turn1 = _Turn(
            approval=AsyncMock(),
            activity=None,
            terminal_rpc=True,
            session_key="skey",
            permission_evaluator=slow_eval1,
            on_permission_busy=busy_cb,
        )
        cand._turns["sid"] = turn1

        p1 = asyncio.create_task(cand._permission("sid", params))
        await asyncio.wait_for(eval1_entered.wait(), 1.0)
        self.assertTrue(inflight.is_approval_busy(key))

        # Turn 1 退役：立即释放 busy 计数一次（depth 1 -> 0），不等 slow_eval1 结束。
        cand._retire_turn_permissions(turn1, close=True)
        self.assertFalse(inflight.is_approval_busy(key))

        # Turn 2 开始并进入自己的审批（depth 0 -> 1）。
        turn2 = _Turn(
            approval=AsyncMock(),
            activity=None,
            terminal_rpc=True,
            session_key="skey",
            permission_evaluator=slow_eval2,
            on_permission_busy=busy_cb,
        )
        cand._turns["sid"] = turn2
        p2 = asyncio.create_task(cand._permission("sid", params))
        await asyncio.wait_for(eval2_entered.wait(), 1.0)
        self.assertTrue(inflight.is_approval_busy(key))

        # Turn 1 游离的 evaluator 终于收尾：绝不能把 Turn 2 的 approval_busy_depth 误减到 0！
        eval1_release.set()
        self.assertIsNone(await asyncio.wait_for(p1, 1.0))
        self.assertTrue(inflight.is_approval_busy(key))

        # Turn 2 正常结束后，busy 计数归零。
        eval2_release.set()
        self.assertEqual(await asyncio.wait_for(p2, 1.0), "allow")
        self.assertFalse(inflight.is_approval_busy(key))


if __name__ == "__main__":
    unittest.main()
