"""Run an independent text task using the existing standard ACP session client."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import time
from uuid import uuid4

from .candidate import Candidate, CandidateFailed, CandidateRefusal
from .rpc import ACPError
from .session import ModelSelectionError, apply_session_model


class IndependentTaskUnsupported(CandidateRefusal):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code


def standard_candidate(config, timeout):
    """Use the same configured transport as chat, on a fresh connection."""
    if config.agent_acp_backend == 'standard_stdio':
        from .adapters.standard_stdio import connection_factory
        connect = connection_factory(config.agent_acp_argv, config.agent_acp_cwd,
                                     {k: v.get_secret_value() for k, v in config.agent_acp_env.items()})
        return Candidate('', config.agent_acp_cwd, timeout, '', standard_connect=connect)
    if config.agent_acp_backend == 'agy_stdio':
        # 独立记忆抽取复用同一个 AGY 适配器工厂，不回退 HTTP chat。
        # 这里**不传** agent：抽取是一次性纯 JSON 任务，不能带聊天人设（--agent 会把
        # § 信封与人格规则注入，导致 JSON 解析失败）。
        from .adapters.agy_stdio import connection_factory, sandbox
        clean_argv = (config.agent_acp_argv[0], *sandbox.strip_agent_args(config.agent_acp_argv[1:])) if config.agent_acp_argv else ()
        connect = connection_factory(clean_argv, config.agent_acp_cwd,
                                     {k: v.get_secret_value() for k, v in config.agent_acp_env.items()})
        return Candidate('', config.agent_acp_cwd, timeout, '', connect=connect)
    if config.agent_acp_backend == 'standard':
        return Candidate(config.agent_acp_url, config.agent_acp_cwd, timeout,
                         config.agent_acp_bearer.get_secret_value())
    raise CandidateRefusal('Independent tasks require a standard ACP backend')


@asynccontextmanager
async def independent_session(config, timeout, *, model=''):
    candidate = standard_candidate(config, timeout)
    key = uuid4().hex
    sid = None
    try:
        wire = await candidate._connection()
        if not wire.supports_close:
            raise IndependentTaskUnsupported('extract_close_unsupported', 'peer did not advertise session/close')
        select = getattr(wire, 'set_config_option', None)
        extension = getattr(wire, 'extension', None)
        agy_model = extension is not None and 'model_select' in getattr(extension, 'capabilities', frozenset())
        if model and not (callable(select) or agy_model):
            raise IndependentTaskUnsupported('extract_model_selection_unsupported',
                                             'peer does not support model selection for AGENT_AUX_MODEL')
        sid = await wire.new_session(candidate.cwd, system_prompt='')
        candidate._session_ids[key] = sid
        candidate._system_prompts[key] = ''
        if model:
            try:
                await apply_session_model(wire, sid, model)
            except ModelSelectionError as exc:
                code = ('extract_model_selection_unsupported' if exc.reason == 'unsupported'
                        else 'extract_model_unavailable')
                raise IndependentTaskUnsupported(code, str(exc)) from None
        yield candidate, key
    finally:
        try:
            if sid is not None and not await candidate.clear_session(key, cancel=True):
                raise ACPError('Independent ACP session close was not confirmed')
        finally:
            await candidate.close()


async def run_text_task(config, text, timeout, *, model=''):
    async with independent_session(config, timeout, model=model) as (candidate, key):
        def completed(_sid, terminal, _input, _turn):
            if terminal.get('stopReason') != 'end_turn':
                raise CandidateFailed(None)

        reply, attachments = await candidate.chat(session_key=key, content=text, system_prompt='',
                                                   idempotency_key=key, on_completed=completed)
        if not reply.strip() or attachments:
            raise CandidateFailed(None)
        return reply


@dataclass
class _AuxEntry:
    candidate: Candidate
    aux_key: str
    sid: str
    model: str
    last_used: float
    turns: int = 0
    idle_ttl_sec: float = 120.0


class AuxSessionPool:
    """按业务 session_key 隔离的短生命周期辅助模型会话池（供 L2 智能审批等可选功能共用）。

    策略：
    - 同一业务 session_key 在 ``idle_ttl_sec``（默认 120s）内且未超过 ``max_turns`` 时
      沿用同一个活的辅助会话，免去反复冷启进程并保持短上下文连贯；
    - 超过空闲时长、达到轮数上限、模型配置变更、显式关闭（如 /clear）或单次调用异常时，
      立刻回收旧会话并在下次请求时起干净新会话；
    - 辅助会话不挂 approval_callback、不带聊天人设，天然零工具放行且绝不递归审单。
    """

    def __init__(self) -> None:
        self._entries: dict[str, _AuxEntry] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._sweep_handle: asyncio.TimerHandle | None = None
        self._sweep_task: asyncio.Task | None = None

    def _lock_for(self, scope_key: str) -> asyncio.Lock:
        lock = self._locks.get(scope_key)
        if lock is None:
            lock = self._locks[scope_key] = asyncio.Lock()
        return lock

    def _prune_lock(self, scope_key: str, lock: asyncio.Lock) -> None:
        if (
            scope_key not in self._entries
            and self._locks.get(scope_key) is lock
            and not lock.locked()
            and not getattr(lock, '_waiters', None)
        ):
            self._locks.pop(scope_key, None)

    def _cancel_sweep_timer(self) -> None:
        handle = self._sweep_handle
        if handle is not None:
            self._sweep_handle = None
            handle.cancel()

    def _reschedule_sweep(self) -> None:
        self._cancel_sweep_timer()
        if not self._entries:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        now = time.monotonic()
        deadlines = [
            entry.last_used + max(0.0, float(entry.idle_ttl_sec))
            for key, entry in self._entries.items()
            if not ((lock := self._locks.get(key)) is not None and lock.locked())
        ]
        if not deadlines:
            return
        delay = max(0.0, min(deadlines) - now)
        self._sweep_handle = loop.call_later(delay, self._trigger_sweep)

    def _trigger_sweep(self) -> None:
        self._sweep_handle = None
        if not self._entries:
            return
        if self._sweep_task is not None and not self._sweep_task.done():
            return
        try:
            self._sweep_task = asyncio.create_task(self._sweep_expired())
        except RuntimeError:
            return

    async def _sweep_expired(self) -> None:
        try:
            now = time.monotonic()
            expired_keys = [
                key for key, entry in list(self._entries.items())
                if (now - entry.last_used) >= max(0.0, float(entry.idle_ttl_sec))
            ]
            for key in expired_keys:
                lock = self._locks.get(key)
                if lock is None:
                    if key not in self._entries:
                        continue
                    lock = self._lock_for(key)
                if lock.locked():
                    continue
                async with lock:
                    entry = self._entries.get(key)
                    if entry is None:
                        continue
                    if (time.monotonic() - entry.last_used) >= max(0.0, float(entry.idle_ttl_sec)):
                        self._entries.pop(key, None)
                        await self._dispose_entry(entry)
                self._prune_lock(key, lock)
        finally:
            self._sweep_task = None
            self._reschedule_sweep()

    async def _dispose_entry(self, entry: _AuxEntry) -> None:
        try:
            try:
                await entry.candidate.clear_session(entry.aux_key, cancel=True)
            except Exception:
                pass
        finally:
            try:
                await entry.candidate.close()
            except Exception:
                pass

    async def _open_entry(self, config, timeout: float, *, model: str) -> _AuxEntry:
        candidate = standard_candidate(config, timeout)
        aux_key = f"aux-{uuid4().hex}"
        sid = None
        try:
            wire = await candidate._connection()
            if not wire.supports_close:
                raise IndependentTaskUnsupported('aux_close_unsupported', 'peer did not advertise session/close')
            select = getattr(wire, 'set_config_option', None)
            extension = getattr(wire, 'extension', None)
            agy_model = extension is not None and 'model_select' in getattr(extension, 'capabilities', frozenset())
            if model and not (callable(select) or agy_model):
                raise IndependentTaskUnsupported('aux_model_selection_unsupported',
                                                 'peer does not support model selection for AGENT_AUX_MODEL')
            sid = await wire.new_session(candidate.cwd, system_prompt='')
            candidate._session_ids[aux_key] = sid
            candidate._system_prompts[aux_key] = ''
            if model:
                try:
                    await apply_session_model(wire, sid, model)
                except ModelSelectionError as exc:
                    code = ('aux_model_selection_unsupported' if exc.reason == 'unsupported'
                            else 'aux_model_unavailable')
                    raise IndependentTaskUnsupported(code, str(exc)) from None
            return _AuxEntry(
                candidate=candidate, aux_key=aux_key, sid=sid, model=model, last_used=time.monotonic()
            )
        except BaseException:
            if sid is not None:
                try:
                    await candidate.clear_session(aux_key, cancel=True)
                except Exception:
                    pass
            try:
                await candidate.close()
            except Exception:
                pass
            raise

    async def ask(
        self,
        *,
        scope_key: str,
        config,
        text: str,
        timeout: float,
        model: str = '',
        idle_ttl_sec: float = 120.0,
        max_turns: int = 10,
    ) -> str:
        ttl = max(0.0, float(idle_ttl_sec))
        lock = self._lock_for(scope_key)
        try:
            async with lock:
                now = time.monotonic()
                entry = self._entries.get(scope_key)
                if entry is not None:
                    expired = (now - entry.last_used) > ttl
                    exhausted = max_turns > 0 and entry.turns >= max_turns
                    disconnected = entry.candidate._client is None or entry.candidate._client.disconnected
                    if expired or exhausted or disconnected or entry.model != model:
                        self._entries.pop(scope_key, None)
                        await self._dispose_entry(entry)
                        entry = None
                if entry is None:
                    entry = await self._open_entry(config, timeout, model=model)
                    entry.idle_ttl_sec = ttl
                    self._entries[scope_key] = entry
                else:
                    entry.idle_ttl_sec = ttl

                def completed(_sid, terminal, _input, _turn):
                    if terminal.get('stopReason') != 'end_turn':
                        raise CandidateFailed(None)

                try:
                    reply, attachments = await asyncio.wait_for(
                        entry.candidate.chat(
                            session_key=entry.aux_key,
                            content=text,
                            system_prompt='',
                            idempotency_key=uuid4().hex,
                            on_completed=completed,
                        ),
                        timeout=timeout,
                    )
                    if not reply.strip() or attachments:
                        raise CandidateFailed(None)
                    entry.last_used = time.monotonic()
                    entry.idle_ttl_sec = ttl
                    entry.turns += 1
                    return reply
                except BaseException:
                    self._entries.pop(scope_key, None)
                    await self._dispose_entry(entry)
                    raise
        finally:
            self._prune_lock(scope_key, lock)
            self._reschedule_sweep()

    async def close_session(self, scope_key: str) -> None:
        if scope_key not in self._entries and scope_key not in self._locks:
            return
        lock = self._locks.get(scope_key)
        if lock is None:
            lock = self._lock_for(scope_key)
        try:
            async with lock:
                entry = self._entries.pop(scope_key, None)
                if entry is not None:
                    await self._dispose_entry(entry)
        finally:
            self._prune_lock(scope_key, lock)
            self._reschedule_sweep()

    async def close_all(self) -> None:
        self._cancel_sweep_timer()
        sweep = self._sweep_task
        if sweep is not None and not sweep.done():
            sweep.cancel()
            await asyncio.gather(sweep, return_exceptions=True)
        self._sweep_task = None
        for key in list(self._entries):
            await self.close_session(key)
        for key, lock in list(self._locks.items()):
            self._prune_lock(key, lock)
        self._cancel_sweep_timer()


aux_session_pool = AuxSessionPool()
