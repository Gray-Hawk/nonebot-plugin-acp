"""记忆管线与消息库审计修复回归测试。

覆盖以下修复点：
1. ``MemoryStore.next_job_retry`` 与 ``MemoryService._write_loop`` 不再遗留
   ``next_attempt_at IS NULL`` 的 ``EMBED``／``DELETE``／超批待办，且对不可认领状态防空转；
2. ``acp_sources.source_catalog`` 按 500 条分批查询，不再在超过 512 条 ``m:<id>`` 时
   静默返回空目录导致整窗事实全部隔离；
3. ``MemoryService.run_capacity_cleanup`` 在启动态走单写队列并纳入 ``_inflight``；
   慢速 ``reindex``／``maintain("rebuild")`` 超过调用侧超时后，一旦切代成功仍在
   工作线程内清理 ``_index_error``；
4. ``maintenance.eligible_snapshot`` 用 ``limit + 1`` 探测真实截断，恰好等于上限时不误拒；
   ``maintenance.rebuild_from_store`` 切换并通过校验后同步回写 ``indexed_at`` 并收口
   ``EMBED`` 任务；
5. ``MessageStore`` 以 ``threading.RLock`` 保护共享 SQLite 连接，事件循环写线程与
   后台读线程并发访问不产生竞态异常。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import _bootstrap  # noqa: F401,E402

from nonebot_plugin_acp.core.delivery_ledger import make_scope_key  # noqa: E402
from nonebot_plugin_acp.core.message_buffer import BufferedMessage  # noqa: E402
from nonebot_plugin_acp.core.message_origin import MessageOrigin  # noqa: E402
from nonebot_plugin_acp.core.storage.message_store import MessageStore  # noqa: E402
from nonebot_plugin_acp.memory import maintenance as mt  # noqa: E402
from nonebot_plugin_acp.memory.acp_sources import source_catalog  # noqa: E402
from nonebot_plugin_acp.memory.extract import ExtractionPipeline  # noqa: E402
from nonebot_plugin_acp.memory.models import (  # noqa: E402
    FactDraft,
    FactKind,
    FactSource,
    FactStatus,
    JobKind,
    JobStatus,
)
from nonebot_plugin_acp.memory.service import (  # noqa: E402
    MemoryService,
    MemoryServiceConfig,
)
from nonebot_plugin_acp.memory.store import MemoryStore  # noqa: E402

SCOPE_A = make_scope_key("milky", False, "10001", "20001")
SCOPE_B = make_scope_key("milky", False, "10002", "20002")


def _draft(
    text: str,
    *,
    scope: str = SCOPE_A,
    kind: FactKind = FactKind.PERSON,
    subject: str | None = "u:10001",
    message_id: str = "m:1",
) -> FactDraft:
    return FactDraft(
        scope=scope,
        kind=kind,
        text=text,
        subject_id=subject,
        confidence=0.9,
        sources=(FactSource(message_id=message_id, scope=scope, source_ts=1_700_000_000.0),),
    )


class _StubEmbedding:
    def __init__(self, *, dim: int = 4) -> None:
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    async def embed(self, texts: Any) -> list[list[float]]:
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    async def close(self, *, timeout: float | None = None) -> None:
        return None


class _StubIndex:
    """内存索引替身：支持可观测慢重建、失败启动与维护巡检/探针回查。"""

    def __init__(
        self,
        *,
        fail_ensure: BaseException | None = None,
        rebuild_delay: float = 0.0,
    ) -> None:
        self.fail_ensure = fail_ensure
        self.rebuild_delay = float(rebuild_delay)
        self.rebuild_started = threading.Event()
        self.rebuild_finished = threading.Event()
        self.closed = False
        self.close_at: float | None = None
        self.collection = "facts_0001"
        self.gen = 1
        self.fingerprint: str | None = None
        self.vector_size: int | None = None
        self.points: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []

    def ensure_model(self, fingerprint: str, vector_size: int) -> None:
        if self.fail_ensure is not None:
            raise self.fail_ensure
        self.fingerprint = fingerprint
        self.vector_size = int(vector_size)

    @property
    def active_collection(self) -> str:
        return self.collection

    def upsert(self, fact: dict[str, Any], vector: list[float]) -> None:
        self.points[str(fact["fact_id"])] = dict(fact)

    def delete(self, fact_id: str) -> None:
        self.points.pop(str(fact_id), None)
        self.deleted.append(str(fact_id))

    def search(
        self,
        scope: str,
        vector: Any,
        *,
        limit: int = 8,
        min_score: float = 0.0,
        subject_id: str | None = None,
        visibility: str | None = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for fid, record in self.points.items():
            if str(record.get("scope") or "") != scope:
                continue
            if subject_id is not None and record.get("subject_id") != subject_id:
                continue
            if visibility is not None and record.get("visibility") != visibility:
                continue
            out.append({"fact_id": fid, "scope": scope, "score": 1.0})
            if len(out) >= limit:
                break
        return out

    def rebuild(self, points: Any, *, fingerprint: str, vector_size: int) -> int:
        self.rebuild_started.set()
        if self.rebuild_delay > 0:
            time.sleep(self.rebuild_delay)
        rows = list(points)
        self.points = {str(rec["fact_id"]): dict(rec) for rec, _vec in rows}
        self.gen += 1
        self.collection = f"facts_{self.gen:04d}"
        self.fingerprint = fingerprint
        self.vector_size = int(vector_size)
        self.rebuild_finished.set()
        return len(rows)

    def snapshot_metadata(self) -> dict[str, Any]:
        return {
            "data_dir": "",
            "state": {
                "present": True,
                "trusted": True,
                "problem": "",
                "payload": {
                    "collection": self.collection,
                    "fingerprint": self.fingerprint,
                    "vector_size": self.vector_size,
                },
            },
            "generation": {
                "active": self.collection,
                "active_present": True,
                "on_disk": [self.collection],
                "missing_files": [],
            },
            "points": len(self.points),
            "open_error": "",
        }

    def close(self) -> None:
        self.closed = True
        self.close_at = time.monotonic()


async def _wait_until(predicate: Any, *, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return bool(predicate())


class StrandedJobsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = MemoryStore(self.root / "facts.db")
        self.index = _StubIndex()
        self.embedding = _StubEmbedding()

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _service(self, **overrides: Any) -> MemoryService:
        cfg = MemoryServiceConfig(
            enabled=True,
            data_dir=self.root,
            model_name="audit-model",
            model_dim=4,
            admin_enabled=False,
            **overrides,
        )
        return MemoryService(
            cfg, store=self.store, index=self.index, embedding=self.embedding
        )

    async def test_next_job_retry_reports_immediate_pending_jobs(self) -> None:
        self.assertIsNone(self.store.next_job_retry())

        delayed = self.store.enqueue_job(JobKind.EXTRACT, "s#1").job
        self.store.claim_jobs(limit=1, now=100.0)
        failed = self.store.fail_job(delayed.job_id, error_code="tmp", now=100.0)
        self.assertEqual(self.store.next_job_retry(), failed.next_attempt_at)

        immediate = self.store.enqueue_job(JobKind.EMBED, "fact-1").job
        self.assertEqual(self.store.next_job_retry(), 0.0)

        self.store.complete_job(immediate.job_id)
        self.assertEqual(self.store.next_job_retry(), failed.next_attempt_at)

        self.store.complete_job(delayed.job_id)
        self.assertIsNone(self.store.next_job_retry())

    async def test_idle_retry_extract_derived_embed_jobs_drain_without_stranding(self) -> None:
        from nonebot_plugin_acp.memory import store as store_module

        clock = [100.0]

        class _FlakyExtractor:
            def __init__(self) -> None:
                self.calls = 0

            async def extract(self, *, summary: str, scope: str) -> Any:
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("transient_extract_failure")
                return {
                    "facts": [
                        {
                            "text": f"派生事实 {idx}",
                            "kind": "person",
                            "subject_id": "u:10001",
                            "confidence": 0.9,
                            "sources": [f"m:{idx}"],
                        }
                        for idx in range(1, 4)
                    ]
                }

        extractor = _FlakyExtractor()
        self.store.record_summary(
            "sess-retry", 1, logical_scope=SCOPE_A, content="m:1 m:2 m:3 摘要正文"
        )
        service = MemoryService(
            MemoryServiceConfig(
                enabled=True,
                data_dir=self.root,
                model_name="audit-model",
                model_dim=4,
                admin_enabled=False,
            ),
            store=self.store,
            index=self.index,
            embedding=self.embedding,
            extractor=extractor,
            clock=lambda: clock[0],
        )

        old_base = store_module._RETRY_BASE_SECONDS
        store_module._RETRY_BASE_SECONDS = 0.05
        try:
            await service.start()
            try:
                # 启动恢复第一次抽取失败，进入退避等待。
                self.assertEqual(extractor.calls, 1)
                self.assertEqual(self.store.stats().active, 0)

                clock[0] = 100.06
                done = await _wait_until(
                    lambda: (
                        self.store.stats().indexed == 3
                        and self.store.job_counts().get(JobStatus.PENDING, 0) == 0
                    ),
                    timeout=2.0,
                )
                self.assertTrue(done, f"派生 EMBED 任务滞留：{self.store.list_jobs()}")
                self.assertEqual(len(self.index.points), 3)
            finally:
                await service.stop()
        finally:
            store_module._RETRY_BASE_SECONDS = old_base

    async def test_overflow_pending_embed_and_delete_jobs_auto_drain(self) -> None:
        service = self._service()
        await service.start()
        try:
            # 15 条活跃事实超过单批上限 8：调用一次 process_jobs(limit=8) 后，
            # 剩余 7 条 EMBED 任务必须由写循环自动续排完成，而不是永久滞留。
            fact_ids = [
                self.store.add_fact(_draft(f"超批嵌入事实 {i}", message_id=f"m:{i}")).fact.fact_id
                for i in range(1, 16)
            ]
            first_batch = await service.process_jobs(limit=8)
            self.assertEqual(first_batch["done"], 8)

            embedded = await _wait_until(
                lambda: (
                    self.store.stats().indexed == 15
                    and self.store.job_counts().get(JobStatus.PENDING, 0) == 0
                ),
                timeout=2.0,
            )
            self.assertTrue(embedded, f"超批 EMBED 滞留：{self.store.job_counts()}")
            self.assertEqual(len(self.index.points), 15)

            # 批量退库产生 12 条 DELETE 任务：单批处理 4 条后，其余 8 条自动排空。
            self.store.retract_facts(fact_ids[:12], reason="cleanup")
            del_batch = await service.process_jobs(limit=4)
            self.assertEqual(del_batch["done"], 4)

            deleted = await _wait_until(
                lambda: (
                    len(self.index.points) == 3
                    and self.store.job_counts().get(JobStatus.PENDING, 0) == 0
                ),
                timeout=2.0,
            )
            self.assertTrue(deleted, f"超批 DELETE 滞留：{self.store.job_counts()}")
        finally:
            await service.stop()

    async def test_unclaimable_immediate_retry_backs_off_instead_of_spinning(self) -> None:
        class _UnclaimableStore:
            def claim_jobs(self, *, limit: int = 5, now: float | None = None) -> list[Any]:
                return []

            def next_job_retry(self) -> float | None:
                return 0.0

        clock = [500.0]
        service = MemoryService(
            MemoryServiceConfig(enabled=True, data_dir=self.root, admin_enabled=False),
            store=_UnclaimableStore(),
            index=self.index,
            embedding=self.embedding,
            clock=lambda: clock[0],
        )
        counts, retry_at = service._process_jobs_sync(8)
        self.assertEqual(counts, {"done": 0, "failed": 0, "skipped": 0})
        self.assertIsNotNone(retry_at)
        self.assertGreater(retry_at, clock[0])


class LargeWindowSourceCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_source_catalog_chunks_over_512_and_over_999_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            msg_store = MessageStore(Path(tmp) / "messages.db")
            self.addCleanup(msg_store.close)
            refs_a: list[str] = []
            refs_b: list[str] = []
            for idx in range(1050):
                mid = msg_store.append(
                    BufferedMessage(
                        ts=1000 + idx,
                        adapter="milky",
                        group_id="20001",
                        user_id="10001",
                        nickname="u",
                        content=f"短消息{idx}",
                        origin=MessageOrigin.human(),
                    )
                )
                refs_a.append(f"m:{mid}")
            for idx in range(30):
                mid = msg_store.append(
                    BufferedMessage(
                        ts=3000 + idx,
                        adapter="milky",
                        group_id="20002",
                        user_id="10002",
                        nickname="v",
                        content=f"他群消息{idx}",
                        origin=MessageOrigin.human(),
                    )
                )
                refs_b.append(f"m:{mid}")

            catalog = source_catalog(msg_store, [*refs_a, *refs_b, "m:999999"], SCOPE_A)
            self.assertEqual(len(catalog), 1050)
            self.assertEqual(set(catalog), set(refs_a))
            for ref in refs_b:
                self.assertNotIn(ref, catalog)

    async def test_extraction_pipeline_accepts_facts_in_600_ref_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            msg_store = MessageStore(root / "messages.db")
            self.addCleanup(msg_store.close)
            mem_store = MemoryStore(root / "facts.db")
            self.addCleanup(mem_store.close)

            mids: list[int] = []
            for idx in range(600):
                mid = msg_store.append(
                    BufferedMessage(
                        ts=1000 + idx,
                        adapter="milky",
                        group_id="20001",
                        user_id="10001",
                        nickname="u",
                        content=f"嗯{idx}",
                        origin=MessageOrigin.human(),
                    )
                )
                assert mid is not None
                mids.append(mid)

            summary_text = "\n".join(f"m:{mid} 嗯{idx}" for idx, mid in enumerate(mids))
            summary = mem_store.record_summary(
                "sess-big", 1, logical_scope=SCOPE_A, content=summary_text
            ).summary

            class _Extractor:
                async def extract(self, *, summary: str, scope: str) -> Any:
                    return {
                        "facts": [
                            {
                                "text": "阿明在长窗口里确认了偏好",
                                "kind": "preference",
                                "subject_id": "u:10001",
                                "confidence": 0.92,
                                "sources": [f"m:{mids[0]}", f"m:{mids[-1]}"],
                            }
                        ]
                    }

            pipe = ExtractionPipeline(
                mem_store,
                _Extractor(),
                source_resolver=lambda refs, scope: source_catalog(msg_store, refs, scope),
            )
            report = await pipe.process(summary)
            self.assertEqual(report.quarantined, ())
            self.assertEqual(report.created, 1)
            self.assertEqual(mem_store.stats().active, 1)
            self.assertEqual(mem_store.stats().quarantined, 0)


class SingleWriterAndRebuildRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = MemoryStore(self.root / "facts.db")
        self.embedding = _StubEmbedding()

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    async def test_capacity_cleanup_serializes_with_writes_and_waits_before_stop_close(self) -> None:
        index = _StubIndex()
        service = MemoryService(
            MemoryServiceConfig(
                enabled=True,
                data_dir=self.root,
                model_name="audit-model",
                model_dim=4,
                admin_enabled=False,
                soft_cleanup_threshold=2,
                hard_capacity_limit=10,
                write_timeout=5.0,
            ),
            store=self.store,
            index=index,
            embedding=self.embedding,
        )
        await service.start()

        f1 = self.store.add_fact(_draft("群事件一", kind=FactKind.GROUP_EVENT, subject=None, message_id="m:1")).fact
        f2 = self.store.add_fact(_draft("群事件二", kind=FactKind.GROUP_EVENT, subject=None, message_id="m:2")).fact
        f3 = self.store.add_fact(_draft("人物事实三", kind=FactKind.PERSON, message_id="m:3")).fact
        self.assertEqual(self.store.active_count(), 3)

        active = 0
        peak = 0
        guard = threading.Lock()
        cleanup_entered = threading.Event()
        cleanup_release = threading.Event()
        cleanup_done_at: list[float] = []

        orig_cleanup = service._capacity_cleanup_sync
        orig_retract = service._retract_sync

        def wrapped_cleanup(exempt_scopes: tuple[str, ...], now: float | None) -> dict[str, Any]:
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            cleanup_entered.set()
            cleanup_release.wait(3.0)
            try:
                return orig_cleanup(exempt_scopes, now)
            finally:
                cleanup_done_at.append(time.monotonic())
                with guard:
                    active -= 1

        def wrapped_retract(fact_id: str, *, reason: str | None) -> Any:
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            try:
                return orig_retract(fact_id, reason=reason)
            finally:
                with guard:
                    active -= 1

        service._capacity_cleanup_sync = wrapped_cleanup  # type: ignore[method-assign]
        service._retract_sync = wrapped_retract  # type: ignore[method-assign]

        # 1) 并发跑容量整理与 retract：单写队列必须严格串行（peak == 1）。
        self.assertTrue(service.schedule_capacity_cleanup())
        self.assertTrue(await _wait_until(cleanup_entered.is_set))
        retract_task = asyncio.create_task(service.retract(f3.fact_id, reason="manual"))
        await asyncio.sleep(0.03)
        self.assertFalse(retract_task.done(), "容量整理在途时，其它写操作必须排队等待")
        cleanup_release.set()
        await service.wait_capacity_cleanup()
        await retract_task
        self.assertEqual(peak, 1)

        # 2) 容量整理在途时调用 stop()：必须等在途整理完成后再关闭索引。
        self.store.add_fact(_draft("群事件四", kind=FactKind.GROUP_EVENT, subject=None, message_id="m:4"))
        self.store.add_fact(_draft("群事件五", kind=FactKind.GROUP_EVENT, subject=None, message_id="m:5"))
        cleanup_entered.clear()
        cleanup_release.clear()
        cleanup_done_at.clear()

        self.assertTrue(service.schedule_capacity_cleanup())
        self.assertTrue(await _wait_until(cleanup_entered.is_set))
        releaser = threading.Timer(0.15, cleanup_release.set)
        releaser.daemon = True
        releaser.start()
        try:
            await service.stop()
        finally:
            releaser.cancel()
            cleanup_release.set()

        self.assertTrue(index.closed)
        self.assertIsNotNone(index.close_at)
        self.assertEqual(len(cleanup_done_at), 1)
        self.assertGreaterEqual(index.close_at, cleanup_done_at[0])

    async def test_slow_reindex_clears_index_error_even_after_caller_timeout(self) -> None:
        index = _StubIndex(fail_ensure=RuntimeError("corrupt_state"), rebuild_delay=0.18)
        service = MemoryService(
            MemoryServiceConfig(
                enabled=True,
                data_dir=self.root,
                model_name="audit-model",
                model_dim=4,
                admin_enabled=False,
                write_timeout=0.05,
            ),
            store=self.store,
            index=index,
            embedding=self.embedding,
        )
        await service.start()
        try:
            self.assertEqual(service.index_error, "RuntimeError")
            self.store.add_fact(_draft("慢重建事实一", message_id="m:10"))

            with self.assertRaises(asyncio.TimeoutError):
                await service.reindex()

            recovered = await _wait_until(lambda: index.rebuild_finished.is_set(), timeout=2.0)
            self.assertTrue(recovered)
            # 给写线程收尾赋值一个极短时间窗口。
            cleared = await _wait_until(lambda: service.index_error is None, timeout=1.0)
            self.assertTrue(cleared, "慢速 reindex 切换成功后不得永久滞留降级态")
            self.assertEqual((await service.status())["index"]["state"], "ready")
        finally:
            await service.stop()

    async def test_slow_maintain_rebuild_clears_index_error_even_after_caller_timeout(self) -> None:
        index = _StubIndex(fail_ensure=RuntimeError("corrupt_state"), rebuild_delay=0.18)
        service = MemoryService(
            MemoryServiceConfig(
                enabled=True,
                data_dir=self.root,
                model_name="audit-model",
                model_dim=4,
                admin_enabled=False,
                write_timeout=0.05,
            ),
            store=self.store,
            index=index,
            embedding=self.embedding,
        )
        await service.start()
        try:
            self.assertEqual(service.index_error, "RuntimeError")
            fact = self.store.add_fact(_draft("维护慢重建事实", message_id="m:11")).fact

            with self.assertRaises(asyncio.TimeoutError):
                await service.maintain("rebuild")

            recovered = await _wait_until(lambda: service.index_error is None, timeout=2.0)
            self.assertTrue(recovered, "慢速 maintain(rebuild) 切换成功后不得滞留降级态")
            self.assertEqual((await service.status())["index"]["state"], "ready")
            self.assertIsNotNone(self.store.get_fact(fact.fact_id).indexed_at)
            self.assertEqual(self.store.list_jobs(kind=JobKind.EMBED, status=JobStatus.PENDING), [])
        finally:
            await service.stop()


class MaintenanceRebuildAndBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = MemoryStore(self.root / "facts.db")
        self.index = _StubIndex()
        self.embedding = _StubEmbedding()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_eligible_snapshot_exact_limit_not_capped_and_rebuild_marks_indexed(self) -> None:
        facts = [
            self.store.add_fact(_draft(f"边界事实 {idx}", message_id=f"m:{idx}")).fact
            for idx in range(1, 4)
        ]
        # 恰好命中 limit=3 不应误判截断；limit=2 才应判定截断。
        exact_rows, exact_capped = mt.eligible_snapshot(self.store, limit=3)
        self.assertEqual(len(exact_rows), 3)
        self.assertFalse(exact_capped)

        capped_rows, is_capped = mt.eligible_snapshot(self.store, limit=2)
        self.assertEqual(len(capped_rows), 2)
        self.assertTrue(is_capped)

        # 重建前事实均未标记 indexed_at，且有 3 条 pending EMBED 任务。
        for fact in facts:
            self.assertIsNone(self.store.get_fact(fact.fact_id).indexed_at)
        self.assertEqual(len(self.store.list_jobs(kind=JobKind.EMBED, status=JobStatus.PENDING)), 3)

        report = mt.rebuild_from_store(
            self.store,
            self.index,
            self.embedding,
            fingerprint="fp-exact",
            vector_size=4,
            eligible_limit=3,
        )
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["status"], "switched")
        self.assertFalse(report["eligible_capped"])
        self.assertEqual(report["written"], 3)
        self.assertEqual(report["indexed"], 3)

        for fact in facts:
            refreshed = self.store.get_fact(fact.fact_id)
            self.assertIsNotNone(refreshed.indexed_at)
            self.assertEqual(refreshed.embedding_fingerprint, "fp-exact")
        self.assertEqual(self.store.list_jobs(kind=JobKind.EMBED, status=JobStatus.PENDING), [])
        self.assertEqual(len(self.store.list_jobs(kind=JobKind.EMBED, status=JobStatus.DONE)), 3)


class MessageStoreThreadSafetyTests(unittest.TestCase):
    def test_concurrent_append_and_background_reads_have_zero_races(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MessageStore(Path(tmp) / "messages.db")
            self.addCleanup(store.close)

            errors: list[BaseException] = []
            written_ids: list[int] = []
            done = threading.Event()
            id_lock = threading.Lock()

            def writer() -> None:
                try:
                    for idx in range(200):
                        msg = BufferedMessage(
                            ts=1000 + idx,
                            adapter="milky",
                            group_id="20001",
                            user_id="10001",
                            nickname="writer",
                            content=f"并发写入消息 {idx}",
                            origin=MessageOrigin.human(),
                            image_urls=[f"https://example.invalid/{idx}.png"],
                            file_entries=[{"file_id": f"f{idx}", "name": f"{idx}.txt", "size": 10}],
                        )
                        mid = store.append(msg)
                        if mid is None:
                            raise AssertionError("append returned None under concurrency")
                        with id_lock:
                            written_ids.append(mid)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    done.set()

            def reader(worker_id: int) -> None:
                try:
                    while not done.is_set():
                        with id_lock:
                            sample = list(written_ids[-20:])
                        if sample:
                            targets = store.get_message_targets(sample)
                            if not targets:
                                raise AssertionError("expected targets for committed ids")
                            store.get_by_ids("milky", "20001", sample[:5])
                        store.get_recent("milky", "20001", limit=10)
                        store.get_scope_rows_after("milky", "20001", after_id=0, limit=50)
                        store.max_message_id("milky", "20001")
                        if worker_id == 0:
                            store.counts_by_scope()
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [
                threading.Thread(target=writer, daemon=True),
                *[threading.Thread(target=reader, args=(i,), daemon=True) for i in range(3)],
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15.0)
                self.assertFalse(thread.is_alive(), "线程未在时限内收尾")

            self.assertEqual(errors, [], f"并发读写出现异常：{errors}")
            self.assertEqual(len(written_ids), 200)
            self.assertEqual(store.max_message_id("milky", "20001"), written_ids[-1])


if __name__ == "__main__":
    unittest.main()
