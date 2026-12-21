"""全局用户主名与多别名表、抽取器自纠偏、正文按需命中与 admin.sock 接口测试。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from nonebot_plugin_acp.memory.admin import build_app
from nonebot_plugin_acp.memory.aliases import (
    ALIAS_BLOCK_HEADER_LOW,
    ALIAS_BLOCK_HEADER_VERIFIED,
    is_forbidden_auto_alias,
    match_aliases_in_text,
    render_alias_hint_block,
)
from nonebot_plugin_acp.memory.extract import (
    ExtractionContext,
    ExtractionPipeline,
    parse_extraction,
    parse_model_reply,
)
from nonebot_plugin_acp.memory.models import AliasStatus, FactSource, SummaryRecord, SummaryStatus
from nonebot_plugin_acp.memory.service import MemoryService, MemoryServiceConfig
from nonebot_plugin_acp.memory.store import MemoryStore


class _StubExtractor:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    async def extract(self, *, summary: str, scope: str) -> Any:
        return self._payload


class _FakeEmbedding:
    async def embed(self, texts):
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    async def close(self):
        return None


class _FakeIndex:
    def __init__(self) -> None:
        self.active_collection = "v1"
        self.upserted: list[str] = []
        self.deleted: list[str] = []

    def ensure_model(self, fp, dim):
        return None

    def upsert(self, record, vector):
        self.upserted.append(record["fact_id"])

    def delete(self, fact_id):
        self.deleted.append(fact_id)

    def search(self, *args, **kwargs):
        return []

    def close(self):
        return None


class AliasStoreAndRulesTests(unittest.TestCase):
    def test_forbidden_aliases_filter_roles_and_generic_terms(self) -> None:
        for bad in ("主人", "我是管理员", "群主", "大佬", "老哥", "bot", "123456", "", "a" * 30):
            self.assertTrue(is_forbidden_auto_alias(bad), bad)
        for ok in ("小鸭", "茶花", "alice", "老杰", "勒"):
            self.assertFalse(is_forbidden_auto_alias(ok), ok)

    def test_cross_window_promotion_same_group_collision_and_reject_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "facts.db")
            self.addCleanup(store.close)

            # 第 1 个窗口：候选态，尚未转正
            r1 = store.observe_alias("100002", "小鸭", window_key="s1:1", source_group="900001", evidence_ref="m:10")
            assert r1 is not None
            self.assertEqual(r1.status, AliasStatus.CANDIDATE)
            self.assertEqual(r1.confidence, "low")

            # 同一窗口复读不重复计窗
            r1_dup = store.observe_alias("100002", "小鸭", window_key="s1:1", source_group="900001", evidence_ref="m:11")
            assert r1_dup is not None
            self.assertEqual(r1_dup.status, AliasStatus.CANDIDATE)

            # 同群另一个 QQ 号也被叫“小鸭” → 判定为同群泛称冲突，拦截
            coll = store.observe_alias("999999", "小鸭", window_key="s1:2", source_group="900001", evidence_ref="m:12")
            self.assertIsNone(coll)

            # 不同群另一个 QQ 号叫同一个外号 → 允许各自记录，互不误杀
            other_group = store.observe_alias("999999", "小鸭", window_key="s2:1", source_group="900002", evidence_ref="m:13")
            self.assertIsNotNone(other_group)

            # 第 2 个独立窗口：跨窗口达标自动转正
            r2 = store.observe_alias("100002", "小鸭", window_key="s1:2", source_group="900001", evidence_ref="m:20")
            assert r2 is not None
            self.assertEqual(r2.status, AliasStatus.ACTIVE)

            # 当事人否掉后标为 rejected，后续再观察不会自动复录
            rej = store.reject_alias("100002", "小鸭", reason="当事人不喜欢", evidence_ref="m:30")
            assert rej is not None
            self.assertEqual(rej.status, AliasStatus.REJECTED)
            self.assertIsNone(
                store.observe_alias("100002", "小鸭", window_key="s1:3", source_group="900001", evidence_ref="m:31")
            )

            # 人工锁定条目，抽取器不可自动 reject
            man = store.set_alias_manual("100002", "茶花", status="active", locked=True, confidence="high")
            self.assertTrue(man.locked)
            self.assertEqual(man.confidence, "high")
            self.assertIsNone(store.reject_alias("100002", "茶花", reason="路人误报", force=False))
            still = store.get_alias("100002", "茶花")
            assert still is not None
            self.assertEqual(still.status, AliasStatus.ACTIVE)

    def test_text_matching_skips_single_char_and_marks_low_confidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "facts.db")
            self.addCleanup(store.close)

            store.upsert_user_profile("100001", primary_name="Alice", locked=True)
            store.set_alias_manual("100001", "勒", status="active", locked=True, confidence="high")
            store.upsert_user_profile("100002", primary_name="茶花", locked=True)
            store.observe_alias("100002", "小鸭", window_key="w1", self_claimed=True)
            store.set_alias_manual("100003", "mira", status="active", locked=True, confidence="high")

            aliases, profiles = store.active_aliases_for_matching()

            # 单字别名“勒”不触发正文自动命中
            self.assertEqual(match_aliases_in_text("我勒个去", aliases, profiles), [])

            # ASCII 词边界：mirage 不应命中 mira
            self.assertEqual(match_aliases_in_text("mirage 来了", aliases, profiles), [])
            m_mira = match_aliases_in_text("问一下 mira 在吗", aliases, profiles)
            self.assertEqual(len(m_mira), 1)
            block_verified = render_alias_hint_block(m_mira)
            self.assertTrue(block_verified.startswith(ALIAS_BLOCK_HEADER_VERIFIED))
            self.assertIn("已核实", block_verified)

            # 含低置信自动提取别名时抬头明确标注低置信度
            m_duck = match_aliases_in_text("小鸭今天开服吗", aliases, profiles)
            self.assertEqual(len(m_duck), 1)
            block_low = render_alias_hint_block(m_duck)
            self.assertTrue(block_low.startswith(ALIAS_BLOCK_HEADER_LOW))
            self.assertIn("小鸭 → 茶花（id=100002，自动提取／低置信）", block_low)


class AliasExtractionTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_model_reply_accepts_optional_aliases_and_rejects_extra_keys(self) -> None:
        self.assertEqual(parse_model_reply('{"facts": []}'), {"facts": []})
        self.assertEqual(parse_model_reply('{"facts": [], "aliases": []}'), {"facts": [], "aliases": []})
        with self.assertRaises(Exception):
            parse_model_reply('{"facts": [], "unknown": 1}')

    async def test_pipeline_enforces_speaker_authority_for_reject_and_self_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "facts.db")
            self.addCleanup(store.close)
            store.observe_alias("100002", "错称呼", window_key="old:1", self_claimed=True)
            store.observe_alias("100002", "小鸭", window_key="old:2", self_claimed=True)

            # 路人 888888 试图 reject 100002 的“小鸭”，应被权限校验忽略；
            # 当事人 100002 本人质疑“错称呼”并要求改叫“花花茶”，应成功拉黑并录入新称呼。
            summary_text = (
                "m:101 human u:888888: 别叫她小鸭了\n"
                "m:102 human u:100002: 别叫我错称呼，叫我花花茶就行"
            )
            payload = {
                "facts": [],
                "aliases": [
                    {
                        "action": "reject",
                        "user_id": "u:100002",
                        "alias": "小鸭",
                        "reason": "路人起哄",
                        "sources": ["m:101"],
                    },
                    {
                        "action": "reject",
                        "user_id": "u:100002",
                        "alias": "错称呼",
                        "reason": "当事人明确反对",
                        "replacement": "花花茶",
                        "sources": ["m:102"],
                    },
                ],
            }
            pipeline = ExtractionPipeline(
                store,
                _StubExtractor(payload),
                admin_ids_resolver=lambda: frozenset({"100001"}),
            )
            summary = SummaryRecord(
                session_id="sess-test",
                summary_row_id=1,
                logical_scope="qqtpc:group:900001",
                content=summary_text,
                content_sha256="abc",
                compacted_at=1000.0,
                captured_at=1000.0,
                extract_status=SummaryStatus.PENDING,
            )
            report = await pipeline.process(summary)
            self.assertEqual(report.aliases_updated, 2)

            # 路人未能删掉“小鸭”
            duck = store.get_alias("100002", "小鸭")
            assert duck is not None
            self.assertEqual(duck.status, AliasStatus.ACTIVE)

            # 当事人成功拉黑“错称呼”并生效“花花茶”
            wrong = store.get_alias("100002", "错称呼")
            assert wrong is not None
            self.assertEqual(wrong.status, AliasStatus.REJECTED)
            rep = store.get_alias("100002", "花花茶")
            assert rep is not None
            self.assertEqual(rep.status, AliasStatus.ACTIVE)

    def test_admin_can_reject_others_alias(self) -> None:
        ctx = ExtractionContext(
            scope="qqtpc:group:900001",
            summary_text="m:201 human u:100001: 别叫他那个外号",
            sources={
                "m:201": FactSource(
                    message_id="m:201",
                    scope="qqtpc:group:900001",
                    speaker_id="100001",
                )
            },
            admin_ids=frozenset({"100001"}),
        )
        plan = parse_extraction(
            {
                "facts": [],
                "aliases": [
                    {
                        "action": "reject",
                        "user_id": "u:100002",
                        "alias": "怪称呼",
                        "reason": "管理员纠正",
                        "sources": ["m:201"],
                    }
                ],
            },
            context=ctx,
        )
        self.assertEqual(len(plan.aliases), 1)
        self.assertEqual(plan.aliases[0].action, "reject")


class AdminAliasAndFactsApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_service_and_admin_endpoints_for_facts_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "long_term"
            cfg = MemoryServiceConfig(enabled=True, data_dir=data_dir, admin_enabled=False)
            svc = MemoryService(cfg, embedding=_FakeEmbedding(), index=_FakeIndex())
            await svc.start()
            try:
                app = build_app(svc)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    # 新增事实 + 分页查询
                    r_create = await client.post(
                        "/v1/facts",
                        json={
                            "scope": "qqtpc:group:900001",
                            "kind": "person",
                            "text": "茶花维护测试游戏服务器",
                            "subject_id": "100002",
                        },
                    )
                    self.assertEqual(r_create.status_code, 200)
                    self.assertTrue(r_create.json()["ok"])

                    r_list = await client.get("/v1/facts?scope=qqtpc:group:900001&status=active")
                    self.assertEqual(r_list.status_code, 200)
                    self.assertEqual(r_list.json()["data"]["total"], 1)

                    # 设置主名 + 新增别名 + 查询 + 提示块
                    r_prof = await client.post(
                        "/v1/aliases/profile",
                        json={"user_id": "100002", "primary_name": "茶花", "locked": True, "note": "测试群"},
                    )
                    self.assertEqual(r_prof.status_code, 200)
                    self.assertEqual(svc.resolve_primary_name("100002"), "茶花")

                    r_al = await client.post(
                        "/v1/aliases",
                        json={"user_id": "100002", "alias": "小鸭", "status": "active", "locked": True},
                    )
                    self.assertEqual(r_al.status_code, 200)

                    hint = await svc.build_alias_hint_block("小鸭在吗")
                    self.assertIn("小鸭 → 茶花", hint)

                    r_get_al = await client.get("/v1/aliases?user_id=100002")
                    self.assertEqual(r_get_al.status_code, 200)
                    self.assertEqual(len(r_get_al.json()["data"]["aliases"]), 1)

                    # 删除需要 confirm
                    r_del_no = await client.post("/v1/aliases/delete", json={"user_id": "100002", "alias": "小鸭"})
                    self.assertEqual(r_del_no.status_code, 400)
                    r_del_ok = await client.post(
                        "/v1/aliases/delete", json={"user_id": "100002", "alias": "小鸭", "confirm": True}
                    )
                    self.assertEqual(r_del_ok.status_code, 200)
                    self.assertTrue(r_del_ok.json()["data"]["deleted"])
            finally:
                await svc.stop()

    def test_blacklisted_user_alias_rejected_and_default_admin_ids_handles_none_master(self) -> None:
        from unittest.mock import patch

        from nonebot_plugin_acp.core import user_lists
        from nonebot_plugin_acp.memory.extract import ExtractionContext, parse_extraction
        from nonebot_plugin_acp.memory.models import FactSource
        from nonebot_plugin_acp.memory.service import MemoryService

        ctx = ExtractionContext(
            scope="qqtpc:group:1",
            summary_text="m:10 human u:500: 叫我大王",
            sources={"m:10": FactSource(message_id="m:10", scope="qqtpc:group:1", speaker_id="u:500")},
            blacklisted_ids=frozenset({"500"}),
        )
        plan = parse_extraction(
            {
                "facts": [],
                "aliases": [
                    {
                        "action": "observe",
                        "user_id": "u:500",
                        "alias": "大王",
                        "self_claimed": True,
                        "sources": ["m:10"],
                    }
                ],
            },
            context=ctx,
        )
        self.assertEqual(plan.aliases, ())

        # master_users=None 时 _default_admin_ids 仍能正确提取 admin_users
        lists = user_lists.parse_user_lists({"admin_users": ["10001"], "blacklist": ["500"]})
        self.assertIsNone(lists.master_users)
        with patch.object(user_lists, "load_user_lists", return_value=lists):
            self.assertEqual(MemoryService._default_admin_ids(), frozenset({"10001"}))
            self.assertEqual(MemoryService._default_blacklisted_ids(), frozenset({"500"}))


if __name__ == "__main__":
    unittest.main()
