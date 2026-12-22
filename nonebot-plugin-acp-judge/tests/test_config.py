"""配置加载、模板生成与防呆钳位单测（全程离线，显式路径，不碰 localstore）。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import nonebot
import yaml

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init()

from nonebot_plugin_acp_judge.config import (  # noqa: E402
    API_KEY_ENV,
    CONFIG_PATH_ENV,
    DEFAULT_EVALUATION_RUBRIC,
    DEFAULT_OUTBOUND_REVIEW_RUBRIC,
    MIN_CONTEXT_KEEP_TOKENS,
    MIN_CONTEXT_MAX_TOKENS,
    JudgeConfig,
    load_config,
    parse_config,
    render_config_yaml,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "judge_config.example.yaml"


class ConfigTemplateTests(unittest.TestCase):
    def test_example_file_equals_generator_and_parses(self) -> None:
        text = EXAMPLE.read_text(encoding="utf-8")
        self.assertEqual(text, render_config_yaml())

        doc = yaml.safe_load(text)
        self.assertIsInstance(doc, dict)
        self.assertTrue(doc["interject_enabled"])
        self.assertTrue(doc["outbound_review_enabled"])
        self.assertTrue(doc["active_exit_enabled"])
        self.assertEqual(doc["outbound_review_timeout_sec"], 3.5)
        self.assertEqual(doc["context_max_tokens"], 6000)
        self.assertEqual(doc["context_keep_tokens"], 2000)
        self.assertEqual(doc["context_idle_trim_sec"], 900)
        self.assertEqual(doc["evaluation_rubric"], "")
        self.assertEqual(doc["outbound_review_rubric"], "")
        self.assertNotIn("exit_window_rubric", doc)
        self.assertEqual(doc["api_key"], "")
        self.assertEqual(doc["reasoning_effort"], "low")
        self.assertEqual(doc["max_output_tokens"], 512)

    def test_template_comments_contain_all_default_rubrics(self) -> None:
        text = render_config_yaml()
        for rubric in (
            DEFAULT_EVALUATION_RUBRIC,
            DEFAULT_OUTBOUND_REVIEW_RUBRIC,
        ):
            for line in rubric.splitlines():
                with self.subTest(line=line[:14]):
                    self.assertIn(f"#   {line}", text)
        self.assertEqual(text.count("【建议插话】"), 1)
        self.assertEqual(text.count("【建议阻断】"), 1)
        self.assertNotIn("exit_window_rubric", text)
        self.assertNotIn("游戏", DEFAULT_EVALUATION_RUBRIC)


class ConfigLoadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "judge_config.yaml"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _dump(self, doc: dict) -> None:
        self.path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")

    def test_missing_file_writes_template_and_uses_defaults(self) -> None:
        config = load_config(self.path)

        self.assertTrue(self.path.exists())
        self.assertEqual(self.path.read_text(encoding="utf-8"), render_config_yaml())
        self.assertIsInstance(config, JudgeConfig)
        self.assertTrue(config.enabled)
        self.assertTrue(config.interject_enabled)
        self.assertTrue(config.outbound_review_enabled)
        self.assertTrue(config.active_exit_enabled)
        self.assertEqual(config.api_base_url, "https://api.openai.com/v1")
        self.assertEqual(config.api_key, "")
        self.assertEqual(config.model, "")
        self.assertEqual(config.reasoning_effort, "low")
        self.assertEqual(config.max_output_tokens, 512)
        self.assertEqual(config.outbound_review_timeout_sec, 3.5)
        self.assertEqual(config.context_max_tokens, 6000)
        self.assertEqual(config.context_keep_tokens, 2000)
        self.assertEqual(config.context_idle_trim_sec, 900.0)
        self.assertEqual(config.batch_message_threshold, 5)
        self.assertEqual(config.batch_debounce_sec, 8.0)
        self.assertEqual(config.min_judge_interval_sec, 15.0)
        self.assertEqual(config.interject_cooldown_sec, 180.0)
        self.assertEqual(config.min_meaningful_chars, 4)
        self.assertEqual(config.recent_fetch_limit, 30)
        self.assertFalse(config.is_configured())

    def test_no_write_when_disabled(self) -> None:
        load_config(self.path, write_default=False)

        self.assertFalse(self.path.exists())

    def test_env_api_key_beats_yaml_key(self) -> None:
        self._dump({"api_key": "yaml-placeholder-key", "model": "unit-model"})

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(API_KEY_ENV, None)
            from_yaml = load_config(self.path)
        self.assertEqual(from_yaml.api_key, "yaml-placeholder-key")

        with patch.dict(os.environ, {API_KEY_ENV: "env-placeholder-key"}):
            from_env = load_config(self.path)
        self.assertEqual(from_env.api_key, "env-placeholder-key")
        self.assertEqual(from_env.model, "unit-model")

    def test_env_config_path_is_used(self) -> None:
        self._dump({"model": "env-path-model"})

        with patch.dict(os.environ, {CONFIG_PATH_ENV: str(self.path)}):
            config = load_config()

        self.assertEqual(config.model, "env-path-model")

    def test_broken_yaml_falls_back_to_defaults(self) -> None:
        self.path.write_text("::: 这不是合法 YAML :::\n- [", encoding="utf-8")

        config = load_config(self.path)

        self.assertEqual(config.context_max_tokens, 6000)
        self.assertEqual(config.api_key, "")

    def test_non_mapping_top_level_falls_back(self) -> None:
        self.path.write_text("- just\n- a list\n", encoding="utf-8")

        config = load_config(self.path)

        self.assertEqual(config.batch_message_threshold, 5)

    def test_custom_context_switches_and_timing_values_take_effect(self) -> None:
        self._dump(
            {
                "interject_enabled": False,
                "reasoning_effort": " HIGH ",
                "outbound_review_enabled": False,
                "active_exit_enabled": False,
                "outbound_review_timeout_sec": 2.2,
                "context_max_tokens": 3000,
                "context_keep_tokens": 1200,
                "context_idle_trim_sec": 60,
                "batch_message_threshold": 2,
                "batch_debounce_sec": 1.5,
                "min_judge_interval_sec": 3,
                "interject_cooldown_sec": 20,
                "min_meaningful_chars": 1,
                "recent_fetch_limit": 12,
            }
        )

        config = load_config(self.path)

        self.assertFalse(config.interject_enabled)
        self.assertEqual(config.reasoning_effort, "high")
        self.assertEqual(parse_config({"reasoning_effort": ""}).reasoning_effort, "")
        self.assertFalse(config.outbound_review_enabled)
        self.assertFalse(config.active_exit_enabled)
        self.assertEqual(config.outbound_review_timeout_sec, 2.2)
        self.assertEqual(config.context_max_tokens, 3000)
        self.assertEqual(config.context_keep_tokens, 1200)
        self.assertEqual(config.context_idle_trim_sec, 60.0)
        self.assertEqual(config.batch_message_threshold, 2)
        self.assertEqual(config.batch_debounce_sec, 1.5)
        self.assertEqual(config.min_judge_interval_sec, 3.0)
        self.assertEqual(config.interject_cooldown_sec, 20.0)
        self.assertEqual(config.min_meaningful_chars, 1)
        self.assertEqual(config.recent_fetch_limit, 12)

    def test_context_tokens_are_clamped(self) -> None:
        config = parse_config(
            {"context_max_tokens": 100, "context_keep_tokens": 99999}
        )

        self.assertEqual(config.context_max_tokens, MIN_CONTEXT_MAX_TOKENS)
        self.assertLess(config.context_keep_tokens, config.context_max_tokens)
        self.assertGreaterEqual(config.context_keep_tokens, MIN_CONTEXT_KEEP_TOKENS)

        equal = parse_config({"context_max_tokens": 512, "context_keep_tokens": 512})
        self.assertEqual(equal.context_max_tokens, 512)
        self.assertEqual(equal.context_keep_tokens, 256)

        wide = parse_config({"context_max_tokens": 6000, "context_keep_tokens": 6000})
        self.assertEqual(wide.context_keep_tokens, 3000)

    def test_both_rubrics_default_and_override(self) -> None:
        default = parse_config({})
        self.assertEqual(default.effective_rubric(), DEFAULT_EVALUATION_RUBRIC)
        self.assertEqual(
            default.effective_outbound_review_rubric(), DEFAULT_OUTBOUND_REVIEW_RUBRIC
        )
        self.assertEqual(
            parse_config({"evaluation_rubric": "   "}).effective_rubric(),
            DEFAULT_EVALUATION_RUBRIC,
        )

        custom = parse_config(
            {
                "evaluation_rubric": "只回答事实性问题",
                "outbound_review_rubric": "禁止泄露密钥",
            }
        )
        self.assertEqual(custom.effective_rubric(), "只回答事实性问题")
        self.assertEqual(custom.effective_outbound_review_rubric(), "禁止泄露密钥")

    def test_is_configured_requires_all_three(self) -> None:
        base = {"api_base_url": "https://unit.invalid/v1", "model": "unit-model"}
        self.assertFalse(parse_config(base).is_configured())
        self.assertFalse(parse_config({**base, "api_key": "  "}).is_configured())
        self.assertTrue(parse_config({**base, "api_key": "unit-key"}).is_configured())


class GroupScopeTests(unittest.TestCase):
    def test_empty_enabled_groups_means_all(self) -> None:
        config = parse_config({})

        self.assertTrue(config.group_enabled("onebotv11", "900001"))
        self.assertTrue(config.group_enabled("milky", "900009"))

    def test_enabled_groups_accept_bare_and_composite(self) -> None:
        config = parse_config({"enabled_groups": ["900001", "milky:900002", "qqtpc:900004"]})

        self.assertTrue(config.group_enabled("onebotv11", "900001"))
        self.assertTrue(config.group_enabled("Milky", "900002"))
        # milky 与 onebotv11 同属 qqtpc 会话域，协议切换仍匹配
        self.assertTrue(config.group_enabled("onebotv11", "900002"))
        self.assertFalse(config.group_enabled("qq", "900002"))
        self.assertFalse(config.group_enabled("onebotv11", "900003"))
        # qqtpc:<群号> 同时匹配 milky 和 onebotv11，不匹配官方 qq
        self.assertTrue(config.group_enabled("milky", "900004"))
        self.assertTrue(config.group_enabled("onebotv11", "900004"))
        self.assertFalse(config.group_enabled("qq", "900004"))

    def test_qqtpc_domain_fallback_without_main_plugin(self) -> None:
        import builtins

        real_import = builtins.__import__

        def _block_main(name, *args, **kwargs):
            if name.startswith("nonebot_plugin_acp"):
                raise ImportError("mock main plugin missing")
            return real_import(name, *args, **kwargs)

        config = parse_config(
            {"enabled_groups": ["qqtpc:900005"], "disabled_groups": ["onebotv11:900006"]}
        )
        with patch("builtins.__import__", side_effect=_block_main):
            self.assertTrue(config.group_enabled("milky", "900005"))
            self.assertTrue(config.group_enabled("onebotv11", "900005"))
            self.assertFalse(config.group_enabled("qq", "900005"))
            self.assertFalse(config.group_enabled("milky", "900006"))

    def test_disabled_groups_win_over_enabled(self) -> None:
        config = parse_config(
            {"enabled_groups": ["900001"], "disabled_groups": ["900001"]}
        )

        self.assertFalse(config.group_enabled("onebotv11", "900001"))


if __name__ == "__main__":
    unittest.main()
