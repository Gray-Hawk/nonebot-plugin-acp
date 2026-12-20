"""长期记忆召回纯逻辑测试（先 RED 后 GREEN）。

被测模块：``memory/recall.py``（FTS＋向量 RRF、二次过滤、空置门、预算与注入块）。
本文件刻意不依赖 ``nonebot``、``store``、``models``：召回应是可离线单测的纯函数，
输入用简单 dataclass／dict，便于后续接线。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "nonebot_plugin_acp" / "memory" / "recall.py"
MODULE_NAME = "nonebot_plugin_acp.memory.recall"

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def _load_recall():
    """按文件路径加载，绕开包 __init__（避免把 nonebot 拉进纯逻辑测试）。"""
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]
    if not MODULE_PATH.is_file():
        raise RuntimeError(f"召回模块不存在：{MODULE_PATH}")
    spec = importlib.util.spec_from_file_location(MODULE_NAME, MODULE_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - 环境异常
        raise RuntimeError(f"无法为 {MODULE_PATH} 建立模块规格")
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


recall_mod = _load_recall()

FactRecord = recall_mod.FactRecord
SourceRecord = recall_mod.SourceRecord
VectorHit = recall_mod.VectorHit
FtsHit = recall_mod.FtsHit
RecallPolicy = recall_mod.RecallPolicy
DEFAULT_POLICY = recall_mod.DEFAULT_POLICY
recall = recall_mod.recall

# 只测排序、不看门的用例使用宽松策略，把空置门单独测。
PERMISSIVE = RecallPolicy(
    top_k=5,
    char_budget=2000,
    vector_floor=0.0,
    vector_only_floor=0.0,
    hybrid_fts_floor=0.0,
    fts_strong_score=0.0,
    fts_lexical_strong=0.0,
    fts_vector_floor=0.0,
)


def src(mid: str, scope: str = "group:100", ts: str = "2026-11-20 10:00", **kw):
    return SourceRecord(message_id=mid, scope=scope, source_ts=ts, **kw)


def fact(fid: str, text: str = "阿明喜欢喝冰美式", *, scope: str = "group:100",
         subject_name: str = "阿明", subject_id: str = "u1", **kw):
    kw.setdefault("kind", "person_fact")
    kw.setdefault("valid_from", "2026-11-20")
    kw.setdefault("indexed_at", "2026-11-20T10:05:00+08:00")
    sources = kw.pop("sources", None)
    if sources is None:
        sources = (src("m:12345", scope=scope),)
    return FactRecord(
        fact_id=fid,
        scope=scope,
        text=text,
        subject_name=subject_name,
        subject_id=subject_id,
        sources=tuple(sources),
        **kw,
    )


class RecallCase(unittest.TestCase):
    def run_recall(self, query: str, facts, vector=(), fts=(), *, scope: str = "group:100",
                   policy=None, now: datetime = NOW):
        return recall(
            query,
            scope=scope,
            facts={f.fact_id: f for f in facts} if not isinstance(facts, dict) else facts,
            vector_hits=list(vector),
            fts_hits=list(fts),
            policy=policy or PERMISSIVE,
            now=now,
        )


class TestFusion(RecallCase):
    def test_vector_and_fts_fuse_by_rrf(self):
        """两路命中按 RRF 融合：双路都命中的事实排第一。"""
        facts = [
            fact("a", "阿明喜欢喝冰美式"),
            fact("b", "阿明喜欢喝拿铁"),
            fact("c", "冰美式是我们群的口味"),
        ]
        result = self.run_recall(
            "冰美式 阿明",
            facts,
            vector=[VectorHit("a", 0.80), VectorHit("b", 0.79)],
            fts=[FtsHit("a", 0.90), FtsHit("c", 0.88)],
        )
        self.assertEqual(result.reason, "ok")
        self.assertEqual(result.facts[0].fact_id, "a")
        # a 在两个通道都排第一：1/(k+1) + 1/(k+1)
        self.assertAlmostEqual(result.facts[0].fused_score, 2.0 / 61.0, places=9)
        # b 只在向量通道且排第二：1/(k+2)；RRF 必须对名次敏感，
        # 写成 1/(k+1) 会退化成“只看到没看到”的二元投票。
        self.assertAlmostEqual(result.facts[1].fused_score, 1.0 / 62.0, places=9)
        self.assertEqual({f.fact_id for f in result.facts}, {"a", "b", "c"})

    def test_rrf_k_is_configurable(self):
        facts = [fact("a")]
        result = self.run_recall(
            "冰美式",
            facts,
            vector=[VectorHit("a", 0.9)],
            fts=[FtsHit("a", 0.9)],
            policy=RecallPolicy(top_k=5, char_budget=2000, rrf_k=10, vector_floor=0.0,
                                fts_strong_score=0.0, fts_lexical_strong=0.0),
        )
        self.assertAlmostEqual(result.facts[0].fused_score, 2.0 / 11.0, places=9)

    def test_duplicate_candidates_collapse_to_one_fact(self):
        """同一 fact_id 在同通道重复、跨通道重复，都只出一条。"""
        facts = [fact("a")]
        result = self.run_recall(
            "冰美式",
            facts,
            vector=[VectorHit("a", 0.70), VectorHit("a", 0.50)],
            fts=[FtsHit("a", 0.60), FtsHit("a", 0.40)],
        )
        self.assertEqual(len(result.facts), 1)
        only = result.facts[0]
        self.assertAlmostEqual(only.fused_score, 2.0 / 61.0, places=9)
        self.assertEqual(only.vector_similarity, 0.70)
        self.assertEqual(only.fts_score, 0.60)

    def test_ordering_is_deterministic_on_ties(self):
        facts = [fact("c"), fact("b"), fact("a")]
        result = self.run_recall(
            "冰美式",
            facts,
            vector=[VectorHit("c", 0.5), VectorHit("b", 0.5), VectorHit("a", 0.5)],
        )
        self.assertEqual([f.fact_id for f in result.facts], ["a", "b", "c"])

    def test_channel_depth_truncates_long_tail(self):
        facts = [fact(f"f{i}", f"冰美式条目{i}") for i in range(6)]
        policy = RecallPolicy(top_k=5, char_budget=2000, channel_depth=2, vector_floor=0.0,
                              fts_strong_score=0.0, fts_lexical_strong=0.0)
        result = self.run_recall(
            "冰美式",
            facts,
            vector=[VectorHit(f"f{i}", 0.9 - i * 0.01) for i in range(6)],
            policy=policy,
        )
        self.assertEqual([f.fact_id for f in result.facts], ["f0", "f1"])


class TestNoAnswerGate(RecallCase):
    def test_low_relevance_candidates_empty_out(self):
        """RRF 排得出名次，但没有一路够强：必须空置。"""
        facts = [
            fact("a", "阿明喜欢喝冰美式", subject_name="阿明"),
            fact("b", "今天天气不错"),
        ]
        result = self.run_recall(
            "基金 定投 收益率",
            facts,
            vector=[VectorHit("a", 0.30), VectorHit("b", 0.29)],
            fts=[FtsHit("a", 0.42), FtsHit("b", 0.40)],
        )
        self.assertEqual(result.facts, ())
        self.assertEqual(result.block, "")
        self.assertEqual(result.reason, "below_relevance_floor")

    def test_strong_fts_match_admits_when_vector_meets_floor_or_degraded(self):
        """FTS 强命中在向量过保底（0.50）或向量通道缺席降级时入选，低向量撞字被拦截。"""
        facts = [fact("a", "阿明喜欢喝冰美式加双份浓缩")]
        # 向量通道正常但语义过低（0.10 < 0.50）：防止纯词面巧合误召
        blocked = self.run_recall(
            "冰美式 双份",
            facts,
            vector=[VectorHit("a", 0.10)],
            fts=[FtsHit("a", 0.80)],
            policy=DEFAULT_POLICY,
        )
        self.assertEqual(blocked.facts, ())
        self.assertEqual(blocked.reason, "below_relevance_floor")

        # 向量过保底（0.50）且 FTS 强命中：入选
        admitted = self.run_recall(
            "冰美式 双份",
            facts,
            vector=[VectorHit("a", 0.50)],
            fts=[FtsHit("a", 0.80)],
            policy=DEFAULT_POLICY,
        )
        self.assertEqual(admitted.reason, "ok")
        self.assertEqual([f.fact_id for f in admitted.facts], ["a"])

        # 向量通道缺席（降级 FTS-only）：豁免向量保底，FTS 强命中入选
        degraded = self.run_recall(
            "冰美式 双份",
            facts,
            vector=[],
            fts=[FtsHit("a", 0.80)],
            policy=DEFAULT_POLICY,
        )
        self.assertEqual(degraded.reason, "ok")
        self.assertEqual([f.fact_id for f in degraded.facts], ["a"])

    def test_high_fts_score_without_lexical_overlap_is_not_strong(self):
        """索引分高但回读正文不含查询词：不算强命中，不能单独过门。"""
        facts = [fact("a", "阿明喜欢喝冰美式")]
        result = self.run_recall(
            "基金 定投",
            facts,
            vector=[VectorHit("a", 0.52)],
            fts=[FtsHit("a", 0.90)],
            policy=DEFAULT_POLICY,
        )
        self.assertEqual(result.facts, ())
        self.assertEqual(result.reason, "below_relevance_floor")

    def test_split_vector_gate_distinguishes_solo_and_hybrid_hits(self):
        """双档门控：纯向量需 >=0.70，双路共振（fts>=0.30 且 vector>=0.60）放行。"""
        facts = [fact("a", "阿明喜欢喝冰美式")]
        # 纯向量 0.55 / 0.65 被拦
        for score in (0.55, 0.65):
            with self.subTest(solo_score=score):
                blocked = self.run_recall(
                    "冰美式", facts, vector=[VectorHit("a", score)], policy=DEFAULT_POLICY
                )
                self.assertEqual(blocked.facts, ())
                self.assertEqual(blocked.reason, "below_relevance_floor")

        # 纯向量 0.70 直通
        solo_ok = self.run_recall(
            "冰美式", facts, vector=[VectorHit("a", 0.70)], policy=DEFAULT_POLICY
        )
        self.assertEqual([f.fact_id for f in solo_ok.facts], ["a"])

        # 双路共振：vector=0.60 且 fts=0.30 放行；fts=0.20 不足则被拦
        weak_fts = self.run_recall(
            "冰美式",
            facts,
            vector=[VectorHit("a", 0.60)],
            fts=[FtsHit("a", 0.20)],
            policy=DEFAULT_POLICY,
        )
        self.assertEqual(weak_fts.facts, ())
        self.assertEqual(weak_fts.reason, "below_relevance_floor")

        hybrid_ok = self.run_recall(
            "冰美式",
            facts,
            vector=[VectorHit("a", 0.60)],
            fts=[FtsHit("a", 0.30)],
            policy=DEFAULT_POLICY,
        )
        self.assertEqual([f.fact_id for f in hybrid_ok.facts], ["a"])

    def test_empty_query_returns_empty(self):
        facts = [fact("a")]
        result = self.run_recall("   ", facts, vector=[VectorHit("a", 0.9)])
        self.assertEqual(result.facts, ())
        self.assertEqual(result.block, "")
        self.assertEqual(result.reason, "empty_query")

    def test_no_candidates_returns_empty(self):
        facts = [fact("a")]
        result = self.run_recall("冰美式", facts)
        self.assertEqual(result.reason, "no_candidates")
        self.assertEqual(result.block, "")


class TestHardFilters(RecallCase):
    def assert_dropped(self, result, fact_id: str, reason: str):
        pairs = {(d.fact_id, d.reason) for d in result.dropped}
        self.assertIn((fact_id, reason), pairs)
        self.assertNotIn(fact_id, [f.fact_id for f in result.facts])

    def test_cross_scope_fact_is_dropped(self):
        facts = [fact("a", scope="group:200")]
        result = self.run_recall("冰美式", facts, vector=[VectorHit("a", 0.9)])
        self.assertEqual(result.facts, ())
        self.assertEqual(result.reason, "all_filtered")
        self.assert_dropped(result, "a", "scope_mismatch")

    def test_cross_scope_index_hit_is_dropped(self):
        facts = [fact("a")]
        result = self.run_recall("冰美式", facts, vector=[VectorHit("a", 0.9, scope="group:200")])
        self.assert_dropped(result, "a", "scope_mismatch")
        self.assertEqual(result.block, "")

    def test_cross_scope_source_is_dropped(self):
        facts = [fact("a", sources=(src("m:1", scope="group:200"),))]
        result = self.run_recall("冰美式", facts, vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "source_scope_mismatch")

    def test_retracted_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", status="retracted")],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "status_not_active")

    def test_quarantined_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", status="quarantined")],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "status_not_active")

    def test_superseded_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", superseded_by="b")],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "superseded")

    def test_expired_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", valid_to="2026-11-27")],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "expired")

    def test_valid_to_today_is_still_valid(self):
        result = self.run_recall("冰美式", [fact("a", valid_to="2026-11-28")],
                                 vector=[VectorHit("a", 0.9)])
        self.assertEqual([f.fact_id for f in result.facts], ["a"])

    def test_not_yet_valid_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", valid_from="2026-12-05")],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "not_yet_valid")

    def test_unparsable_validity_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", valid_to="下个月")],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "invalid_validity")

    def test_missing_sources_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", sources=())],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "missing_sources")

    def test_source_without_message_id_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", sources=(src(""),))],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "source_incomplete")

    def test_unindexed_fact_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", indexed_at="")],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "not_indexed")

    def test_unknown_fact_id_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a")], vector=[VectorHit("ghost", 0.95)])
        self.assert_dropped(result, "ghost", "unknown_fact")
        self.assertEqual(result.block, "")

    def test_blank_fact_text_is_dropped(self):
        result = self.run_recall("冰美式", [fact("a", text="   ")],
                                 vector=[VectorHit("a", 0.9)])
        self.assert_dropped(result, "a", "empty_text")

    def test_one_bad_fact_does_not_sink_the_rest(self):
        facts = [fact("a", status="retracted"), fact("b")]
        result = self.run_recall("冰美式", facts, vector=[VectorHit("a", 0.9), VectorHit("b", 0.8)])
        self.assertEqual([f.fact_id for f in result.facts], ["b"])
        self.assertEqual(result.reason, "ok")


class TestLimits(RecallCase):
    def test_top_k_limits_facts(self):
        facts = [fact(f"f{i}", f"冰美式条目{i}") for i in range(6)]
        result = self.run_recall(
            "冰美式",
            facts,
            vector=[VectorHit(f"f{i}", 0.9 - i * 0.01) for i in range(6)],
            policy=RecallPolicy(top_k=3, char_budget=2000, vector_floor=0.0,
                                fts_strong_score=0.0, fts_lexical_strong=0.0),
        )
        self.assertEqual(len(result.facts), 3)

    def test_top_k_zero_disables_recall(self):
        result = self.run_recall("冰美式", [fact("a")], vector=[VectorHit("a", 0.9)],
                                 policy=RecallPolicy(top_k=0))
        self.assertEqual(result.reason, "disabled")
        self.assertEqual(result.block, "")

    def test_char_budget_skips_oversized_line_but_keeps_small_one(self):
        long_text = "很长的事实" * 20
        facts = [fact("a", long_text), fact("b", "短事实")]
        result = self.run_recall(
            "冰美式",
            facts,
            vector=[VectorHit("a", 0.9), VectorHit("b", 0.8)],
            policy=RecallPolicy(top_k=5, char_budget=60, vector_floor=0.0,
                                fts_strong_score=0.0, fts_lexical_strong=0.0),
        )
        self.assertTrue(len(result.block) <= 60)
        self.assertEqual([f.fact_id for f in result.facts], ["b"])
        self.assertIn(("a", "char_budget"), {(d.fact_id, d.reason) for d in result.dropped})

    def test_max_sources_per_fact_truncates_display_only(self):
        sources = (src("m:1"), src("m:2"), src("m:3"))
        result = self.run_recall("冰美式", [fact("a", sources=sources)],
                                 vector=[VectorHit("a", 0.9)])
        only = result.facts[0]
        self.assertEqual(only.source_refs, ("m:1", "m:2"))
        self.assertIn("m:1", result.block)
        self.assertNotIn("m:3", result.block)


class TestInjectionBlock(RecallCase):
    def test_block_carries_subject_time_and_source(self):
        result = self.run_recall("冰美式", [fact("a")], vector=[VectorHit("a", 0.9)])
        block = result.block
        self.assertTrue(block.startswith(recall_mod.BLOCK_HEADER))
        self.assertIn("阿明", block)
        self.assertIn("2026-11-20", block)
        self.assertIn("m:12345", block)
        self.assertIn("喜欢喝冰美式", block)

    def test_block_has_no_internal_task_info(self):
        result = self.run_recall("冰美式", [fact("fact-0001")],
                                 vector=[VectorHit("fact-0001", 0.9)],
                                 fts=[FtsHit("fact-0001", 0.9)])
        block = result.block
        lowered = block.lower()
        for leaked in ("fact-0001", "group:100", "active", "rrf", "score", "scope",
                       "quarantine", "superseded", "job", "task", "policy", "vector"):
            self.assertNotIn(leaked, lowered, f"注入块泄露内部信息: {leaked}")
        self.assertNotIn("fact-0001", block)

    def test_time_falls_back_to_source_timestamp(self):
        sources = (src("m:1", ts="2026-11-19 21:04"),)
        result = self.run_recall("冰美式", [fact("a", sources=sources, valid_from="")],
                                 vector=[VectorHit("a", 0.9)])
        self.assertIn("2026-11-19", result.block)

    def test_group_fact_without_subject_renders_plainly(self):
        result = self.run_recall(
            "团建",
            [fact("a", "周六团建改到周日", subject_name="", subject_id="")],
            vector=[VectorHit("a", 0.9)],
        )
        self.assertIn("周六团建改到周日", result.block)
        self.assertNotIn("：周六团建", result.block)

    def test_message_id_normalization(self):
        result = self.run_recall("冰美式", [fact("a", sources=(src("12345"),))],
                                 vector=[VectorHit("a", 0.9)])
        self.assertIn("m:12345", result.block)
        self.assertNotIn("（来源 12345）", result.block)

    def test_multiline_fact_text_is_flattened(self):
        result = self.run_recall("冰美式", [fact("a", "阿明喜欢\n喝冰美式")],
                                 vector=[VectorHit("a", 0.9)])
        self.assertEqual(result.block.count("\n"), 1)  # 表头 + 一条事实

    def test_empty_result_block_is_empty_string(self):
        result = self.run_recall("冰美式", [fact("a", status="retracted")],
                                 vector=[VectorHit("a", 0.9)])
        self.assertEqual(result.block, "")
        self.assertTrue(result.is_empty)


class TestInputRobustness(RecallCase):
    def test_plain_dict_inputs_are_supported(self):
        """集成侧可能直接喂 SQLite 行（dict），不要求先构造 dataclass。"""
        facts = {
            "a": {
                "fact_id": "a",
                "scope": "group:100",
                "text": "阿明喜欢喝冰美式",
                "subject_name": "阿明",
                "valid_from": "2026-11-20",
                "indexed_at": "2026-11-20T10:05:00+08:00",
                "sources": [
                    {"message_id": "m:777", "scope": "group:100", "source_ts": "2026-11-20 10:00"}
                ],
            }
        }
        result = recall(
            "冰美式",
            scope="group:100",
            facts=facts,
            vector_hits=[{"fact_id": "a", "similarity": 0.9}],
            fts_hits=[{"fact_id": "a", "score": 0.8}],
            policy=PERMISSIVE,
            now=NOW,
        )
        self.assertEqual([f.fact_id for f in result.facts], ["a"])
        self.assertIn("m:777", result.block)
        self.assertIn("阿明", result.block)

    def test_missing_scope_refuses_to_recall(self):
        """空 scope 绝不能退化成跨域召回。"""
        result = self.run_recall("冰美式", [fact("a")], vector=[VectorHit("a", 0.9)], scope="")
        self.assertEqual(result.facts, ())
        self.assertEqual(result.reason, "invalid_scope")
        self.assertEqual(result.block, "")

    def test_broken_fact_payload_returns_empty_instead_of_raising(self):
        result = recall(
            "冰美式",
            scope="group:100",
            facts={"a": object()},
            vector_hits=[VectorHit("a", 0.9)],
            policy=PERMISSIVE,
            now=NOW,
        )
        self.assertEqual(result.facts, ())
        self.assertEqual(result.block, "")
        self.assertEqual(result.reason, "error")

    def test_none_hit_sequences_are_tolerated(self):
        result = recall("冰美式", scope="group:100", facts={}, vector_hits=None,
                        fts_hits=None, policy=PERMISSIVE, now=NOW)
        self.assertEqual(result.reason, "no_candidates")

    def test_result_is_frozen_snapshot(self):
        result = self.run_recall("冰美式", [fact("a")], vector=[VectorHit("a", 0.9)])
        with self.assertRaises(Exception):
            result.block = "tampered"  # type: ignore[misc]


class TestShortQueryGating(RecallCase):
    """短句门槛与 5～7 字收紧门控（方案 3）。"""

    SHORT_POLICY = RecallPolicy(
        min_query_chars=5,
        short_query_max_chars=7,
        short_query_vector_only_floor=0.75,
    )

    def test_below_min_query_chars_returns_query_too_short(self):
        for q in ("运行", "同步吧", "完善一下", "？！？！？！", "  a b c d  "):
            with self.subTest(query=q):
                res = self.run_recall(
                    q,
                    [fact("a", "同步运行完善一下")],
                    vector=[VectorHit("a", 0.95)],
                    fts=[FtsHit("a", 1.0)],
                    policy=self.SHORT_POLICY,
                )
                self.assertEqual(res.reason, "query_too_short")
                self.assertEqual(res.facts, ())
                self.assertEqual(res.block, "")

    def test_short_band_blocks_fts_low_vector_channel_when_vector_present(self):
        """5～7 字在向量通道健康时禁用 FTS 低向量分单通道（压掉泛词面误命中）。"""
        res = self.run_recall(
            "你理解反了！",
            [fact("a", "你理解反了的相关规则")],
            vector=[VectorHit("a", 0.55)],
            fts=[FtsHit("a", 1.0)],
            policy=self.SHORT_POLICY,
        )
        self.assertEqual(res.reason, "below_relevance_floor")
        self.assertEqual(res.facts, ())

    def test_short_band_allows_fts_only_in_degraded_mode(self):
        """向量通道缺席降级 FTS-only 时，5～7 字仍允许 FTS 强命中保底。"""
        res = self.run_recall(
            "本地git？",
            [fact("a", "本地git仓库路径说明")],
            vector=[],
            fts=[FtsHit("a", 1.0)],
            policy=self.SHORT_POLICY,
        )
        self.assertEqual(res.reason, "ok")
        self.assertEqual([f.fact_id for f in res.facts], ["a"])

    def test_short_band_raises_solo_vector_floor_to_075(self):
        """5～7 字纯向量直通下限提高至 0.75；0.72 拒放，0.75 放行。"""
        low = self.run_recall(
            "本地git？",
            [fact("a", "GitHub 仓库镜像地址")],
            vector=[VectorHit("a", 0.72)],
            policy=self.SHORT_POLICY,
        )
        self.assertEqual(low.reason, "below_relevance_floor")
        high = self.run_recall(
            "本地git？",
            [fact("a", "GitHub 仓库镜像地址")],
            vector=[VectorHit("a", 0.75)],
            policy=self.SHORT_POLICY,
        )
        self.assertEqual(high.reason, "ok")

    def test_short_band_keeps_hybrid_resonance_open(self):
        """5～7 字双路共振（FTS>=0.30 且 vec>=0.60）照常放行。"""
        res = self.run_recall(
            "反向搜打撤",
            [fact("a", "群里讨论了反向搜打撤的玩法")],
            vector=[VectorHit("a", 0.62)],
            fts=[FtsHit("a", 0.90)],
            policy=self.SHORT_POLICY,
        )
        self.assertEqual(res.reason, "ok")
        self.assertEqual([f.fact_id for f in res.facts], ["a"])

    def test_normal_length_keeps_standard_solo_and_fts_gates(self):
        """8 字以上保持原有 0.70 纯向量与 FTS 强命中单通道基线。"""
        solo = self.run_recall(
            "或者公网开放3389端口",
            [fact("a", "公网机器开放了 3389 端口")],
            vector=[VectorHit("a", 0.71)],
            policy=self.SHORT_POLICY,
        )
        self.assertEqual(solo.reason, "ok")
        fts_ok = self.run_recall(
            "公网机器开放了3389",
            [fact("a", "公网机器开放了3389端口规则")],
            vector=[VectorHit("a", 0.55)],
            fts=[FtsHit("a", 0.90)],
            policy=self.SHORT_POLICY,
        )
        self.assertEqual(fts_ok.reason, "ok")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
