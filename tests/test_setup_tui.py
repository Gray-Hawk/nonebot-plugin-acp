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
                self.assertEqual(acts, ["切换实例／自定义路径", "保存", "保存并退出", "放弃并退出"])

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

    def test_restart_required_keys_truth_table(self) -> None:
        from nonebot_plugin_acp.core.config_templates import ENV_SPEC, RESTART_REQUIRED_KEYS

        # Every .env key requires restart
        for name, _, _, _ in ENV_SPEC:
            self.assertIn((".env", name), RESTART_REQUIRED_KEYS)
        # Exact 11 YAML startup-snapshot keys require restart
        expected_yaml = {
            ("chat_config.yaml", "gemini_strict_mode"),
            ("chat_config.yaml", "output_mode"),
            ("chat_config.yaml", "active_session_ttl_sec"),
            ("misc_config.yaml", "sticker_enabled"),
            ("misc_config.yaml", "bot_name"),
            ("misc_config.yaml", "storage_db_path"),
            ("media_config.yaml", "image_cache_dir"),
            ("media_config.yaml", "image_cache_quota_mb"),
            ("media_config.yaml", "image_fetch_timeout_s"),
            ("media_config.yaml", "image_fetch_max_attempts"),
            ("mcp_tools.yaml", "enabled"),
        }
        actual_yaml = {k for k in RESTART_REQUIRED_KEYS if k[0] != ".env"}
        self.assertEqual(actual_yaml, expected_yaml)
        # Hot-reload keys (even if comments mention restart recovery) are NOT marked
        self.assertNotIn(("chat_config.yaml", "session_idle_reset_sec"), RESTART_REQUIRED_KEYS)
        self.assertNotIn(("chat_config.yaml", "reply_debounce_sec"), RESTART_REQUIRED_KEYS)
        self.assertNotIn(("chat_config.yaml", "ignore_prefix"), RESTART_REQUIRED_KEYS)

    def test_discover_nb_instances_scans_home_and_prunes_recent(self) -> None:
        from nonebot_plugin_acp import setup_tui

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            # Depth 1 NB project via pyproject.toml
            bot_a = home / "BotA"
            bot_a.mkdir()
            (bot_a / "pyproject.toml").write_text("[tool.nonebot]\nplugins = ['nonebot_plugin_acp']\n", encoding="utf-8")
            # Depth 2 NB project via .env
            sub = home / "bots"
            sub.mkdir()
            bot_b = sub / "BotB"
            bot_b.mkdir()
            (bot_b / ".env").write_text("AGENT_ACP_BACKEND=standard\n", encoding="utf-8")
            # Hidden dir & non-NB dir should be ignored
            hidden = home / ".hidden_bot"
            hidden.mkdir()
            (hidden / ".env").write_text("AGENT_ACP_BACKEND=standard\n", encoding="utf-8")
            unrelated = home / "notes"
            unrelated.mkdir()
            (unrelated / "README.md").write_text("hello", encoding="utf-8")
            # Deep custom path remembered in recent_instances.json + one deleted stale path
            deep_bot = root / "opt" / "deep" / "BotC"
            deep_bot.mkdir(parents=True)
            (deep_bot / ".env").write_text("AGENT_SCOPE=qqtpc\n", encoding="utf-8")
            recent_file = root / "recent.json"
            setup_tui._record_recent_instance(deep_bot, recent_file)
            # Inject a deleted path to verify pruning on load
            recent_file.write_text(
                f'["{deep_bot}", "{root / "deleted_bot"}"]\n',
                encoding="utf-8",
            )

            found = setup_tui.discover_nb_instances(
                cwd=unrelated,
                home=home,
                recent_file=recent_file,
                proc_root=None,
            )
            self.assertEqual(found, [bot_a.resolve(), bot_b.resolve(), deep_bot.resolve()])


class SetupTuiMultiInstanceAndRestartTests(unittest.IsolatedAsyncioTestCase):
    def _seed_project(self, proj: Path, *, backend: str = "standard", url: str = "ws://127.0.0.1:8080/acp") -> Path:
        proj.mkdir(parents=True, exist_ok=True)
        cfg = proj / "cfg"
        cfg.mkdir(exist_ok=True)
        (proj / ".env").write_text(
            f"AGENT_ACP_BACKEND={backend}\n"
            f"AGENT_ACP_URL={url}\n"
            f"AGENT_ACP_CWD={proj}\n"
            f"AGENT_PLUGIN_CUSTOM_DIR={cfg}\n",
            encoding="utf-8",
        )
        return cfg

    async def test_startup_instance_picker_switches_and_supports_custom_path(self) -> None:
        from textual.widgets import Input, ListView

        from nonebot_plugin_acp.setup_tui import InputModal, OptionsModal, SetupTuiApp, _load_recent_instances

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = root / "BotOne"
            p2 = root / "BotTwo"
            p3 = root / "CustomThree"
            self._seed_project(p1, url="ws://127.0.0.1:8081/acp")
            self._seed_project(p2, url="ws://127.0.0.1:8082/acp")
            self._seed_project(p3, url="ws://127.0.0.1:8083/acp")
            recent_file = root / "recent.json"

            # >= 2 discovered instances opens OptionsModal on startup with "自定义路径…"
            app = SetupTuiApp(
                p1,
                explicit_project_dir=False,
                discovered_instances=[p1, p2],
                recent_file=recent_file,
            )
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause()
                self.assertEqual(len(app.screen_stack), 2)
                self.assertIsInstance(app.screen, OptionsModal)
                # Last option is "自定义路径…"
                opt_lv = app.screen.query_one("#opt-list", ListView)
                opt_lv.index = 2
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, InputModal)
                inp = app.screen.query_one(Input)
                # Non-existent path rejected
                inp.value = str(root / "does_not_exist")
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, InputModal)
                # Valid custom path switches project_dir & records in recent file
                inp.value = str(p3)
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.project_dir, p3.resolve())
                self.assertEqual(app._get(".env", "AGENT_ACP_URL"), "ws://127.0.0.1:8083/acp")
                self.assertIn(p3.resolve(), _load_recent_instances(recent_file))
                app.exit(0)

    async def test_exit_restart_notice_tracks_f10_saves_and_ignores_reverts_and_hot_keys(self) -> None:
        from textual.widgets import ListView

        from nonebot_plugin_acp.setup_tui import MessageModal, SetupTuiApp

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "BotRestart"
            self._seed_project(proj)

            # 1) Hot-reload key only -> no restart notice on save_exit
            app_hot = SetupTuiApp(proj, explicit_project_dir=True, recent_file=root / "r1.json")
            async with app_hot.run_test(size=(120, 36)) as pilot:
                await pilot.pause()
                app_hot._set_raw("chat_config.yaml", "reply_debounce_sec", 5)
                save_exit_idx = next(i for i, e in enumerate(app_hot._entries) if e.payload == "save_exit")
                app_hot.query_one("#menu-list", ListView).index = save_exit_idx
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app_hot.exit_restart_notice, "")

            # 2) F10 saves restart-required key (output_mode), then Ctrl+Q exits -> notice shown!
            app_f10 = SetupTuiApp(proj, explicit_project_dir=True, recent_file=root / "r2.json")
            async with app_f10.run_test(size=(120, 36)) as pilot:
                await pilot.pause()
                app_f10._set_raw("chat_config.yaml", "output_mode", "section")
                app_f10.action_save_all()  # F10 save without exiting
                await pilot.pause()
                self.assertFalse(app_f10._dirty)
                # Now press Ctrl+Q with no further unsaved edits
                await pilot.press("ctrl+q")
                await pilot.pause()
                self.assertEqual(len(app_f10.screen_stack), 2)
                self.assertIsInstance(app_f10.screen, MessageModal)
                self.assertIn("output_mode", app_f10.exit_restart_notice)
                self.assertIn("消息输出模式", app_f10.exit_restart_notice)
                # Confirm exit
                await pilot.press("enter")
                await pilot.pause()

            # 3) Change restart-required key and revert back to baseline before saving -> no notice!
            app_revert = SetupTuiApp(proj, explicit_project_dir=True, recent_file=root / "r3.json")
            async with app_revert.run_test(size=(120, 36)) as pilot:
                await pilot.pause()
                # Current baseline is "section" from previous save
                app_revert._set_raw("chat_config.yaml", "output_mode", "tool")
                app_revert._set_raw("chat_config.yaml", "output_mode", "section")
                save_exit_idx = next(i for i, e in enumerate(app_revert._entries) if e.payload == "save_exit")
                app_revert.query_one("#menu-list", ListView).index = save_exit_idx
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app_revert.exit_restart_notice, "")

            # 4) > 8 restart keys fold with "……等共 N 项"
            app_fold = SetupTuiApp(proj, explicit_project_dir=True, recent_file=root / "r4.json")
            notice = app_fold._format_restart_notice([
                (".env", "AGENT_ACP_BACKEND"),
                (".env", "AGENT_SCOPE"),
                (".env", "AGENT_ACP_URL"),
                (".env", "AGENT_ACP_CWD"),
                (".env", "AGENT_ACP_MODEL"),
                (".env", "AGENT_MCP_ENABLED"),
                (".env", "AGENT_MCP_PORT"),
                ("chat_config.yaml", "output_mode"),
                ("chat_config.yaml", "gemini_strict_mode"),
                ("misc_config.yaml", "bot_name"),
            ])
            self.assertIn("……等共 10 项", notice)
            self.assertIn("output_mode", notice)
            self.assertNotIn("bot_name", notice)
