"""mcp_tools.yaml：可选扩展 MCP 工具选择配置的不可变快照。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nonebot import logger

from ..config import resolve_custom_dir
from .config_store import ConfigSnapshotStore
from .config_templates import MCP_TOOLS_CONFIG_TEMPLATE
from .mcp_tools import expand_optional_tools

_DEFAULT_ENABLED: tuple[str, ...] = ("vision_utils",)


@dataclass(frozen=True)
class McpToolsConfig:
    """mcp_tools.yaml 的不可变快照；实际 MCP 工具注册在启动期定型（重启生效）。"""

    enabled: tuple[str, ...] = _DEFAULT_ENABLED
    resolved_tools: frozenset[str] = frozenset({"inspect_image_region", "decode_qr_code"})


def parse_mcp_tools_config(doc: Any) -> McpToolsConfig:
    if not isinstance(doc, dict):
        return McpToolsConfig()
    if "enabled" not in doc:
        raw_entries: tuple[str, ...] = _DEFAULT_ENABLED
    else:
        raw = doc.get("enabled")
        if raw is None:
            raw_entries = ()
        elif isinstance(raw, list):
            raw_entries = tuple(str(item).strip() for item in raw if str(item or "").strip())
        else:
            logger.warning("[mcp_tools] enabled 字段非列表，回退默认 vision_utils")
            raw_entries = _DEFAULT_ENABLED

    resolved, unknown = expand_optional_tools(raw_entries)
    if unknown:
        logger.warning(f"[mcp_tools] 跳过未识别的扩展工具／合集条目: {list(unknown)}")
    return McpToolsConfig(enabled=raw_entries, resolved_tools=resolved)


def _path() -> Path | None:
    base = resolve_custom_dir()
    return (base / "mcp_tools.yaml") if base is not None else None


_store = ConfigSnapshotStore(
    label="mcp_tools",
    path_provider=_path,
    parser=parse_mcp_tools_config,
    default_factory=McpToolsConfig,
    default_content=MCP_TOOLS_CONFIG_TEMPLATE,
)


def load_mcp_tools_config() -> McpToolsConfig:
    return _store.get()
