"""nb-acp 独立“记忆管理”TUI 标签页测试：离线浏览/编辑绰号表与路由切换。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nonebot_plugin_acp.memory.models import FactDraft, FactKind, FactSource
from nonebot_plugin_acp.memory.store import MemoryStore
from nonebot_plugin_acp.memory.tui import MemoryBackendError, MemoryTuiBackend
from nonebot_plugin_acp.setup_tui import SetupTuiApp


class MemoryTuiBackendTests(unittest.TestCase):
    def test_offline_backend_reads_facts_and_edits_aliases_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            db_path = cfg_dir / "memory" / "long_term" / "facts.db"
            store = MemoryStore(db_path)
            store.add_fact(
                FactDraft(
                    scope="qqtpc:group:900001",
                    kind=FactKind.PERSON,
                    text="茶花授权维护测试游戏服务器",
                    subject_id="u:100002",
                    confidence=0.95,
                    sources=(FactSource(message_id="m:10", scope="qqtpc:group:900001"),),
                )
            )
            store.close()

            be = MemoryTuiBackend(cfg_dir)
            self.assertEqual(be.mode(), "offline")

            snap = be.status()
            self.assertEqual(snap["_mode"], "offline")
            self.assertEqual(snap["facts"]["active"], 1)

            listed = be.list_facts(scope="qqtpc:group:900001", status="active")
            self.assertEqual(listed["total"], 1)
            fid = listed["items"][0]["fact_id"]
            detail = be.show_fact(fid)
            self.assertEqual(detail["fact"]["fact_id"], fid)

            # 离线写向量事实被保护拦截
            with self.assertRaises(MemoryBackendError):
                be.delete_fact(fid)

            # 离线读写绰号表直接可用
            be.upsert_user_profile("100002", primary_name="茶花", locked=True, note="测试群")
            be.set_alias("100002", "小鸭", status="active", locked=True, confidence="high")
            al_data = be.list_aliases(user_id="100002")
            self.assertEqual(al_data["profiles"][0]["primary_name"], "茶花")
            self.assertEqual(al_data["aliases"][0]["alias"], "小鸭")

            be.delete_alias("100002", "小鸭")
            self.assertEqual(be.list_aliases(user_id="100002")["aliases"], [])


class MemoryTuiAppTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_tui_opens_memory_tab_and_navigates_subpages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            cfg = Path(tmp) / "cfg"
            proj.mkdir()
            (proj / ".env").write_text("AGENT_ACP_BACKEND=agy_stdio\n", encoding="utf-8")
            store = MemoryStore(cfg / "memory" / "long_term" / "facts.db")
            store.upsert_user_profile("100002", primary_name="茶花", locked=True)
            store.set_alias_manual("100002", "小鸭", status="active", locked=True, confidence="high")
            store.close()

            app = SetupTuiApp(proj, cfg, initial_tab="memory", explicit_project_dir=True)
            async with app.run_test() as pilot:
                await pilot.pause()
                labels = [e.left for e in app._entries]
                self.assertTrue(any("向量记忆检索与管理" in x for x in labels))
                self.assertTrue(any("绰号与别名表管理" in x for x in labels))

                # 钻入“绰号与别名表”子页
                app._stack.append(("mem:aliases", "记忆管理 / 绰号与别名表", 0))
                app._render_current()
                await pilot.pause()
                alias_labels = [e.left for e in app._entries]
                self.assertTrue(any("茶花 (100002)" in x for x in alias_labels))

                # 钻入单用户详情页
                app._stack.append(("mem:alias_user:100002", "记忆管理 / 用户 100002", 0))
                app._render_current()
                await pilot.pause()
                user_labels = [e.left for e in app._entries]
                self.assertIn("小鸭", user_labels)


if __name__ == "__main__":
    unittest.main()
