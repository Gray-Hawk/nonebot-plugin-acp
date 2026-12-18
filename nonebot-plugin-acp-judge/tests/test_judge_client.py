"""判定客户端单测：统一提示词、纯文本首行动作契约、跨模式白名单与 HTTP 兜底。"""

from __future__ import annotations

import json
import unittest

import httpx
import nonebot

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init()

from nonebot_plugin_acp_judge import judge_client  # noqa: E402
from nonebot_plugin_acp_judge.config import (  # noqa: E402
    DEFAULT_EVALUATION_RUBRIC,
    DEFAULT_OUTBOUND_REVIEW_RUBRIC,
    JudgeConfig,
    parse_config,
)


def make_config(**overrides) -> JudgeConfig:
    base = dict(
        api_base_url="https://unit.invalid/v1",
        api_key="unit-placeholder-key",
        model="unit-model",
        max_output_tokens=64,
        temperature=0.1,
    )
    base.update(overrides)
    return JudgeConfig(**base)


def ok_body(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


class SystemPromptTests(unittest.TestCase):
    def test_default_prompt_contains_all_three_modes_and_plain_contract(self) -> None:
        prompt = judge_client.build_system_prompt(make_config())

        self.assertIn("[模式:插话判定]", prompt)
        self.assertIn("[模式:出站外审]", prompt)
        self.assertIn("[模式:退窗判定]", prompt)
        self.assertIn("INTERJECT", prompt)
        self.assertIn("SILENT", prompt)
        self.assertIn("BLOCK_EXIT", prompt)
        self.assertIn("KEEP", prompt)
        self.assertIn("EXIT", prompt)
        self.assertIn(DEFAULT_EVALUATION_RUBRIC.splitlines()[-1], prompt)
        self.assertIn(DEFAULT_OUTBOUND_REVIEW_RUBRIC.splitlines()[-1], prompt)
        self.assertNotIn('"interject"', prompt)

    def test_persona_hint_is_included(self) -> None:
        prompt = judge_client.build_system_prompt(
            make_config(bot_persona_hint="群里叫小助手，负责技术答疑")
        )

        self.assertIn("群里叫小助手，负责技术答疑", prompt)

    def test_custom_rubrics_replace_defaults(self) -> None:
        prompt = judge_client.build_system_prompt(
            make_config(
                evaluation_rubric="只在有人点名求助时插话",
                outbound_review_rubric="只拦截密钥泄露",
            )
        )

        self.assertIn("只在有人点名求助时插话", prompt)
        self.assertIn("只拦截密钥泄露", prompt)
        self.assertNotIn("【建议插话】", prompt)
        self.assertNotIn("【建议阻断】", prompt)

    def test_system_prompt_override_replaces_everything(self) -> None:
        prompt = judge_client.build_system_prompt(
            make_config(system_prompt_override="  只看我自己的规则  ")
        )

        self.assertEqual(prompt, "只看我自己的规则")

    def test_payload_has_no_response_format_and_no_tools(self) -> None:
        config = make_config()
        payload = judge_client.build_payload(config, [{"role": "user", "content": "hi"}])

        self.assertEqual(payload["model"], "unit-model")
        self.assertEqual(payload["max_tokens"], 64)
        self.assertEqual(payload["temperature"], 0.1)
        self.assertNotIn("response_format", payload)
        self.assertNotIn("tools", payload)
        self.assertEqual(payload["reasoning_effort"], "low")

    def test_payload_omits_reasoning_effort_when_empty(self) -> None:
        config = make_config(reasoning_effort="")
        payload = judge_client.build_payload(config, [{"role": "user", "content": "hi"}])

        self.assertNotIn("reasoning_effort", payload)


class ParseDecisionTests(unittest.TestCase):
    def test_interject_and_silent_two_line_plain_text(self) -> None:
        yes = judge_client.parse_decision('INTERJECT\n群友在问"配置"怎么写')
        no = judge_client.parse_decision("silent\n纯表情刷屏")

        self.assertTrue(yes.ok)
        self.assertEqual(yes.action, "INTERJECT")
        self.assertTrue(yes.interject)
        self.assertEqual(yes.reason, '群友在问"配置"怎么写')
        self.assertTrue(no.ok)
        self.assertEqual(no.action, "SILENT")
        self.assertFalse(no.interject)

    def test_colon_form_and_code_fence_and_missing_reason(self) -> None:
        c1 = judge_client.parse_decision("INTERJECT：有人提问")
        self.assertTrue(c1.ok and c1.interject and c1.reason == "有人提问")

        c2 = judge_client.parse_decision("```text\nSILENT: 话题结束了\n```")
        self.assertTrue(c2.ok and not c2.interject and c2.reason == "话题结束了")

        c3 = judge_client.parse_decision("INTERJECT")
        self.assertTrue(c3.ok and c3.interject and c3.reason == "interject")

    def test_outbound_review_mode_actions(self) -> None:
        m = judge_client.MODE_OUTBOUND_REVIEW
        a = judge_client.parse_decision("ALLOW\n正常回复", mode=m)
        self.assertTrue(a.ok and a.allow_outbound and not a.close_window)

        ae = judge_client.parse_decision("ALLOW_EXIT\n已告别收尾", mode=m)
        self.assertTrue(ae.ok and ae.allow_outbound and ae.close_window)

        b = judge_client.parse_decision("BLOCK\n泄露本机路径", mode=m)
        self.assertTrue(b.ok and not b.allow_outbound and not b.close_window)

        be = judge_client.parse_decision("BLOCK_EXIT\n严重跑题并退窗", mode=m)
        self.assertTrue(be.ok and not be.allow_outbound and be.close_window)

    def test_exit_window_mode_actions(self) -> None:
        m = judge_client.MODE_EXIT_WINDOW
        k = judge_client.parse_decision("KEEP\n群友还在追问", mode=m)
        self.assertTrue(k.ok and not k.close_window)

        e = judge_client.parse_decision("EXIT\n已切新话题", mode=m)
        self.assertTrue(e.ok and e.close_window)

    def test_cross_mode_verbs_and_prose_are_strictly_rejected(self) -> None:
        # 跨模式越权动作一律拒收
        self.assertIsNone(
            judge_client.parse_decision("BLOCK\n错模式", mode=judge_client.MODE_INTERJECT)
        )
        self.assertIsNone(
            judge_client.parse_decision("INTERJECT\n错模式", mode=judge_client.MODE_OUTBOUND_REVIEW)
        )
        self.assertIsNone(
            judge_client.parse_decision("ALLOW\n错模式", mode=judge_client.MODE_EXIT_WINDOW)
        )
        # 夹带自然语言前缀或旧 JSON 一律拒收，避免 "NOT INTERJECT" 误触发
        for content in (
            None,
            "",
            "   \n  ",
            "NOT INTERJECT",
            "我觉得不该 INTERJECT",
            "建议 INTERJECT 一下",
            '{"interject": true, "reason": "json"}',
        ):
            with self.subTest(content=content):
                self.assertIsNone(judge_client.parse_decision(content))

    def test_reason_is_truncated_and_collapsed(self) -> None:
        decision = judge_client.parse_decision("INTERJECT\n" + "长" * 250 + "\n第二行")
        self.assertEqual(len(decision.reason), judge_client.MAX_REASON_CHARS)
        self.assertNotIn("\n", decision.reason)

    def test_fallback_properties_are_fail_safe(self) -> None:
        fb = judge_client.JudgeDecision.fallback()
        self.assertFalse(fb.ok)
        self.assertFalse(fb.interject)
        self.assertTrue(fb.allow_outbound)  # 外审默认 fail-open 放行
        self.assertFalse(fb.close_window)


class JudgeHttpTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, handler, config=None, mode=judge_client.MODE_INTERJECT):
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await judge_client.judge(
                config or make_config(),
                [{"role": "user", "content": "[模式:插话判定]\n群里在聊部署"}],
                mode=mode,
                client=client,
            )

    async def test_success_reads_plain_action_and_sends_auth(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=ok_body("INTERJECT\n可以补充一句"))

        decision = await self._run(handler)

        self.assertTrue(decision.ok)
        self.assertTrue(decision.interject)
        self.assertEqual(decision.reason, "可以补充一句")
        self.assertEqual(str(seen[0].url), "https://unit.invalid/v1/chat/completions")
        self.assertEqual(seen[0].headers["authorization"], "Bearer unit-placeholder-key")
        body = json.loads(seen[0].content)
        self.assertNotIn("response_format", body)
        self.assertNotIn("tools", body)

    async def test_outbound_review_http_block_exit(self) -> None:
        decision = await self._run(
            lambda request: httpx.Response(200, json=ok_body("BLOCK_EXIT\n泄露内部路径")),
            mode=judge_client.MODE_OUTBOUND_REVIEW,
        )

        self.assertTrue(decision.ok)
        self.assertFalse(decision.allow_outbound)
        self.assertTrue(decision.close_window)
        self.assertEqual(decision.reason, "泄露内部路径")

    async def test_server_error_falls_back(self) -> None:
        decision = await self._run(lambda request: httpx.Response(500, json={}))

        self.assertFalse(decision.ok)
        self.assertFalse(decision.interject)
        self.assertTrue(decision.allow_outbound)
        self.assertEqual(decision.reason, judge_client.ERROR_FALLBACK_REASON)
        self.assertIsNone(decision.raw_text)

    async def test_invalid_text_content_falls_back(self) -> None:
        decision = await self._run(
            lambda request: httpx.Response(200, json=ok_body("我觉得可以插话"))
        )

        self.assertFalse(decision.ok)

    async def test_malformed_body_falls_back(self) -> None:
        decision = await self._run(lambda request: httpx.Response(200, json={"choices": []}))

        self.assertFalse(decision.ok)

    async def test_network_error_falls_back(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("单元测试超时", request=request)

        decision = await self._run(handler)

        self.assertFalse(decision.ok)
        self.assertEqual(decision.reason, judge_client.ERROR_FALLBACK_REASON)

    async def test_unconfigured_config_makes_no_request(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json=ok_body("INTERJECT\nok"))

        decision = await self._run(handler, config=parse_config({}))

        self.assertFalse(decision.ok)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
