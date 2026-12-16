"""追加滑窗单测：token 估算、纯文本回执、前缀稳定、两种截断、水位与角色序列。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

import nonebot

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init()

from nonebot_plugin_acp_judge import context_window as cw  # noqa: E402

SYSTEM = "你是群聊旁听与外审助手。"


def msg(mid: int, *, ts: int, text: str, user: str = "10001", is_bot: bool = False):
    return SimpleNamespace(
        id=mid, ts=ts, user_id=user, nickname=f"昵称{user}", content=text, is_bot=is_bot
    )


def make_window(*, max_tokens: int = 6000, keep_tokens: int = 2000, idle: float = 900.0):
    return cw.new_window(
        adapter="onebotv11",
        group_id="900001",
        system_text=SYSTEM,
        max_tokens=max_tokens,
        keep_tokens=keep_tokens,
        idle_trim_sec=idle,
    )


class EstimateTokensTests(unittest.TestCase):
    def test_empty_text_only_carries_overhead(self) -> None:
        self.assertEqual(cw.estimate_tokens(""), cw.MESSAGE_OVERHEAD_TOKENS)
        self.assertEqual(cw.estimate_tokens(None), cw.MESSAGE_OVERHEAD_TOKENS)

    def test_ascii_and_wide_characters(self) -> None:
        self.assertEqual(cw.estimate_tokens("abc"), 6 + 1)
        self.assertEqual(cw.estimate_tokens("你好"), 6 + 2)
        self.assertEqual(cw.estimate_tokens("你好abc"), 6 + 3)
        self.assertEqual(cw.estimate_tokens("a" * 10), 6 + 3)

    def test_estimate_is_stable(self) -> None:
        text = "群友在问一个具体问题，机器人可以补充信息。"
        self.assertEqual(cw.estimate_tokens(text), cw.estimate_tokens(text))


class FormattingTests(unittest.TestCase):
    def test_lines_carry_time_nickname_and_single_line_content(self) -> None:
        rows = [
            msg(1, ts=1_700_000_000_000, text="第一行\n第二行  ", user="10001"),
            msg(2, ts=1_700_000_060_000, text="", user="10002"),
        ]

        text = cw.format_messages(rows)

        lines = text.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^\[\d{2}:\d{2}\] 昵称10001: 第一行 第二行$")
        self.assertTrue(lines[1].endswith(": " + cw.EMPTY_CONTENT_PLACEHOLDER))

    def test_meaningful_chars_ignore_media_and_bots(self) -> None:
        rows = [
            msg(1, ts=1, text="[图片]"),
            msg(2, ts=2, text="[表情包] [图片]"),
            msg(3, ts=3, text="群友说了几个字"),
            msg(4, ts=4, text="bot 的话不算", is_bot=True),
        ]

        self.assertEqual(cw.meaningful_char_count(rows), len("群友说了几个字"))
        self.assertEqual(cw.meaningful_char_count([msg(1, ts=1, text="[图片]")]), 0)

    def test_decision_text_is_plain_two_line_and_json_free(self) -> None:
        text = cw.format_decision_text("interject", "话题有\"接话\"空间\n补充")

        self.assertEqual(text, 'INTERJECT\n话题有"接话"空间 补充')
        self.assertNotIn("{", text)
        self.assertEqual(cw.format_decision_text("SILENT", ""), "SILENT")

    def test_mode_turn_and_outbound_body_formatting(self) -> None:
        body = cw.format_outbound_review_body(
            "准备发送的草稿", recent_text="[10:00] 群友: 你好", media_count=1
        )
        turned = cw.format_mode_turn("出站外审", body)

        self.assertTrue(turned.startswith("[模式:出站外审]\n"))
        self.assertIn("群聊新消息：", turned)
        self.assertIn("附带媒体 1 个", turned)
        self.assertIn("准备发送的草稿", turned)


class PrefixStabilityTests(unittest.TestCase):
    def test_history_prefix_is_byte_identical_across_mixed_modes(self) -> None:
        window = make_window()
        first_text = cw.format_mode_turn("插话判定", "第一轮：群友在聊部署" * 2)
        window.prepare(first_text, now=0.0)
        window.commit(first_text, action="INTERJECT", reason="有接话空间", now=0.0)
        snapshot = window.snapshot_messages()

        second_text = cw.format_mode_turn("出站外审", "机器人拟发送消息：\n可以这样配")
        window.prepare(second_text, now=10.0)
        window.commit(second_text, action="ALLOW", reason="正常答疑", now=10.0)

        third_text = cw.format_mode_turn("退窗判定", "群友转去聊午饭了")
        window.prepare(third_text, now=20.0)
        window.commit(third_text, action="EXIT", reason="话题已偏离", now=20.0)

        grown = window.snapshot_messages()
        self.assertEqual(len(grown), len(snapshot) + 4)
        self.assertEqual(grown[: len(snapshot)], snapshot)
        self.assertEqual(grown[0]["content"], SYSTEM)
        self.assertEqual(grown[2]["content"], "INTERJECT\n有接话空间")
        self.assertEqual(grown[4]["content"], "ALLOW\n正常答疑")
        self.assertEqual(grown[6]["content"], "EXIT\n话题已偏离")

    def test_role_sequence_is_always_alternating_user_last(self) -> None:
        window = make_window()
        for index in range(4):
            text = f"第{index}轮" * 5
            window.prepare(text, now=float(index))
            window.commit(text, action="SILENT", reason="skip", now=float(index))

        messages = window.build_messages("本轮待判定")

        self.assertEqual(messages[0]["role"], "system")
        roles = [item["role"] for item in messages[1:]]
        self.assertEqual(roles[-1], "user")
        for index, role in enumerate(roles):
            self.assertEqual(role, "user" if index % 2 == 0 else "assistant")
        for left, right in zip(roles, roles[1:]):
            self.assertNotEqual(left, right)


class TrimTests(unittest.TestCase):
    def _fill(self, window: cw.GroupContextWindow, *, turns: int = 30, now: float = 0.0) -> None:
        for index in range(turns):
            text = f"第{index}轮消息" + "内容" * 30
            window.prepare(text, now=now)
            window.commit(text, action="SILENT", reason="skip", now=now)

    def test_full_window_trims_to_keep_tokens_and_keeps_newest_batch(self) -> None:
        window = make_window()
        pending = "很关键的内容" * 200
        pending_tokens = cw.estimate_tokens(pending)
        threshold = window.max_tokens - pending_tokens

        index = 0
        for _ in range(200):
            if window.chat_tokens > threshold:
                break
            text = f"第{index}轮消息" + "内容" * 30
            window.prepare(text, now=0.0)
            window.commit(text, action="SILENT", reason="skip", now=0.0)
            index += 1
        self.assertGreater(index, 10)
        self.assertGreater(window.chat_tokens + pending_tokens, window.max_tokens)

        result, trimmed = window.prepare(pending, now=100.0)

        self.assertTrue(trimmed)
        self.assertEqual(result, pending)
        self.assertLessEqual(
            window.chat_tokens + cw.estimate_tokens(result),
            window.keep_tokens,
        )
        messages = window.build_messages(result)
        self.assertEqual(messages[-1], {"role": "user", "content": pending})
        self.assertEqual(messages[1]["role"], "user")
        self.assertGreaterEqual(len(messages), 4)

    def test_idle_trim_at_900_seconds(self) -> None:
        window = make_window()
        self._fill(window, turns=25)
        before = len(window.turns)
        self.assertGreater(window.chat_tokens, window.keep_tokens)

        self.assertFalse(window.idle_due(899.0))
        self.assertTrue(window.idle_due(900.0))
        dropped = window.trim_idle(900.0)

        self.assertGreater(dropped, 0)
        self.assertLess(dropped, before)
        self.assertLessEqual(window.chat_tokens, window.keep_tokens)
        self.assertGreaterEqual(len(window.turns), 1)
        self.assertIn("第24轮消息", window.turns[-1].user_text)

    def test_idle_trim_keeps_last_turn_even_if_it_alone_exceeds_keep(self) -> None:
        window = make_window(max_tokens=6000, keep_tokens=300)
        huge = "超长一轮" * 400
        window.commit(huge, action="SILENT", reason="skip", now=0.0)

        dropped = window.trim_idle(900.0)

        self.assertEqual(dropped, 0)
        self.assertEqual(len(window.turns), 1)

    def test_prepare_trims_idle_then_appends_new_batch(self) -> None:
        window = make_window()
        self._fill(window, turns=25, now=0.0)

        result, trimmed = window.prepare("新一轮消息", now=901.0)

        self.assertTrue(trimmed)
        self.assertEqual(result, "新一轮消息")
        self.assertLessEqual(
            window.chat_tokens + cw.estimate_tokens(result),
            window.keep_tokens,
        )

    def test_configured_thresholds_really_take_effect(self) -> None:
        tight = make_window(max_tokens=3000, keep_tokens=1200, idle=60.0)
        loose = make_window(max_tokens=6000, keep_tokens=2000, idle=900.0)
        for window in (tight, loose):
            self._fill(window, turns=10)

        self.assertTrue(tight.idle_due(61.0))
        self.assertFalse(loose.idle_due(61.0))
        self.assertFalse(tight.idle_due(59.0))

        tight.trim_idle(61.0)
        self.assertLessEqual(tight.chat_tokens, 1200)

    def test_oversized_single_batch_preserves_mode_header_and_tail(self) -> None:
        window = make_window(max_tokens=512, keep_tokens=256)
        lines = [f"第{index}行：" + "内容" * 8 for index in range(80)]
        pending = cw.format_mode_turn("插话判定", "\n".join(lines))

        result, trimmed = window.prepare(pending, now=0.0)

        self.assertTrue(trimmed)
        self.assertTrue(result.startswith("[模式:插话判定]\n"))
        self.assertIn(lines[-1], result)
        self.assertLessEqual(cw.estimate_tokens(result), window.keep_tokens)
        self.assertLess(len(result.splitlines()), len(lines))

    def test_large_system_prompt_does_not_starve_chat_keep_budget(self) -> None:
        window = cw.new_window(
            adapter="milky",
            group_id="200001",
            system_text="系统提示词" * 160,
            max_tokens=1024,
            keep_tokens=512,
            idle_trim_sec=900.0,
        )
        self.assertGreater(window.system_tokens, window.keep_tokens)
        for i in range(15):
            t = f"第{i}轮讨论内容" + "聊天" * 20
            window.prepare(t, now=float(i))
            window.commit(t, action="SILENT", reason="skip", now=float(i))
        self.assertGreaterEqual(len(window.turns), 2)
        self.assertLessEqual(window.chat_tokens, 1024)
        window.trim_idle(1000.0)
        self.assertGreaterEqual(len(window.turns), 2)
        self.assertLessEqual(window.chat_tokens, 512)


class WatermarkTests(unittest.TestCase):
    def test_only_new_ids_are_selected_and_marked(self) -> None:
        window = make_window()
        rows = [
            msg(3, ts=3_000, text="第三条"),
            msg(1, ts=1_000, text="第一条"),
            msg(2, ts=2_000, text="第二条"),
        ]

        fresh = window.select_new(rows)
        self.assertEqual([m.id for m in fresh], [1, 2, 3])

        window.mark_seen(fresh[:2])
        self.assertEqual(window.last_seen_msg_id, 2)
        self.assertEqual([m.id for m in window.select_new(rows)], [3])

    def test_watermark_never_moves_backwards(self) -> None:
        window = make_window()
        window.mark_seen([msg(5, ts=5, text="a")])
        window.mark_seen([msg(2, ts=2, text="b")])

        self.assertEqual(window.last_seen_msg_id, 5)
        self.assertEqual(window.select_new([msg(5, ts=5, text="a")]), [])


if __name__ == "__main__":
    unittest.main()
