"""每群独立的追加滑窗上下文。

设计要点（前缀缓存友好）：
- 正常追加时只往尾部加一轮，历史 ``messages`` 的字符串内容逐字节不变，
  上游前缀缓存可以稳定命中；
- 只有两种事件会改动历史：满上限截断与安静超时截断，且都只从头部裁掉整轮，
  保留尾部累计不超过 ``context_keep_tokens`` 的轮次；
- 导出的角色序列恒为 ``[system, user, assistant, user, … , user]``，
  绝不出现开头是 assistant 或相邻两个 user；
- 助手回执直接记两行纯文本（首行动作词 ＋ 第二行理由），与模型输出契约一致、零 JSON。

Token 估算纯 Python、零外部依赖：非 ASCII 字符按 1.0 计，ASCII 字符按 0.3 计，
再加每条消息固定的 6 token 封装开销，向上取整。
"""

from __future__ import annotations

import math
import re
import time as _time
from dataclasses import dataclass
from typing import Iterable, Sequence

# 每条消息的固定封装开销（角色标签、分隔符等），与字符量级无关。
MESSAGE_OVERHEAD_TOKENS = 6

# ASCII 字符的 token 权重；中文等非 ASCII 字符按 1.0 计。
ASCII_TOKEN_WEIGHT = 0.3

# 上一轮只留下 user 没有 assistant 时使用的占位（正常路径不会出现）。
ASSISTANT_SKIP_PLACEHOLDER = "SILENT\nskip"

# 媒体占位统一按“无文字内容”对待：既不参与有效字数，也不进 token 预算。
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"\[(?:图片|表情包|表情|动画表情|视频|语音|文件|回复|转发|戳一戳)\]"
)

EMPTY_CONTENT_PLACEHOLDER = "[无文字内容]"


def estimate_tokens(text: str) -> int:
    """估算单条消息的 token 数（含固定封装开销），结果稳定可复现。"""
    body = text or ""
    if not body:
        return MESSAGE_OVERHEAD_TOKENS
    ascii_count = sum(1 for ch in body if ord(ch) < 128)
    wide_count = len(body) - ascii_count
    return MESSAGE_OVERHEAD_TOKENS + math.ceil(
        wide_count + ascii_count * ASCII_TOKEN_WEIGHT
    )


def format_decision_text(action: str, reason: str) -> str:
    """判定结果 → 两行纯文本回执，作为该轮 assistant 消息进滑窗（与输出契约一致）。"""
    verb = str(action or "SILENT").strip().upper() or "SILENT"
    note = " ".join(str(reason or "").split())
    return f"{verb}\n{note}" if note else verb


def format_mode_turn(
    mode_label: str, body: str, *, now: float | None = None
) -> str:
    """给单轮用户输入加上模式头（可选附当前 HH:MM 时钟），便于三类决策共享同一条滑窗与系统提示词。"""
    label = str(mode_label or "").strip()
    content = str(body or "").strip()
    if not label:
        return content
    if now is not None:
        clock = _time.localtime(float(now))
        header = f"[模式:{label} | {clock.tm_hour:02d}:{clock.tm_min:02d}]"
    else:
        header = f"[模式:{label}]"
    return f"{header}\n{content}" if content else header


def clean_content(text: str) -> str:
    """把一条群消息压成单行纯文本：换行折叠、首尾空白去掉。"""
    collapsed = " ".join(str(text or "").split())
    return collapsed or EMPTY_CONTENT_PLACEHOLDER


def format_messages(messages: Iterable[object]) -> str:
    """把一批群消息格式化成精简纯文本，每行 ``[HH:MM] 昵称: 内容``。

    机器人自身消息会附上“（机器人）”后缀，便于判定模型识别是否刚发过言；
    媒体与表情只保留文本占位（消息正文里已经带占位），绝不携带原图。
    """
    lines: list[str] = []
    for msg in messages:
        clock = _time.localtime(int(getattr(msg, "ts", 0) or 0) / 1000)
        nickname = str(getattr(msg, "nickname", "") or getattr(msg, "user_id", "") or "?")
        if getattr(msg, "is_bot", False):
            nickname = f"{nickname}（机器人）"
        content = clean_content(str(getattr(msg, "content", "") or ""))
        lines.append(f"[{clock.tm_hour:02d}:{clock.tm_min:02d}] {nickname}: {content}")
    return "\n".join(lines)


def format_outbound_review_body(
    draft_text: str,
    *,
    recent_text: str = "",
    media_count: int = 0,
    is_sticker: bool = False,
) -> str:
    """拼装出站外审的正文块：可选近期新消息 + 机器人待发送草稿。"""
    parts: list[str] = []
    if recent_text.strip():
        parts.append("群聊新消息：\n" + recent_text.strip())
    flags: list[str] = []
    if media_count > 0:
        flags.append(f"附带媒体 {int(media_count)} 个")
    if is_sticker:
        flags.append("含表情")
    flag_note = f"（{'，'.join(flags)}）" if flags else ""
    body = str(draft_text or "").strip() or EMPTY_CONTENT_PLACEHOLDER
    parts.append(f"机器人拟发送消息{flag_note}：\n{body}")
    return "\n".join(parts)


def is_non_human_or_ignored(msg: object) -> bool:
    """是否为机器人自身、已知其他 bot 或黑名单账号的消息（不计有效触发字数）。"""
    return bool(
        getattr(msg, "is_bot", False)
        or getattr(msg, "is_known_bot", False)
        or getattr(msg, "is_blacklisted", False)
    )


def meaningful_char_count(messages: Iterable[object]) -> int:
    """有效人类消息（排除机器人自身、已知 bot 与黑名单）去掉媒体占位与空白后的字数合计。"""
    total = 0
    for msg in messages:
        if is_non_human_or_ignored(msg):
            continue
        text = _MEDIA_PLACEHOLDER_RE.sub("", str(getattr(msg, "content", "") or ""))
        total += len("".join(text.split()))
    return total


@dataclass
class WindowTurn:
    """滑窗里的一轮：一批群消息（或外审请求）+ 该轮纯文本判定回执。"""

    user_text: str
    assistant_text: str | None
    tokens: int
    ts: float

    @property
    def reply_text(self) -> str:
        return self.assistant_text or ASSISTANT_SKIP_PLACEHOLDER


class GroupContextWindow:
    """单个群的追加滑窗；不跨群共享，也不对外并发访问（调用方持锁）。"""

    def __init__(
        self,
        *,
        adapter: str,
        group_id: str,
        system_text: str,
        max_tokens: int,
        keep_tokens: int,
        idle_trim_sec: float,
    ) -> None:
        self.adapter = adapter
        self.group_id = str(group_id)
        self.system_text = system_text
        self.max_tokens = int(max_tokens)
        self.keep_tokens = int(keep_tokens)
        self.idle_trim_sec = float(idle_trim_sec)
        self.turns: list[WindowTurn] = []
        self.last_call_ts: float | None = None
        self.last_seen_msg_id: int = 0
        self.system_tokens = estimate_tokens(system_text)

    # -------------------------------------------------------------- 只读视图
    @property
    def chat_tokens(self) -> int:
        return sum(turn.tokens for turn in self.turns)

    @property
    def total_tokens(self) -> int:
        """整份请求的规模（system + 全部轮次）。"""
        return self.system_tokens + self.chat_tokens

    def snapshot_messages(self) -> list[dict]:
        """当前历史（不含待判定批次）的 messages 导出。"""
        messages: list[dict] = [{"role": "system", "content": self.system_text}]
        for turn in self.turns:
            messages.append({"role": "user", "content": turn.user_text})
            messages.append({"role": "assistant", "content": turn.reply_text})
        return messages

    def build_messages(self, pending_user_text: str) -> list[dict]:
        """历史 + 本轮待判定批次；角色序列恒合法。"""
        messages = self.snapshot_messages()
        messages.append({"role": "user", "content": pending_user_text})
        return messages

    # -------------------------------------------------------------- 增量水位
    def select_new(self, messages: Iterable[object]) -> list[object]:
        """只挑水位之后的新消息，按时间升序（同一毫秒按 id 升序）。"""
        fresh = [
            msg
            for msg in messages
            if int(getattr(msg, "id", 0) or 0) > self.last_seen_msg_id
        ]
        return sorted(
            fresh,
            key=lambda m: (int(getattr(m, "ts", 0) or 0), int(getattr(m, "id", 0) or 0)),
        )

    def mark_seen(self, messages: Iterable[object]) -> None:
        """推进水位，保证同一条群消息只喂给判定模型一次。"""
        for msg in messages:
            self.last_seen_msg_id = max(
                self.last_seen_msg_id, int(getattr(msg, "id", 0) or 0)
            )

    # -------------------------------------------------------------- 两种截断
    def _trim_tail(
        self, budget: int, *, extra_tokens: int = 0, keep_last: bool = True
    ) -> int:
        """从头部裁掉整轮，使 ``保留聊天轮次 + extra_tokens <= budget``。

        预算仅度量聊天上下文（不含固定系统提示词），确保 6k／2k 语义与配置一致，
        且小预算配置不会被系统提示词挤成负数。
        """
        room = budget - extra_tokens
        kept: list[WindowTurn] = []
        used = 0
        for turn in reversed(self.turns):
            if kept and used + turn.tokens > room:
                break
            if not kept and turn.tokens > room and not keep_last:
                break
            kept.append(turn)
            used += turn.tokens
        kept.reverse()
        dropped = len(self.turns) - len(kept)
        self.turns = kept
        return dropped

    def idle_due(self, now: float) -> bool:
        """是否已安静到需要先做超时截断。"""
        return (
            self.last_call_ts is not None
            and now - self.last_call_ts >= self.idle_trim_sec
        )

    def trim_idle(self, now: float) -> int:
        """安静超时截断：裁到最近 ``context_keep_tokens``，至少保留最后 1 轮。"""
        if not self.idle_due(now):
            return 0
        return self._trim_tail(self.keep_tokens, keep_last=True)

    def prepare(self, user_text: str, *, now: float) -> tuple[str, bool]:
        """判定前整理窗口，返回 ``(可能被截短的待判定文本, 是否发生截断)``。"""
        trimmed = self.trim_idle(now) > 0
        pending_tokens = estimate_tokens(user_text)
        if self.chat_tokens + pending_tokens <= self.max_tokens:
            return user_text, trimmed

        dropped = self._trim_tail(
            self.keep_tokens, extra_tokens=pending_tokens, keep_last=False
        )
        trimmed = trimmed or dropped > 0

        if pending_tokens > self.keep_tokens:
            user_text = self._shrink_to_budget(user_text)
            trimmed = True
        return user_text, trimmed

    def _shrink_to_budget(self, text: str) -> str:
        """把待判定文本按行裁到保留预算内（保留模式头与最新的行）。"""
        budget = self.keep_tokens
        lines = text.splitlines() or [text]
        header = lines[0] if lines and lines[0].startswith("[模式:") else None
        body = lines[1:] if header is not None else lines
        while len(body) > 1 and estimate_tokens(
            "\n".join(([header] if header else []) + body)
        ) > budget:
            body.pop(0)
        joined = "\n".join(([header] if header else []) + body)
        if estimate_tokens(joined) > budget:
            head_prefix = f"{header}\n" if header else ""
            budget_chars = max(
                32, budget - estimate_tokens(head_prefix) - MESSAGE_OVERHEAD_TOKENS - 1
            )
            tail = (body[0] if body else text)[-budget_chars:]
            joined = f"{head_prefix}{tail}"
        return joined

    # -------------------------------------------------------------- 提交一轮
    def commit(
        self, user_text: str, *, action: str, reason: str, now: float
    ) -> WindowTurn:
        """判定成功后才提交本轮：assistant 记两行纯文本回执。"""
        assistant_text = format_decision_text(action, reason)
        turn = WindowTurn(
            user_text=user_text,
            assistant_text=assistant_text,
            tokens=estimate_tokens(user_text) + estimate_tokens(assistant_text),
            ts=now,
        )
        self.turns.append(turn)
        self.last_call_ts = now
        if self.chat_tokens > self.max_tokens:
            self._trim_tail(self.keep_tokens, keep_last=True)
        return turn


def new_window(
    *,
    adapter: str,
    group_id: str,
    system_text: str,
    max_tokens: int,
    keep_tokens: int,
    idle_trim_sec: float,
) -> GroupContextWindow:
    """构造入口（集中一处，方便调度器统一注入配置）。"""
    return GroupContextWindow(
        adapter=adapter,
        group_id=group_id,
        system_text=system_text,
        max_tokens=max_tokens,
        keep_tokens=keep_tokens,
        idle_trim_sec=idle_trim_sec,
    )


def messages_preview(messages: Sequence[dict], *, limit: int = 3) -> str:
    """日志用摘要：只给角色与长度，绝不打印正文与密钥。"""
    head = ", ".join(f"{item['role']}:{len(item['content'])}" for item in messages[:limit])
    return f"{len(messages)} messages ({head})"
