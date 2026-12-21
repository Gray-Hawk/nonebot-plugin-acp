"""ACP prompt projection: section visibility, profile guidance and media syntax."""
from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import _bootstrap  # noqa: F401
from nonebot_plugin_acp.config import plugin_config
from nonebot_plugin_acp.core import chat_config as cc, prompt_builder as pb
from nonebot_plugin_acp.core.acp import prompt_blocks


class FinalPromptTests(unittest.TestCase):
    def test_dynamic_frame_prose_uses_fullwidth_comma_without_breaking_addresses(self):
        parts = pb._assemble_media_parts('正文', [['frame1', 'frame2']], [])
        text = '\n'.join(block['text'] for block in parts if block['type'] == 'text')
        self.assertIn('第1/2帧，同一动图按时间顺序', text)
        self.assertNotIn('帧,', text)
        tool = Path(__file__).resolve().parents[1] / "nonebot_plugin_acp" / 'mcp/tools/get_message_images.py'
        self.assertNotIn('帧,同一动图按时间顺序', tool.read_text())

    def prompts(self, mode):
        from types import SimpleNamespace

        entries = [
            SimpleNamespace(id='happy_1', kind='开心', note='开心笑'),
            SimpleNamespace(id='confuse_1', kind='疑惑', note='歪头疑惑'),
        ]
        library = type('Library', (), {
            'entries': lambda self: entries,
            'kinds': lambda self: ['开心', '疑惑'],
        })()
        with patch.object(plugin_config, "agent_acp_backend", mode), \
                patch.object(cc, "output_mode", return_value="section"), \
                patch.object(pb, 'sticker_feature_enabled', return_value=True), \
                patch.object(pb, 'default_sticker_library', return_value=library):
            return {
                'private': "\n\n".join(block["text"] for block in prompt_blocks.passive(
                    adapter='onebotv11', is_private=True, user_id='u1', group_id=None,
                    private_decision=True,
                    custom_prompt_block='<custom_prompt>\n私聊兜底规则\n</custom_prompt>',
                )),
                'group': "\n\n".join(block["text"] for block in prompt_blocks.reactive(
                    custom_prompt_block='<custom_prompt>\n测试群规则\n</custom_prompt>',
                    adapter='onebotv11',
                    group_id='g1', self_id='999',
                )),
            }

    def test_final_visibility_and_mode_rules(self):
        for mode in ('standard_stdio', 'standard'):
            for scope, prompt in self.prompts(mode).items():
                with self.subTest(mode=mode, scope=scope):
                    self.assertIn('用户能看到你输出的正文', prompt)
                    self.assertIn('本轮不回答、不调用工具，只输出两行 §（静默）', prompt)
                    self.assertIn('本轮只输出两行 §（静默），不要重复回复。', prompt)
                    self.assertIn('回复尽可能简短直接：闲聊单句不分段、尽量 20 字以内；任务与问答不限字数，但用户未要求展开解释时避免长篇大论。', prompt)
                    self.assertNotRegex(prompt, r'(?m)^[%#]|[%#]$')
                    self.assertIn('not_final=true', prompt)
                    self.assertIn('继续执行轮', prompt)
                    self.assertNotIn('使用 push_message 工具', prompt)
                    self.assertIn('内容较长时按语义与段落拆分为多条正文一次发送（每份 § 闭合）：长条目逐条拆，短条目合并发，同级条目尽量保持拆分一致，条目过多时按主题归组防刷屏。', prompt)
                    self.assertIn('随后在当前 run 调用工具继续任务。', prompt)
                    if scope == 'private':
                        self.assertIn('私聊只有对方一个人，不必 @ 任何人', prompt)
                        self.assertNotIn('正文内联 @', prompt)
                    else:
                        self.assertNotIn('私聊只有对方一个人', prompt)
                        self.assertIn('`@QQ号`', prompt)
                        self.assertIn('退出门槛', prompt)
                        self.assertIn('引用后不要再手写同一个首位 @', prompt)
                    self.assertIn('直接按下方可用表情表选用，无需预览。', prompt)
                    self.assertIn('- 当前可用表情：', prompt)
                    self.assertIn('  happy_1（开心）：开心笑', prompt)
                    self.assertIn('  confuse_1（疑惑）：歪头疑惑', prompt)
                    self.assertNotIn('preview_sticker', prompt)
                    self.assertIn('<custom_prompt>', prompt)
                    self.assertIn('</custom_prompt>', prompt)
                    self.assertNotIn('普通用户个人画像', prompt)
                    self.assertIn('refs=[{"message_id": X, "idx": N}]', prompt)
                    self.assertNotIn('get_message_files ，', prompt)
                    self.assertNotIn('CQ 标记 不要修改', prompt)
                    # 正文协议：不再有可解析的 {"body": ...} 决策行（反例以 错误： 前缀出现）
                    for line in prompt.splitlines():
                        if line.lstrip().startswith('{"body"'):
                            self.fail(f'正文协议残留 JSON 决策行: {line!r}')

    def test_chinese_prose_punctuation_protects_technical_examples(self):
        for mode in ('standard_stdio', 'standard'):
            for scope, prompt in self.prompts(mode).items():
                with self.subTest(mode=mode, scope=scope):
                    self.assertNotIn('「', prompt)
                    self.assertNotIn('」', prompt)
                    # 技术片段按字节保护，不把 JSON／CQ／路径／消息地址纳入中文标点。
                    masked = re.sub(r'`[^`]*`|\[[^\]\n]*\]|\{[^\n]*\}|<[^>]*>|\(引用 昵称\(id\): …\)|X: \.\.\.Y\.\.\.|\bm:[^\s，。；]*|/test/[^\s。]+', '', prompt)
                    self.assertNotRegex(masked, r'[\u4e00-\u9fff][,;:?!()]|[,;:?!()][\u4e00-\u9fff]')


if __name__ == '__main__':
    unittest.main()
