"""全局附加提示词（custom_prompt.md）单测：模板自动建档、注释剥离、缓存与严格模式排除。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import _bootstrap  # noqa: F401

from nonebot_plugin_acp.core import custom_prompt
from nonebot_plugin_acp.core.acp import prompt_blocks
from nonebot_plugin_acp.core.misc_config import MiscConfig, parse_misc_config


class CustomPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        custom_prompt.clear_cache()

    def tearDown(self) -> None:
        custom_prompt.clear_cache()

    def test_ensure_template_creates_comment_only_file_and_skips_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = MiscConfig(custom_prompt_file="")
            with patch.object(custom_prompt, "resolve_custom_dir", return_value=root):
                created = custom_prompt.ensure_custom_prompt_template(cfg)
                self.assertEqual(created, root / "custom_prompt.md")
                assert created is not None
                self.assertTrue(created.is_file())
                self.assertIn("<!--", created.read_text(encoding="utf-8"))
                # 仅包含注释模板时不注入，避免无意义占用上下文
                self.assertIsNone(custom_prompt.build_custom_prompt_block(cfg))

    def test_non_empty_content_wrapped_and_preserves_markdown_headings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "custom_prompt.md"
            path.write_text(
                custom_prompt.CUSTOM_PROMPT_TEMPLATE + "\n# 群 900001 特别规则\n- 遇异常先收日志。\n",
                encoding="utf-8",
            )
            cfg = MiscConfig(custom_prompt_file="")
            with patch.object(custom_prompt, "resolve_custom_dir", return_value=root):
                block = custom_prompt.build_custom_prompt_block(cfg)
                self.assertIsNotNone(block)
                assert block is not None
                self.assertTrue(block.startswith("<custom_prompt>\n"))
                self.assertTrue(block.endswith("\n</custom_prompt>"))
                self.assertIn("# 群 900001 特别规则", block)
                self.assertNotIn("<!--", block)

    def test_explicit_relative_path_override_and_cache_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "prompts" / "extra.md"
            target.parent.mkdir(parents=True)
            target.write_text("规则 A", encoding="utf-8")
            cfg = parse_misc_config({"custom_prompt_file": "prompts/extra.md"})
            with patch.object(custom_prompt, "resolve_custom_dir", return_value=root):
                b1 = custom_prompt.build_custom_prompt_block(cfg)
                self.assertIn("规则 A", b1 or "")
                target.write_text("规则 B（已更新）", encoding="utf-8")
                os.utime(target, (target.stat().st_atime + 2, target.stat().st_mtime + 2))
                b2 = custom_prompt.build_custom_prompt_block(cfg)
                self.assertIn("规则 B（已更新）", b2 or "")

    def test_oversized_body_warns_without_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = "规" * (custom_prompt.CUSTOM_PROMPT_WARN_CHARS + 50)
            (root / "custom_prompt.md").write_text(body, encoding="utf-8")
            cfg = MiscConfig()
            with (
                patch.object(custom_prompt, "resolve_custom_dir", return_value=root),
                patch.object(custom_prompt.logger, "warning") as warn_mock,
            ):
                block = custom_prompt.build_custom_prompt_block(cfg)
                assert block is not None
                self.assertIn(body, block)
                warn_mock.assert_called_once()

    def test_prompt_blocks_inject_custom_prompt_and_skip_in_strict_mode(self) -> None:
        snippet = "<custom_prompt>\n自定义兜底规则\n</custom_prompt>"
        with (
            patch.object(prompt_blocks, "section_reply_enabled", return_value=True),
            patch.object(prompt_blocks, "gemini_strict_mode", return_value=False),
            patch.object(prompt_blocks._builder, "sticker_feature_enabled", return_value=False),
        ):
            r_blocks = prompt_blocks.reactive(
                custom_prompt_block=snippet,
                adapter="milky",
                group_id="900001",
                self_id="800001",
                self_nickname="TestBot",
            )
            self.assertIn(snippet, r_blocks[1]["text"])
            p_blocks = prompt_blocks.passive(
                adapter="milky",
                is_private=True,
                user_id="100001",
                group_id=None,
                private_decision=True,
                custom_prompt_block=snippet,
            )
            self.assertIn(snippet, p_blocks[1]["text"])

        with (
            patch.object(prompt_blocks, "section_reply_enabled", return_value=True),
            patch.object(prompt_blocks, "gemini_strict_mode", return_value=True),
            patch.object(prompt_blocks._builder, "sticker_feature_enabled", return_value=False),
            patch.object(prompt_blocks._chat_config, "output_mode", return_value="tool"),
        ):
            s_blocks = prompt_blocks.passive(
                adapter="milky",
                is_private=True,
                user_id="100001",
                group_id=None,
                private_decision=True,
                custom_prompt_block=snippet,
            )
            self.assertNotIn("<custom_prompt>", s_blocks[1]["text"])


if __name__ == "__main__":
    unittest.main()
