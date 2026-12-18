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
            "assert 'noneprompt' not in sys.modules, 'setup_cli must not import noneprompt on import'; "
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
                "1",                  # 主菜单：初始化配置
                "3",                  # agy_stdio (排序 312)
                "/usr/local/bin/agy", # agy path
                "normi",              # --agent
                str(project),         # AGENT_ACP_CWD
                "",                   # AGENT_ACP_MODEL
                "y",                  # gemini_strict_mode=True (仅 agy_stdio 提示)
                "",                   # AGENT_SCOPE default -> qqtpc
                "",                   # empty master -> must re-prompt
                "10001,10002",        # multiple masters -> must re-prompt
                "qqtpc:10001",        # prefixed master -> must re-prompt
                "10001",              # valid single bare master
                "",                   # admins
                "",                   # compress default 900
                "",                   # reset default 7200
                "y",                  # exempt master private
                "y",                  # mcp enabled
                "8643",               # mcp port
                "y",                  # memory enabled
                "1",                  # official HF endpoint
                "vision_utils,web_read",  # mcp bundles
                "y",                  # update pyproject.toml
                "y",                  # confirm write
                "n",                  # skip predownload in unit test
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
            self.assertEqual(env_vals["AGENT_SCOPE"], "qqtpc")
            self.assertEqual(
                json.loads(env_vals["AGENT_ACP_ARGV"]),
                ["/usr/local/bin/agy", "acp", "--process-per-session", "--agent", "normi"],
            )
            self.assertEqual(env_vals["AGENT_MCP_ENABLED"], "true")
            self.assertEqual(env_vals["AGENT_MEMORY_ENABLED"], "true")
            self.assertEqual(env_vals["AGENT_MEMORY_HF_ENDPOINT"], "")

            # YAML files parse cleanly with real runtime parsers
            _ensure_nonebot()
            from nonebot_plugin_acp.core.chat_config import parse_chat_config
            from nonebot_plugin_acp.core.mcp_tools_config import parse_mcp_tools_config
            from nonebot_plugin_acp.core.user_lists import parse_user_lists

            chat_cfg = parse_chat_config(yaml.safe_load((custom / "chat_config.yaml").read_text(encoding="utf-8")))
            self.assertTrue(chat_cfg.gemini_strict_mode)
            self.assertEqual(chat_cfg.session_auto_compress_sec, 900)
            self.assertEqual(chat_cfg.session_idle_reset_sec, 7200)
            self.assertIn("qqtpc:10001", chat_cfg.session_idle_reset_exempt["private"])
            self.assertEqual(chat_cfg.proactive_interval_sec, 0)
            self.assertEqual(chat_cfg.session_cache_keepalive_sec, 0)

            user_lists = parse_user_lists(yaml.safe_load((custom / "user_lists.yaml").read_text(encoding="utf-8")))
            self.assertIn("qqtpc:10001", user_lists.admin_users)
            self.assertIsNotNone(user_lists.master_users)
            self.assertIn("qqtpc:10001", user_lists.master_users)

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
                "2",                        # standard_stdio (排序 312)
                "",                         # empty cmd -> must re-prompt (no default dsh)
                "/usr/bin/dsh --profile acp",
                str(project),
                "",
                "1",                        # AGENT_SCOPE -> qqtpc
                "10001",
                "",
                "n",                        # private_trigger all
                "n",                        # group_trigger keyword
                "小助手",                   # keyword
                "",                         # compress 900
                "",                         # reset 7200
                "n",                        # no exempt
                "y",                        # mcp on
                "8643",
                "n",                        # memory off
                "vision_utils",             # mcp bundles
            ])
            lines: list[str] = []
            code = setup_cli.run_wizard(
                project,
                custom,
                dry_run=True,
                mode="init",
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
            (custom / "user_lists.yaml").write_text("admin_users: ['10001']\n", encoding="utf-8")

            out: list[str] = []
            code = setup_cli.run_check(project, custom, output_fn=out.append)
            joined = "\n".join(out)
            self.assertEqual(code, 1, joined)
            self.assertIn("master_users", joined)
            self.assertIn("旧插件名", joined)
            self.assertIn("proactive_interval_sec=0", joined)

    def test_check_warns_prefixed_ids_and_legacy_shapes(self):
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
                "session_idle_reset_exempt: ['private:10001']\n"
                "proactive_groups: ['qqtpc:200']\n",
                encoding="utf-8",
            )
            (custom / "user_lists.yaml").write_text(
                "blacklist:\n  '100': ['200']\n"
                "known_bots: ['400', 'qqtpc:401']\n"
                "private_allow: ['qqtpc:500']\n"
                "allow_users: ['bad id!']\n",
                encoding="utf-8",
            )
            out: list[str] = []
            code = setup_cli.run_check(project, custom, output_fn=out.append)
            joined = "\n".join(out)
            self.assertEqual(code, 0, joined)
            self.assertIn("旧列表格式已失效", joined)
            self.assertIn("proactive_groups", joined)
            self.assertIn("blacklist 应为列表", joined)
            self.assertIn("known_bots", joined)
            self.assertIn("private_allow", joined)
            self.assertIn("allow_users", joined)

    def test_wizard_defaults_to_qqtpc_scope_and_bare_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            project.mkdir()
            answers = iter([
                "2", "/usr/bin/dsh --profile acp", str(project), "",
                "",       # default scope -> qqtpc
                "10001", "", "n", "",  # default group_trigger -> at
                "", "", "y",
                "n", "n", "none", "y",
            ])
            out: list[str] = []
            code = setup_cli.run_wizard(project, custom, mode="init", input_fn=lambda _p: next(answers), output_fn=out.append)
            self.assertEqual(code, 0, "\n".join(out))
            env_vals = setup_cli.parse_env_file(project / ".env")
            users_doc = yaml.safe_load((custom / "user_lists.yaml").read_text(encoding="utf-8"))
            chat_doc = yaml.safe_load((custom / "chat_config.yaml").read_text(encoding="utf-8"))
            self.assertEqual(env_vals["AGENT_SCOPE"], "qqtpc")
            self.assertEqual(users_doc["admin_users"], ["10001"])
            self.assertEqual(users_doc["master_users"], ["10001"])
            self.assertEqual(chat_doc["group_trigger"], "at")
            self.assertEqual(chat_doc["keywords"], [])
            self.assertEqual(chat_doc["session_idle_reset_exempt"], {"private": ["10001"], "group": []})

    def test_wizard_memory_endpoint_choices_and_predownload_hook(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            project.mkdir()
            (project / ".env").write_text("AGENT_MEMORY_EMBEDDING_CACHE_DIR=/tmp/nb-test-cache\n", encoding="utf-8")

            # 1) 选自定义源（先输非法再输带尾斜杠），并触发预下载钩子
            answers = iter([
                "2", "/usr/bin/dsh --profile acp", str(project), "",
                "", "10001", "", "n", "y",
                "", "", "y",
                "n",                          # mcp off
                "y",                          # memory enabled
                "3",                          # custom endpoint
                "hf-mirror.com",              # invalid -> re-prompt
                "https://mirror.example.com/", # valid -> stripped
                "none",                       # mcp bundles
                "y",                          # confirm write
                "y",                          # predownload
            ])
            calls: list[dict] = []

            def fake_predownload(*, model_name, cache_dir, endpoint, output_fn):
                calls.append({"model_name": model_name, "cache_dir": str(cache_dir), "endpoint": endpoint})
                return True

            out: list[str] = []
            with patch.object(setup_cli, "_predownload_embedding_model", side_effect=fake_predownload):
                code = setup_cli.run_wizard(project, custom, mode="init", input_fn=lambda _p: next(answers), output_fn=out.append)
            self.assertEqual(code, 0, "\n".join(out))
            env_vals = setup_cli.parse_env_file(project / ".env")
            self.assertEqual(env_vals["AGENT_MEMORY_HF_ENDPOINT"], "https://mirror.example.com")
            self.assertEqual(calls, [{
                "model_name": "BAAI/bge-small-zh-v1.5",
                "cache_dir": "/tmp/nb-test-cache",
                "endpoint": "https://mirror.example.com",
            }])

            # 2) 重跑向导（分区模式仅改 env_mcp_mem）：改回官方源清空旧值；跳过预下载
            answers2 = iter([
                "2",  # 分区：.env — 反向 MCP 与长期记忆
                "n",  # mcp off
                "y",  # memory on
                "1",  # back to official
                "y",  # confirm write
                "n",  # skip predownload
                "6",  # 完成并退出
            ])
            out2: list[str] = []
            code2 = setup_cli.run_wizard(project, custom, mode="section", input_fn=lambda _p: next(answers2), output_fn=out2.append)
            self.assertEqual(code2, 0, "\n".join(out2))
            self.assertEqual(setup_cli.parse_env_file(project / ".env")["AGENT_MEMORY_HF_ENDPOINT"], "")

    def test_predownload_skips_when_fastembed_missing(self):
        import importlib.util
        from unittest.mock import patch

        out: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(importlib.util, "find_spec", return_value=None):
                ok = setup_cli._predownload_embedding_model(
                    model_name="BAAI/bge-small-zh-v1.5",
                    cache_dir=Path(tmp) / "cache",
                    endpoint="https://hf-mirror.com",
                    output_fn=out.append,
                )
        self.assertFalse(ok)
        self.assertIn("未检测到 fastembed", "\n".join(out))

    def test_section_mode_preserves_unrelated_yaml_keys_and_check_warns_multi_master(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "bot"
            custom = Path(tmp) / "custom"
            project.mkdir()
            custom.mkdir()
            (project / ".env").write_text(
                f"AGENT_ACP_BACKEND=standard\nAGENT_ACP_URL=ws://127.0.0.1:8080/acp\nAGENT_ACP_CWD={project}\n",
                encoding="utf-8",
            )
            (project / "pyproject.toml").write_text(
                '[tool.nonebot.plugins]\nnonebot-plugin-acp = ["nonebot_plugin_acp"]\n',
                encoding="utf-8",
            )
            (custom / "user_lists.yaml").write_text(
                'blacklist: ["200"]\nknown_bots: ["300"]\n'
                'admin_users: ["10001"]\nmaster_users: ["10001", "10002"]\n',
                encoding="utf-8",
            )
            (custom / "chat_config.yaml").write_text("proactive_interval_sec: 120\n", encoding="utf-8")

            # 主菜单：默认应进分区设置（因为已配 AGENT_ACP_BACKEND），只改 mcp_tools.yaml
            answers = iter(["", "5", "web_read", "y", "6"])
            out: list[str] = []
            code = setup_cli.run_wizard(project, custom, input_fn=lambda _p: next(answers), output_fn=out.append)
            self.assertEqual(code, 0, "\n".join(out))
            self.assertEqual(yaml.safe_load((custom / "mcp_tools.yaml").read_text(encoding="utf-8"))["enabled"], ["web_read"])
            users_after = yaml.safe_load((custom / "user_lists.yaml").read_text(encoding="utf-8"))
            self.assertEqual(users_after["blacklist"], ["200"])
            self.assertEqual(users_after["known_bots"], ["300"])
            self.assertEqual(yaml.safe_load((custom / "chat_config.yaml").read_text(encoding="utf-8"))["proactive_interval_sec"], 120)

            # run_check 应对 master_users 多条有效条目告警
            chk_out: list[str] = []
            self.assertEqual(setup_cli.run_check(project, custom, output_fn=chk_out.append), 0)
            self.assertIn("仅支持单个主人账号", "\n".join(chk_out))


if __name__ == "__main__":
    unittest.main()
