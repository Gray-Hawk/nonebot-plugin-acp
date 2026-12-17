"""nb-acp 交互式配置实用程序与只读体检测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from nonebot_plugin_acp import setup_cli


def _ensure_nonebot() -> None:
    import nonebot
    try:
        nonebot.get_driver()
    except ValueError:
        nonebot.init()


class SetupCliUnitTests(unittest.TestCase):
    def test_lazy_import_does_not_pull_nonebot(self):
        repo = Path(__file__).resolve().parents[1]
        existing_pp = os.environ.get("PYTHONPATH", "")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": f"{repo}:{existing_pp}" if existing_pp else str(repo),
            "PYTHONNOUSERSITE": "1",
        }
        code = (
            "import sys, nonebot_plugin_acp.setup_cli as m; "
            "assert 'nonebot' not in sys.modules, 'setup_cli must not import nonebot'; "
            "assert callable(m.main)"
        )
        res = subprocess.run([sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_merge_env_preserves_unrelated_keys_and_updates_agent_keys(self):
        existing = (
            "# NoneBot base\n"
            "DRIVER=~fastapi\n"
            "PORT=8080\n"
            "AGENT_ACP_BACKEND=standard\n"
            "AGENT_MCP_PORT=8643\n"
        )
        merged = setup_cli.merge_env_text(
            existing,
            {
                "AGENT_ACP_BACKEND": "agy_stdio",
                "AGENT_ACP_ARGV": ["/usr/bin/agy", "acp", "--process-per-session"],
                "AGENT_MCP_PORT": 8743,
                "AGENT_MCP_ENABLED": True,
            },
        )
        self.assertIn("DRIVER=~fastapi", merged)
        self.assertIn("PORT=8080", merged)
        self.assertIn("AGENT_ACP_BACKEND=agy_stdio", merged)
        self.assertIn("AGENT_MCP_PORT=8743", merged)
        self.assertIn("AGENT_MCP_ENABLED=true", merged)
        self.assertIn('AGENT_ACP_ARGV=\'["/usr/bin/agy", "acp", "--process-per-session"]\'', merged)
        self.assertEqual(merged.count("AGENT_ACP_BACKEND="), 1)
        self.assertEqual(merged.count("AGENT_MCP_PORT="), 1)

    def test_patch_pyproject_table_list_and_legacy(self):
        table_toml = (
            "[project]\nname = \"Demo\"\n\n"
            "[tool.nonebot.plugins]\n"
            "nonebot-plugin-localstore = [\"nonebot_plugin_localstore\"]\n"
        )
        updated, changed = setup_cli.patch_pyproject_toml(table_toml)
        self.assertTrue(changed)
        self.assertIn('nonebot-plugin-acp = ["nonebot_plugin_acp"]', updated)
        self.assertEqual(setup_cli.check_pyproject_registration(updated), "registered")
        # Idempotent
        again, changed2 = setup_cli.patch_pyproject_toml(updated)
        self.assertFalse(changed2)
        self.assertEqual(again, updated)

        list_toml = "[tool.nonebot]\nplugins = [\"nonebot_plugin_localstore\"]\n"
        updated_list, changed_list = setup_cli.patch_pyproject_toml(list_toml)
        self.assertTrue(changed_list)
        self.assertIn('"nonebot_plugin_acp"', updated_list)

        legacy_toml = (
            "[tool.nonebot.plugins]\n"
            "nonebot-plugin-harness-acp = [\"nonebot_plugin_harness_acp\"]\n"
        )
        self.assertEqual(setup_cli.check_pyproject_registration(legacy_toml), "legacy")
        migrated, changed_mig = setup_cli.patch_pyproject_toml(legacy_toml)
        self.assertTrue(changed_mig)
        self.assertNotIn("harness_acp", migrated)
        self.assertEqual(setup_cli.check_pyproject_registration(migrated), "registered")


class SetupCliWizardAndCheckTests(unittest.TestCase):
    def test_wizard_agy_strict_requires_master_and_generates_valid_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            project.mkdir()
            (project / ".env").write_text("DRIVER=~fastapi\nPORT=8080\n", encoding="utf-8")
            (project / "pyproject.toml").write_text(
                "[project]\nname = \"Bot\"\n\n[tool.nonebot.plugins]\n"
                "nonebot-plugin-localstore = [\"nonebot_plugin_localstore\"]\n",
                encoding="utf-8",
            )

            answers = iter([
                "2",                  # agy_stdio
                "/usr/local/bin/agy", # agy path
                "normi",              # --agent
                str(project),         # AGENT_ACP_CWD
                "",                   # AGENT_ACP_MODEL
                "y",                  # personal subscription
                "y",                  # gemini_strict_mode=True
                "milky",              # adapter
                "",                   # empty master -> must re-prompt
                "10001",              # valid master
                "",                   # extra admins
                "",                   # compress default 900
                "",                   # reset default 7200
                "y",                  # exempt master private
                "y",                  # mcp enabled
                "8643",               # mcp port
                "vision_utils,web_read",  # mcp bundles
                "y",                  # memory enabled
                "y",                  # update pyproject.toml
                "y",                  # confirm write
            ])
            lines: list[str] = []
            code = setup_cli.run_wizard(
                project,
                custom,
                dry_run=False,
                input_fn=lambda _p: next(answers),
                output_fn=lines.append,
            )
            self.assertEqual(code, 0, "\n".join(lines))

            # Original .env backed up & non-AGENT keys preserved
            self.assertTrue(list(project.glob(".env.bak.*")))
            env_vals = setup_cli.parse_env_file(project / ".env")
            self.assertEqual(env_vals["DRIVER"], "~fastapi")
            self.assertEqual(env_vals["AGENT_ACP_BACKEND"], "agy_stdio")
            self.assertEqual(
                json.loads(env_vals["AGENT_ACP_ARGV"]),
                ["/usr/local/bin/agy", "acp", "--process-per-session", "--agent", "normi"],
            )
            self.assertEqual(env_vals["AGENT_MCP_ENABLED"], "true")
            self.assertEqual(env_vals["AGENT_MEMORY_ENABLED"], "true")

            # YAML files parse cleanly with real runtime parsers
            _ensure_nonebot()
            from nonebot_plugin_acp.core.chat_config import parse_chat_config
            from nonebot_plugin_acp.core.mcp_tools_config import parse_mcp_tools_config
            from nonebot_plugin_acp.core.user_lists import parse_user_lists

            chat_cfg = parse_chat_config(yaml.safe_load((custom / "chat_config.yaml").read_text(encoding="utf-8")))
            self.assertTrue(chat_cfg.gemini_strict_mode)
            self.assertEqual(chat_cfg.session_auto_compress_sec, 900)
            self.assertEqual(chat_cfg.session_idle_reset_sec, 7200)
            self.assertIn("milky:10001", chat_cfg.session_idle_reset_exempt["private"])
            self.assertEqual(chat_cfg.proactive_interval_sec, 0)
            self.assertEqual(chat_cfg.session_cache_keepalive_sec, 0)

            user_lists = parse_user_lists(yaml.safe_load((custom / "user_lists.yaml").read_text(encoding="utf-8")))
            self.assertIn("milky:10001", user_lists.admin_users)
            self.assertIsNotNone(user_lists.master_users)
            self.assertIn("milky:10001", user_lists.master_users)

            mcp_cfg = parse_mcp_tools_config(yaml.safe_load((custom / "mcp_tools.yaml").read_text(encoding="utf-8")))
            self.assertIn("inspect_image_region", mcp_cfg.resolved_tools)
            self.assertIn("web_fetch", mcp_cfg.resolved_tools)

            # pyproject.toml registered & backup created
            self.assertEqual(
                setup_cli.check_pyproject_registration((project / "pyproject.toml").read_text(encoding="utf-8")),
                "registered",
            )
            self.assertTrue(list(project.glob("pyproject.toml.bak.*")))

            # Read-only check passes cleanly
            check_out: list[str] = []
            self.assertEqual(setup_cli.run_check(project, custom, output_fn=check_out.append), 0, "\n".join(check_out))

    def test_wizard_dry_run_makes_no_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            project.mkdir()
            answers = iter([
                "1",                        # standard_stdio
                "/usr/bin/dsh --profile acp",
                str(project),
                "",
                "n",                        # pay-per-use API
                "milky",
                "10001",
                "",
                "n",                        # private_trigger all
                "n",                        # group_trigger keyword
                "/ai",
                "",                         # compress 900
                "",                         # reset 7200
                "n",                        # no exempt
                "y",                        # mcp on
                "8643",
                "vision_utils",
                "n",                        # memory off
            ])
            lines: list[str] = []
            code = setup_cli.run_wizard(
                project,
                custom,
                dry_run=True,
                input_fn=lambda _p: next(answers),
                output_fn=lines.append,
            )
            self.assertEqual(code, 0, "\n".join(lines))
            self.assertFalse((project / ".env").exists())
            self.assertFalse(custom.exists())

    def test_check_catches_strict_missing_master_and_legacy_pyproject(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            project.mkdir()
            custom.mkdir()
            (project / ".env").write_text(
                "AGENT_ACP_BACKEND=agy_stdio\n"
                "AGENT_ACP_ARGV='[\"/usr/bin/agy\", \"acp\"]'\n"
                f"AGENT_ACP_CWD={project}\n",
                encoding="utf-8",
            )
            (project / "pyproject.toml").write_text(
                "[tool.nonebot.plugins]\nnonebot-plugin-harness-acp = [\"nonebot_plugin_harness_acp\"]\n",
                encoding="utf-8",
            )
            (custom / "chat_config.yaml").write_text(
                "gemini_strict_mode: true\nproactive_interval_sec: 300\n",
                encoding="utf-8",
            )
            (custom / "user_lists.yaml").write_text("admin_users: ['milky:10001']\n", encoding="utf-8")

            out: list[str] = []
            code = setup_cli.run_check(project, custom, output_fn=out.append)
            joined = "\n".join(out)
            self.assertEqual(code, 1, joined)
            self.assertIn("master_users", joined)
            self.assertIn("旧插件名", joined)
            self.assertIn("proactive_interval_sec=0", joined)

    def test_check_warns_bare_ids_and_legacy_idle_reset_exempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            project.mkdir()
            custom.mkdir()
            (project / ".env").write_text(
                "AGENT_ACP_BACKEND=standard\n"
                "AGENT_ACP_URL=ws://127.0.0.1:8765/acp\n"
                f"AGENT_ACP_CWD={project}\n",
                encoding="utf-8",
            )
            (project / "pyproject.toml").write_text(
                "[tool.nonebot.plugins]\nnonebot-plugin-acp = [\"nonebot_plugin_acp\"]\n",
                encoding="utf-8",
            )
            (custom / "chat_config.yaml").write_text(
                "session_idle_reset_exempt: ['private:10001']\n",
                encoding="utf-8",
            )
            (custom / "user_lists.yaml").write_text(
                "blacklist:\n  '100': ['200']\n  'qqtpc:101': ['300']\n"
                "known_bots: ['400', 'qqtpc:401']\n"
                "private_allow: ['500']\n"
                "allow_users: ['600']\n",
                encoding="utf-8",
            )
            out: list[str] = []
            code = setup_cli.run_check(project, custom, output_fn=out.append)
            joined = "\n".join(out)
            self.assertEqual(code, 0, joined)
            self.assertIn("旧列表格式已失效", joined)
            self.assertIn("blacklist 群键 '100'", joined)
            self.assertIn("blacklist[qqtpc:101]", joined)
            self.assertIn("known_bots", joined)
            self.assertIn("private_allow", joined)
            self.assertIn("allow_users", joined)

    def test_wizard_defaults_to_qqtpc_domain(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            project.mkdir()
            answers = iter([
                "1", "/usr/bin/dsh --profile acp", str(project), "", "n",
                "",       # default domain -> qqtpc
                "10001", "", "n", "y",
                "", "", "y",
                "n", "none", "n", "y",
            ])
            out: list[str] = []
            code = setup_cli.run_wizard(project, custom, input_fn=lambda _p: next(answers), output_fn=out.append)
            self.assertEqual(code, 0, "\n".join(out))
            users_doc = yaml.safe_load((custom / "user_lists.yaml").read_text(encoding="utf-8"))
            chat_doc = yaml.safe_load((custom / "chat_config.yaml").read_text(encoding="utf-8"))
            self.assertEqual(users_doc["admin_users"], ["qqtpc:10001"])
            self.assertEqual(users_doc["master_users"], ["qqtpc:10001"])
            self.assertEqual(chat_doc["session_idle_reset_exempt"], {"private": ["qqtpc:10001"], "group": []})


if __name__ == "__main__":
    unittest.main()
