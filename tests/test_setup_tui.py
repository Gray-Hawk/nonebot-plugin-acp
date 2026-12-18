"""全屏配置实用程序（setup_tui）回归测试；未安装 textual 时自动跳过。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest

from nonebot_plugin_acp import setup_cli
from nonebot_plugin_acp.core.config_templates import ENV_SPEC, FIELD_LABELS

HAS_TEXTUAL = importlib.util.find_spec("textual") is not None


@unittest.skipUnless(HAS_TEXTUAL, "textual 未安装，跳过 TUI 自动化测试")
class SetupTuiTests(unittest.IsolatedAsyncioTestCase):
    async def test_labels_layout_sections_and_check_tab_keys(self) -> None:
        from textual.widgets import Button, Input, Label, ListView, RichLog, Static

        from nonebot_plugin_acp.setup_tui import MultiSelectModal, SetupTuiApp, _FIELD_META, _fmt_val_markup

        missing = [k for k in _FIELD_META if k not in FIELD_LABELS]
        self.assertEqual(missing, [])
        for k, meta in _FIELD_META.items():
            self.assertFalse(meta["comment"].startswith("【"), f"TUI 注释不应重复带标签：{k}")

        self.assertEqual(_fmt_val_markup("user_lists.yaml", "blacklist", []), ("0 项", "val-muted"))
        self.assertEqual(_fmt_val_markup("user_lists.yaml", "known_bots", ["1"]), ("1 项", "val-norm"))
        self.assertEqual(_fmt_val_markup("user_lists.yaml", "private_allow", None), ("未配置（随默认）", "val-muted"))
        self.assertEqual(_fmt_val_markup("user_lists.yaml", "private_allow", []), ("0 项", "val-muted"))
        self.assertEqual(_fmt_val_markup(".env", "AGENT_ACP_MODEL", ""), ("未配置", "val-muted"))

        with tempfile.TemporaryDirectory() as tmp:
            bot = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            bot.mkdir()
            custom.mkdir()
            (bot / "pyproject.toml").write_text("[tool.nonebot]\nplugins = []\n", encoding="utf-8")

            app = SetupTuiApp(bot, custom)
            env_rows = app._build_file_entries(".env")
            self.assertEqual([r.left for r in env_rows if r.kind == "sep"], ["ACP 后端与连接", "反向 MCP 与目录", "长期向量记忆与辅助模型"])
            self.assertEqual(len([r for r in env_rows if r.kind not in ("sep", "action")]), len(ENV_SPEC))

            async with app.run_test(size=(120, 32)) as pilot:
                await pilot.pause()
                self.assertEqual(len(app.query("#help-title")), 0)
                self.assertFalse(app.query_one("#heading", Static).display)
                self.assertEqual(str(app.query_one("#mtab-quick", Button).label), "初始化配置")
                acts = [e.left for e in app._entries if e.kind == "action"]
                self.assertEqual(acts, ["保存", "保存并退出", "放弃并退出"])

                # 切换到初始化配置
                await pilot.press("right")
                await pilot.pause()
                self.assertEqual(app._tab_idx, 1)
                lv = app.query_one("#menu-list", ListView)
                assert lv.highlighted_child is not None
                self.assertTrue(lv.highlighted_child.has_class("-highlight"))
                q_acts = [e.left for e in app._entries if e.kind == "action"]
                self.assertIn("登记 pyproject.toml", q_acts)
                self.assertTrue(all(not a.startswith("▸") for a in q_acts))

                # 切到体检页：点击 RichLog 后 ←→ 仍可切页且按容器宽度自动换行
                await pilot.press("right")
                await pilot.press("right")
                await pilot.pause()
                self.assertEqual(app._tab_idx, 3)
                log = app.query_one("#check-log", RichLog)
                self.assertFalse(log.can_focus)
                self.assertTrue(log.wrap)
                self.assertLessEqual(log.virtual_size.width, log.size.width)
                await pilot.click("#check-log")
                await pilot.press("left")
                await pilot.pause()
                self.assertEqual(app._tab_idx, 2)

                # 进入 .env 子页：自动跳过首个 sep 行并显示面包屑
                await pilot.press("enter")
                await pilot.pause()
                self.assertTrue(app.query_one("#heading", Static).display)
                self.assertEqual(lv.index, 1)
                await pilot.press("escape")
                await pilot.pause()

                # 多选框使用 ✓ / □
                app.push_screen(MultiSelectModal("测试", [("a", "甲"), ("b", "乙")], ["a"]))
                await pilot.pause()
                self.assertIn("✓", str(app.screen.query_one("#ml-0", Label).render()))
                self.assertIn("□", str(app.screen.query_one("#ml-1", Label).render()))
                await pilot.press("space")
                await pilot.pause()
                self.assertIn("□", str(app.screen.query_one("#ml-0", Label).render()))
                await pilot.press("escape")
                await pilot.pause()

                # 输入框内 ←→ 移动光标而非切页
                await pilot.press("left")
                await pilot.pause()
                cwd_idx = next(i for i, e in enumerate(app._entries) if e.payload == (".env", "AGENT_ACP_CWD"))
                lv.index = cwd_idx
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                inp = app.screen.query_one("#in-val", Input)
                pos0 = inp.cursor_position
                await pilot.press("left")
                await pilot.pause()
                self.assertEqual(inp.cursor_position, pos0 - 1)
                self.assertEqual(app._tab_idx, 1)
                await pilot.press("escape")
                await pilot.pause()
                app.exit(0)

    async def test_scope_switch_confirmation_and_bare_id_validation(self) -> None:
        from textual.widgets import Input, ListView

        from nonebot_plugin_acp.setup_tui import SetupTuiApp

        with tempfile.TemporaryDirectory() as tmp:
            bot = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            bot.mkdir()
            custom.mkdir()
            app = SetupTuiApp(bot, custom, initial_tab="quick")
            async with app.run_test(size=(120, 32)) as pilot:
                await pilot.pause()
                self.assertEqual(app._tab_idx, 1)
                lv = app.query_one("#menu-list", ListView)
                m_idx = next(i for i, e in enumerate(app._entries) if e.payload == "master_single")
                lv.index = m_idx
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                inp = app.screen.query_one("#in-val", Input)
                inp.value = "qqtpc:10001"
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(len(app.screen_stack), 2)
                inp.value = "10001"
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app._get("user_lists.yaml", "master_users"), ["10001"])

                s_idx = next(i for i, e in enumerate(app._entries) if e.payload == "agent_scope")
                lv.index = s_idx
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                app.screen.query_one("#opt-list", ListView).index = 1  # qq
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(len(app.screen_stack), 2)
                await pilot.press("enter")  # 切换并清空
                await pilot.pause()
                self.assertEqual(app._get(".env", "AGENT_SCOPE"), "qq")
                self.assertIsNone(app._get("user_lists.yaml", "master_users"))
                self.assertEqual(app._get("user_lists.yaml", "admin_users"), [])
                app.exit(0)


class SetupCliEntrypointTests(unittest.TestCase):
    def test_plain_flag_disables_fullscreen_tui(self) -> None:
        self.assertFalse(setup_cli._should_use_fullscreen_tui(plain=True))
