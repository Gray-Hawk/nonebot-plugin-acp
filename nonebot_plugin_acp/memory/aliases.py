"""全局用户主名与多别名规则：黑名单校验、正文按需命中与低置信对照块渲染。

本模块只依赖标准库与 ``models.py``，不碰 SQLite 或网络 IO，便于单测和独立加载。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping, Sequence

from .models import AliasStatus, UserAlias, UserProfile, normalize_text

__all__ = [
    "ALIAS_BLOCK_HEADER_LOW",
    "ALIAS_BLOCK_HEADER_VERIFIED",
    "AliasHintMatch",
    "DEFAULT_PROMOTE_WINDOWS",
    "FORBIDDEN_ALIASES",
    "MAX_ALIAS_CHARS",
    "MAX_HINT_MATCHES",
    "MIN_MATCH_CHARS",
    "alias_key",
    "is_forbidden_auto_alias",
    "match_aliases_in_text",
    "normalize_alias",
    "normalize_user_id",
    "render_alias_hint_block",
]

MAX_ALIAS_CHARS = 24
MIN_MATCH_CHARS = 2
DEFAULT_PROMOTE_WINDOWS = 2
MAX_HINT_MATCHES = 8

ALIAS_BLOCK_HEADER_LOW = (
    "【称呼对照】以下自动提取的别名置信度较低、可能重名或有误，优先以当前上下文和本人说法为准："
)
ALIAS_BLOCK_HEADER_VERIFIED = (
    "【称呼对照】以下为已核实的常用称呼对照，优先以当前上下文为准："
)

# 自动提取时直接拒绝的权限词与泛称（均按 casefold 比对）。
FORBIDDEN_ALIASES: frozenset[str] = frozenset(
    {
        # 权限／身份词
        "主人",
        "管理员",
        "群主",
        "房主",
        "站长",
        "作者",
        "开发者",
        "超级管理员",
        "owner",
        "master",
        "admin",
        "root",
        "superuser",
        # 高频泛称
        "大佬",
        "老哥",
        "老弟",
        "兄弟",
        "姐妹",
        "哥们",
        "老铁",
        "群友",
        "群员",
        "同学",
        "朋友",
        "网友",
        "新人",
        "萌新",
        "路人",
        "大家",
        "各位",
        "大伙",
        "所有人",
        "全员",
        "有人",
        "别人",
        "某人",
        "机器人",
        "人机",
        "bot",
        "ai",
        "助手",
        "助理",
        "客服",
        "小姐姐",
        "小哥哥",
        "帅哥",
        "美女",
        "老板",
        "老师",
        "师傅",
        "兄弟们",
        "家人们",
        "先生",
        "女士",
        "网友们",
    }
)

_ROLE_SUBSTRING_RE = re.compile(r"(主人|管理员|群主|superuser|admin|owner|master)", re.IGNORECASE)
_ASCII_WORD_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_HAS_WORD_CHAR_RE = re.compile(r"[0-9A-Za-z\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def normalize_user_id(raw: object) -> str:
    """规范化用户 ID：剥离可选 ``u:`` 前缀并去除首尾空白。"""
    text = str(raw or "").strip()
    if text.startswith("u:") and text[2:].strip():
        text = text[2:].strip()
    return text


def normalize_alias(raw: object) -> str:
    """规范化别名展示文本：去控制字符并折叠空白。"""
    cleaned = _CTRL_CHAR_RE.sub(" ", str(raw or ""))
    return normalize_text(cleaned)


def alias_key(raw: object) -> str:
    """别名比对键（大小写无关、空白折叠）。"""
    return normalize_alias(raw).casefold()


def is_forbidden_auto_alias(raw: object) -> bool:
    """判断别名是否应被自动提取器拦截（空、超长、纯数字、权限词或泛称）。"""
    text = normalize_alias(raw)
    if not text or len(text) > MAX_ALIAS_CHARS:
        return True
    if not _HAS_WORD_CHAR_RE.search(text):
        return True
    if text.isdigit():
        return True
    key = text.casefold()
    if key in FORBIDDEN_ALIASES:
        return True
    if _ROLE_SUBSTRING_RE.search(text):
        return True
    return False


@dataclass(frozen=True)
class AliasHintMatch:
    """本轮正文命中的一条别名对照项。"""

    alias: str
    user_id: str
    primary_name: str
    verified: bool


def _alias_matches_text(alias: str, text: str, text_lower: str) -> bool:
    if len(alias) < MIN_MATCH_CHARS:
        return False
    if _ASCII_WORD_RE.fullmatch(alias):
        pattern = rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])"
        return re.search(pattern, text, re.IGNORECASE) is not None
    return alias.casefold() in text_lower


def match_aliases_in_text(
    text: str,
    aliases: Sequence[UserAlias],
    profiles: Mapping[str, UserProfile] | None = None,
    *,
    max_matches: int = MAX_HINT_MATCHES,
) -> list[AliasHintMatch]:
    """在正文中按需匹配活跃别名（仅匹配 >= 2 字符别名，避免单字误触）。"""
    body = str(text or "").strip()
    if not body or not aliases or max_matches <= 0:
        return []
    body_lower = body.casefold()
    profile_map = profiles or {}

    candidates = [
        item
        for item in aliases
        if item.status is AliasStatus.ACTIVE and len(item.alias) >= MIN_MATCH_CHARS
    ]
    # 长别名优先、人工核实优先，再按命中数与 ID 稳定排序。
    candidates.sort(
        key=lambda item: (
            -len(item.alias),
            0 if (item.locked or item.confidence == "high") else 1,
            -int(item.hit_count),
            item.user_id,
            item.alias_norm,
        )
    )

    seen: set[tuple[str, str]] = set()
    hits: list[AliasHintMatch] = []
    for item in candidates:
        dedupe = (item.user_id, item.alias_norm)
        if dedupe in seen:
            continue
        if not _alias_matches_text(item.alias, body, body_lower):
            continue
        seen.add(dedupe)
        profile = profile_map.get(item.user_id)
        primary_name = profile.primary_name if profile is not None else ""
        verified = bool(item.locked or item.confidence == "high")
        hits.append(
            AliasHintMatch(
                alias=item.alias,
                user_id=item.user_id,
                primary_name=primary_name,
                verified=verified,
            )
        )
        if len(hits) >= max_matches:
            break
    return hits


def render_alias_hint_block(matches: Sequence[AliasHintMatch]) -> str:
    """把本轮正文命中的别名渲染成精简对照块；无命中返回空串。"""
    if not matches:
        return ""
    has_low = any(not item.verified for item in matches)
    header = ALIAS_BLOCK_HEADER_LOW if has_low else ALIAS_BLOCK_HEADER_VERIFIED
    lines = [header]
    for item in matches:
        tag = "已核实" if item.verified else "自动提取／低置信"
        if item.primary_name and item.primary_name.casefold() != item.alias.casefold():
            lines.append(f"- {item.alias} → {item.primary_name}（id={item.user_id}，{tag}）")
        else:
            lines.append(f"- {item.alias} → id={item.user_id}（{tag}）")
    return "\n".join(lines)
