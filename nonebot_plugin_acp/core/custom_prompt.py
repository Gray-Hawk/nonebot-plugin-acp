"""全局附加提示词（custom_prompt.md）的模板落盘、缓存读取与包装。

定位：
- 群聊与私聊共用同一份自定义附加提示词，作为特殊规则／路由约定的单一兜底注入源；
- 路径由 ``misc_config.yaml`` 的 ``custom_prompt_file`` 控制：
  留空走 ``<custom_dir>/custom_prompt.md``，显式设置则按该路径读取（相对路径以
  ``custom_dir`` 为基准）；
- 只包含 HTML 注释或空白时不注入，避免无意义占用 token 或影响前缀缓存；
- 仅按 ``(path, mtime_ns, size)`` 做内存缓存：文件未改时零重读且渲染逐字节稳定。
"""

from __future__ import annotations

import re
from pathlib import Path

from nonebot import logger

from ..config import resolve_custom_dir
from .misc_config import MiscConfig, load_misc_config

DEFAULT_CUSTOM_PROMPT_FILENAME = "custom_prompt.md"

# 软告警阈值：超过只记告警不截断，避免悄悄截坏用户自己写的规则。
CUSTOM_PROMPT_WARN_CHARS = 4000

CUSTOM_PROMPT_TEMPLATE = (
    "<!--\n"
    "全局附加提示词（custom_prompt.md）\n"
    "- 群聊与私聊共用，作为长期记忆之外的单一兜底提示词注入源。\n"
    "- 仅包含本注释或空白时不会注入模型上下文；在下方直接写入正文即可生效。\n"
    "- 如需针对特定群聊补充兜底规则，可直接在正文中标明群号。\n"
    "- 建议保持精简；超过 4000 字符会记录日志告警，但不会自动截断。\n"
    "-->\n"
)

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

# (resolved_path_str, mtime_ns, size) -> 包装好的注入块（None 表示无有效正文）
_cache: dict[str, tuple[int, int, str | None]] = {}


def resolve_custom_prompt_path(cfg: MiscConfig | None = None) -> Path | None:
    """解析附加提示词文件路径；未配置目录且未填显式路径时返回 None。"""
    misc = cfg if cfg is not None else load_misc_config()
    raw = str(getattr(misc, "custom_prompt_file", "") or "").strip()
    base = resolve_custom_dir()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = (base / path) if base is not None else path.resolve()
        return path
    if base is None:
        return None
    return base / DEFAULT_CUSTOM_PROMPT_FILENAME


def ensure_custom_prompt_template(cfg: MiscConfig | None = None) -> Path | None:
    """若附加提示词文件尚未创建，自动生成带说明注释的空模板。"""
    path = resolve_custom_prompt_path(cfg)
    if path is None:
        return None
    try:
        if path.exists():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(CUSTOM_PROMPT_TEMPLATE, encoding="utf-8")
        logger.info(f"[ACP] 已生成默认附加提示词模板: {path}")
        return path
    except OSError as exc:
        logger.warning(f"[ACP] 创建附加提示词模板失败 ({path}): {exc}")
        return None


def strip_template_comments(raw: str) -> str:
    """剥离 HTML 注释并去除首尾空白，保留 Markdown 标题与普通正文。"""
    return _HTML_COMMENT_RE.sub("", raw or "").strip()


def build_custom_prompt_block(cfg: MiscConfig | None = None) -> str | None:
    """读取并包装附加提示词；文件缺失、不可读或无有效正文时返回 None。"""
    path = resolve_custom_prompt_path(cfg)
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        _cache.pop(str(path), None)
        return None
    if not path.is_file():
        return None

    key = str(path)
    cached = _cache.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning(f"[ACP] 读取附加提示词失败 ({path}): {exc}")
        return None

    body = strip_template_comments(raw)
    if not body:
        _cache[key] = (st.st_mtime_ns, st.st_size, None)
        return None

    if len(body) > CUSTOM_PROMPT_WARN_CHARS:
        logger.warning(
            f"[ACP] custom_prompt 正文较长 ({len(body)} chars > {CUSTOM_PROMPT_WARN_CHARS}): {path}"
        )

    block = f"<custom_prompt>\n{body}\n</custom_prompt>"
    _cache[key] = (st.st_mtime_ns, st.st_size, block)
    return block


def clear_cache() -> None:
    """清空内存缓存（单测或重载辅助）。"""
    _cache.clear()
