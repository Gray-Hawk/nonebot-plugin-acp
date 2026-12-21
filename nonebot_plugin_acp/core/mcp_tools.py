"""本插件反向 MCP server 已登记的工具名（安全白名单与可选扩展分组的唯一来源）。

核心聊天桥工具始终常驻；可选扩展工具按 ``mcp_tools.yaml`` 的选择列表在启动期登记。
AGY 适配器的 MCP 自动放行仅覆盖“核心聊天桥工具 + 纯本地只读且带聊天隔离的扩展工具”
（``NBMCP_AUTO_ALLOW_TOOL_NAMES``），带外网请求或上传能力的扩展工具与自动放行解耦，
防止勾选可见后一刀切免审。

测试 ``tests.test_acp_agy_adapter`` 用 AST 核对 ``NBMCP_TOOL_NAMES`` 与
``mcp/server.py`` 里实际声明的 MCP 工具函数名一致：新增／改名工具而忘了同步这里会被直接抓出来。
"""

from __future__ import annotations

from collections.abc import Iterable

# 核心聊天桥工具：始终启用，不受 mcp_tools.yaml 开关影响。
NBMCP_CORE_TOOL_NAMES: frozenset[str] = frozenset({
    "send_file",
    "recall_message",
    "poke_user",
    "get_recent_messages",
    "get_message_images",
    "search_sticker_library",
    "get_message_files",
    "browse_group_files",
    "download_group_file",
    "submit_control",
    "send_reply",
    "get_background_tasks",
})

# 可选扩展预设合集（合集名 -> 原子工具名元组）。
NBMCP_OPTIONAL_TOOL_BUNDLES: dict[str, tuple[str, ...]] = {
    "vision_utils": ("inspect_image_region", "decode_qr_code"),
    "anime_media": ("booru_search", "reverse_image_search"),
    "web_read": ("web_fetch", "web_fetch_image"),
}

# 纯本地只读且严格遵守 CallerScope 聊天隔离的可选工具：可纳入本 server 自动放行白名单。
NBMCP_LOCAL_SAFE_OPTIONAL_TOOLS: frozenset[str] = frozenset({
    "inspect_image_region",
    "decode_qr_code",
})

# 带外网请求或图片上传能力的可选工具：可见性与自动免审解耦，不进默认自动放行集合。
NBMCP_NETWORK_OPTIONAL_TOOLS: frozenset[str] = frozenset({
    "booru_search",
    "reverse_image_search",
    "web_fetch",
    "web_fetch_image",
})

NBMCP_OPTIONAL_TOOL_NAMES: frozenset[str] = (
    NBMCP_LOCAL_SAFE_OPTIONAL_TOOLS | NBMCP_NETWORK_OPTIONAL_TOOLS
)

# AGY 适配器自动放行的精确工具白名单（核心桥 + 纯本地只读扩展）。
NBMCP_AUTO_ALLOW_TOOL_NAMES: frozenset[str] = (
    NBMCP_CORE_TOOL_NAMES | NBMCP_LOCAL_SAFE_OPTIONAL_TOOLS
)

# 本插件 MCP server 声明的全部工具全集（AST 核对真源）。
NBMCP_TOOL_NAMES: frozenset[str] = (
    NBMCP_CORE_TOOL_NAMES | NBMCP_OPTIONAL_TOOL_NAMES
)


def expand_optional_tools(entries: Iterable[str]) -> tuple[frozenset[str], tuple[str, ...]]:
    """把 mcp_tools.yaml 中的合集名／单项工具名展开为合法可选工具集合与未知项元组。"""
    resolved: set[str] = set()
    unknown: list[str] = []
    for raw in entries:
        item = str(raw or "").strip()
        if not item:
            continue
        if item in NBMCP_OPTIONAL_TOOL_BUNDLES:
            resolved.update(NBMCP_OPTIONAL_TOOL_BUNDLES[item])
        elif item in NBMCP_OPTIONAL_TOOL_NAMES:
            resolved.add(item)
        else:
            if item not in unknown:
                unknown.append(item)
    return frozenset(resolved), tuple(unknown)
