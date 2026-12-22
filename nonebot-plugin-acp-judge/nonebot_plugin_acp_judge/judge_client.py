"""极简 HTTP 判定客户端（OpenAI 兼容 chat/completions，仅 API Key）。

协议采用纯文本“首行固定动作词 ＋ 第二行简短理由”，彻底不使用 JSON 也不带 tools，
三种模式共享同一份固定系统提示词与同一条追加滑窗，最大化上游前缀缓存命中率：
- ``interject``（插话判定）：``INTERJECT`` / ``SILENT``
- ``outbound_review``（出站外审）：``ALLOW`` / ``ALLOW_EXIT`` / ``BLOCK`` / ``BLOCK_EXIT``
- ``exit_window``（退窗判定）：``KEEP`` / ``EXIT``

任何超时、网络错误、非 2xx、非法动作词或跨模式越权动作都返回 ``ok=False`` 的兜底裁决，
绝不抛未捕获异常，也不把坏响应写进滑窗历史。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx
from nonebot import logger

from .config import JudgeConfig

MODE_INTERJECT = "interject"
MODE_OUTBOUND_REVIEW = "outbound_review"
MODE_EXIT_WINDOW = "exit_window"

MODE_LABELS: dict[str, str] = {
    MODE_INTERJECT: "插话判定",
    MODE_OUTBOUND_REVIEW: "出站外审",
    MODE_EXIT_WINDOW: "退窗判定",
}

MODE_ACTIONS: dict[str, frozenset[str]] = {
    MODE_INTERJECT: frozenset({"INTERJECT", "SILENT"}),
    MODE_OUTBOUND_REVIEW: frozenset({"ALLOW", "ALLOW_EXIT", "BLOCK", "BLOCK_EXIT"}),
    MODE_EXIT_WINDOW: frozenset({"KEEP", "EXIT"}),
}

# 失败兜底理由。
ERROR_FALLBACK_REASON = "error_fallback"

# 理由最大长度：只留一句话，防模型啰嗦。
MAX_REASON_CHARS = 200

_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")
_COLON_SPLIT_RE = re.compile(r"[:：]")


@dataclass(frozen=True)
class JudgeDecision:
    """一次判定结果。``ok=False`` 表示本次调用失败，调用方不得写滑窗。"""

    action: str
    reason: str
    raw_text: str | None
    ok: bool

    @property
    def interject(self) -> bool:
        """插话判定是否建议插话（失败兜底一律 False）。"""
        return self.ok and self.action == "INTERJECT"

    @property
    def allow_outbound(self) -> bool:
        """出站外审是否放行（失败兜底一律 fail-open 放行）。"""
        if not self.ok:
            return True
        return self.action in ("ALLOW", "ALLOW_EXIT")

    @property
    def close_window(self) -> bool:
        """是否要求主插件关闭该群活跃窗口（失败兜底一律 False）。"""
        return self.ok and self.action in ("ALLOW_EXIT", "BLOCK_EXIT", "EXIT")

    @classmethod
    def fallback(cls) -> "JudgeDecision":
        return cls(
            action="ERROR", reason=ERROR_FALLBACK_REASON, raw_text=None, ok=False
        )


def build_system_prompt(config: JudgeConfig) -> str:
    """拼装固定系统提示词：三种模式共用同一前缀以吃满上游前缀缓存。"""
    override = config.system_prompt_override.strip()
    if override:
        return override

    persona = config.bot_persona_hint.strip()
    persona_line = f"机器人在群里的定位：{persona}\n" if persona else ""
    rubric = config.effective_rubric()
    outbound_rubric = config.effective_outbound_review_rubric()
    return (
        "你是群聊旁听与外审助手，根据每轮消息开头的模式标签做出唯一决策。\n"
        f"{persona_line}"
        "聊天消息与主会话格式相同：行头带 [m:id]、身份档位"
        "（[我]=机器人自身、[黑名单]、[其他BOT]、[主人]、[管理员]、[普通用户]）"
        "与 [id=… user=…]，真实 @ 机器人带 [有人@我]。\n"
        "[黑名单] 与 [其他BOT] 的发言仅作语境参考，不因它们主动插话。\n\n"
        f"入场插话与退场退窗共用评估表：\n"
        f"{rubric}\n"
        f"- [模式:{MODE_LABELS[MODE_INTERJECT]}]（未开窗时判断是否入场插话）：第一行只能写 INTERJECT 或 SILENT\n"
        f"- [模式:{MODE_LABELS[MODE_EXIT_WINDOW]}]（活跃窗内按同一评估表判断是否继续留窗或退窗）：第一行只能写 KEEP 或 EXIT\n\n"
        f"[模式:{MODE_LABELS[MODE_OUTBOUND_REVIEW]}]（独立出站外审：审查机器人即将发出的群消息是否合适、是否顺带退窗）\n"
        f"{outbound_rubric}\n"
        "第一行只能写：ALLOW、ALLOW_EXIT、BLOCK 或 BLOCK_EXIT\n\n"
        "严格按两行纯文本回复，不要 JSON、不要 Markdown、不要多余解释：\n"
        "第一行只写当前模式允许的一个英文动作词\n"
        "第二行写一句简短理由"
    )


def build_payload(config: JudgeConfig, messages: list[dict]) -> dict:
    """纯文本请求体：不传 response_format 与 tools，兼容一切 OpenAI 兼容端点。"""
    payload: dict = {
        "model": config.model,
        "messages": messages,
        "max_tokens": config.max_output_tokens,
        "temperature": config.temperature,
    }
    effort = config.reasoning_effort.strip()
    if effort:
        payload["reasoning_effort"] = effort
    return payload


def parse_decision(
    content: object, *, mode: str = MODE_INTERJECT
) -> JudgeDecision | None:
    """按模式白名单解析纯文本“首行动作词 ＋ 第二行理由”；非法或越权返回 None。"""
    allowed = MODE_ACTIONS.get(mode)
    if not allowed or not isinstance(content, str):
        return None
    cleaned = _FENCE_RE.sub("", content.strip()).strip()
    if not cleaned:
        return None

    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return None

    first_line = lines[0]
    rest_lines = lines[1:]
    action: str | None = None
    inline_reason = ""

    candidate = first_line.upper()
    if candidate in allowed:
        action = candidate
    else:
        match = _COLON_SPLIT_RE.search(first_line)
        if match is not None:
            head = first_line[: match.start()].strip().upper()
            if head in allowed:
                action = head
                inline_reason = first_line[match.end() :].strip()

    if action is None:
        return None

    reason_parts = [part for part in [inline_reason, *rest_lines] if part]
    reason = " ".join(" ".join(reason_parts).split())[:MAX_REASON_CHARS]
    if not reason:
        reason = action.lower()
    return JudgeDecision(action=action, reason=reason, raw_text=cleaned, ok=True)


def _extract_content(body: object) -> object:
    """取 ``choices[0].message.content``；结构不对返回 None。"""
    if not isinstance(body, dict):
        return None
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if not isinstance(message, dict):
        return None
    return message.get("content")


async def judge(
    config: JudgeConfig,
    messages: list[dict],
    *,
    mode: str = MODE_INTERJECT,
    timeout_sec: float | None = None,
    client: httpx.AsyncClient | None = None,
) -> JudgeDecision:
    """调用兼容端点做一次判定；任何失败都返回兜底裁决而不抛异常。"""
    if not config.is_configured():
        return JudgeDecision.fallback()

    url = f"{config.api_base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }
    payload = build_payload(config, messages)
    timeout = float(timeout_sec) if timeout_sec is not None else config.request_timeout_sec
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=timeout)
    try:
        response = await client.post(url, headers=headers, json=payload)
        if response.status_code < 200 or response.status_code >= 300:
            logger.warning(
                f"[acp-judge] 判定请求返回 {response.status_code}（mode={mode}），本次跳过"
            )
            return JudgeDecision.fallback()
        try:
            body = response.json()
        except ValueError:
            logger.warning(f"[acp-judge] 判定响应体不是 JSON（mode={mode}），本次跳过")
            return JudgeDecision.fallback()
        decision = parse_decision(_extract_content(body), mode=mode)
        if decision is None:
            logger.warning(
                f"[acp-judge] 判定输出不符合纯文本动作契约（mode={mode}），本次跳过"
            )
            return JudgeDecision.fallback()
        return decision
    except Exception as exc:  # noqa: BLE001 - 判定失败一律兜底，不惊动事件循环
        logger.warning(
            f"[acp-judge] 判定请求失败（mode={mode}），本次跳过: {type(exc).__name__}: {exc}"
        )
        return JudgeDecision.fallback()
    finally:
        if own_client:
            await client.aclose()
