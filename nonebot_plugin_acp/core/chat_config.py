"""chat_config.yaml：私聊、群聊、历史与主动巡查的不可变配置快照。"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

from ..config import resolve_custom_dir
from .config_fields import (
    bool_field,
    choice_field,
    int_field,
    str_field,
    str_set_field,
)
from .config_store import ConfigSnapshotStore
from .config_templates import CHAT_CONFIG_TEMPLATE


OUTPUT_MODES: tuple[str, ...] = ("tool", "section")


@dataclass(frozen=True)
class ChatConfig:
    gemini_strict_mode: bool = False  # 重启生效，启动期快照
    output_mode: str = "tool"  # 重启生效，启动期快照；tool=纯工具输出，section=§ 信封流式输出
    reply_debounce_sec: int = 3
    reply_segment_interval_sec: int = 3
    private_trigger: str = "all"
    group_trigger: str = "at"
    keywords: set[str] = field(default_factory=set)
    anchor_max_age_sec: int = 150
    task_anchor_enabled: bool = True
    reply_delay_for_bot_sec: int = 0
    long_reply_forward: bool = True
    rate_limit_emoji_id: int = 96
    active_session_timeout_sec: int = 0
    active_session_ttl_sec: int = 300  # 重启生效
    history_message_limit: int = 10
    ignore_prefix: set[str] = field(default_factory=set)
    session_idle_reset_sec: int = 7200
    session_idle_reset_exempt: dict[str, set[str]] = field(
        default_factory=lambda: {"private": set(), "group": set()}
    )
    session_auto_compress_sec: int = 900
    session_cache_keepalive_sec: int = 0
    proactive_interval_sec: int = 0
    proactive_jitter_sec: int = 0
    proactive_window_sec: int = 300
    proactive_groups: set[str] = field(default_factory=set)
    mcp_recent_limit_max: int = 50
    forward_extract_max_chars: int = 2000
    greet_on_join: bool = False

    def proactive_group_enabled(self, adapter: str, group_id: str) -> bool:
        """该群是否在主动发言范围内（空集 = 全部群）。

        ``proactive_groups`` 在配置中填写裸群号，加载时按 ``AGENT_SCOPE`` 拼为
        ``{scope}:{group_id}`` 并按业务会话域匹配。
        """
        if not self.proactive_groups:
            return True
        from .session import composite_matches

        return any(composite_matches(entry, adapter, group_id) for entry in self.proactive_groups)

    def idle_reset_exempt(
        self, adapter: str, *, is_private: bool, user_id: str, group_id: str | None
    ) -> bool:
        """该会话是否豁免会话定时清理(clear)。

        按会话形态读取 ``session_idle_reset_exempt`` 下的 ``private`` / ``group``
        列表，条目按复合 ID 业务会话域匹配；私聊与群聊互不豁免。
        """
        from .session import composite_matches

        if is_private:
            entries = self.session_idle_reset_exempt.get("private", ())
            return any(composite_matches(entry, adapter, user_id) for entry in entries)
        if not group_id:
            return False
        entries = self.session_idle_reset_exempt.get("group", ())
        return any(composite_matches(entry, adapter, group_id) for entry in entries)


def _parse_idle_reset_exempt(raw) -> dict[str, set[str]]:
    """解析 ``{private: [...], group: [...]}`` 豁免映射；旧列表或坏条目打 WARN 并跳过。"""
    empty: dict[str, set[str]] = {"private": set(), "group": set()}
    if raw is None:
        return empty
    from nonebot import logger

    from .user_lists import parse_scoped_id_set

    if not isinstance(raw, dict):
        logger.warning(
            "[ACP config] chat_config.session_idle_reset_exempt 须为 {private: [...], group: [...]} 映射，"
            f"当前值 {raw!r} 已忽略（旧列表格式请迁移为分键裸 ID）"
        )
        return empty
    for extra in raw:
        if extra not in ("private", "group"):
            logger.warning(
                f"[ACP config] chat_config.session_idle_reset_exempt 包含未知子键 {extra!r}，已忽略"
            )
    return {
        "private": parse_scoped_id_set(raw.get("private"), "chat_config.session_idle_reset_exempt.private"),
        "group": parse_scoped_id_set(raw.get("group"), "chat_config.session_idle_reset_exempt.group"),
    }


def parse_chat_config(doc: dict) -> ChatConfig:
    from .user_lists import parse_scoped_id_set

    return ChatConfig(
        gemini_strict_mode=bool_field(doc, "gemini_strict_mode", False),
        output_mode=choice_field(doc, "output_mode", "tool", OUTPUT_MODES),
        reply_debounce_sec=int_field(doc, "reply_debounce_sec", 3),
        reply_segment_interval_sec=int_field(doc, "reply_segment_interval_sec", 3, min_v=0),
        private_trigger=choice_field(doc, "private_trigger", "all", ("all", "allowlist")),
        group_trigger=choice_field(doc, "group_trigger", "at", ("keyword", "at")),
        keywords=str_set_field(doc, "keywords", set()),
        anchor_max_age_sec=int_field(doc, "anchor_max_age_sec", 150, min_v=1),
        task_anchor_enabled=bool_field(doc, "task_anchor_enabled", True),
        reply_delay_for_bot_sec=int_field(doc, "reply_delay_for_bot_sec", 0),
        long_reply_forward=bool_field(doc, "long_reply_forward", True),
        rate_limit_emoji_id=int_field(doc, "rate_limit_emoji_id", 96),
        active_session_timeout_sec=int_field(doc, "active_session_timeout_sec", 0),
        active_session_ttl_sec=int_field(doc, "active_session_ttl_sec", 300, min_v=1),
        history_message_limit=int_field(doc, "history_message_limit", 10, min_v=1),
        ignore_prefix=str_set_field(doc, "ignore_prefix", set()),
        session_idle_reset_sec=int_field(doc, "session_idle_reset_sec", 7200),
        session_idle_reset_exempt=_parse_idle_reset_exempt(doc.get("session_idle_reset_exempt")),
        session_auto_compress_sec=int_field(doc, "session_auto_compress_sec", 900),
        session_cache_keepalive_sec=int_field(doc, "session_cache_keepalive_sec", 0),
        proactive_interval_sec=int_field(doc, "proactive_interval_sec", 0),
        proactive_jitter_sec=int_field(doc, "proactive_jitter_sec", 0),
        proactive_window_sec=int_field(doc, "proactive_window_sec", 300, min_v=1),
        proactive_groups=parse_scoped_id_set(doc.get("proactive_groups"), "chat_config.proactive_groups"),
        mcp_recent_limit_max=int_field(doc, "mcp_recent_limit_max", 50, min_v=1),
        forward_extract_max_chars=int_field(doc, "forward_extract_max_chars", 2000, min_v=1),
        greet_on_join=bool_field(doc, "greet_on_join", False),
    )


def _path():
    base = resolve_custom_dir()
    return base / "chat_config.yaml" if base else None


_store = ConfigSnapshotStore(
    label="chat_config",
    path_provider=_path,
    parser=parse_chat_config,
    default_factory=ChatConfig,
    default_content=CHAT_CONFIG_TEMPLATE,
)


def load_chat_config() -> ChatConfig:
    """返回启动或最近一次手动重载后的缓存快照。"""
    return _store.get()


@lru_cache(maxsize=1)
def gemini_strict_mode() -> bool:
    """启动期定型的 Gemini 严格模式开关（缺省 false）。

    与 ``misc_config.startup_command_prefix`` 同一“启动定型、重启生效”模式：
    首次读取（插件运行期第一条入站／系统提示拼装）缓存取值，之后
    ``/reload-config`` 只换配置快照、不重跑启动初始化，因此本函数不跟随。
    入站门禁与 systemPrompt 投影必须共用这一份取值，避免热重载后“门禁换了、
    提示词还是旧的”的半更新状态；重启（新进程）自然重新定型。
    """
    return load_chat_config().gemini_strict_mode


@lru_cache(maxsize=1)
def output_mode() -> str:
    """启动期定型的消息输出模式（缺省 tool：纯工具输出；可选 section：§ 信封流式输出）。

    与 ``gemini_strict_mode`` 同一“启动定型、重启生效”模式：系统提示词、MCP 工具清单
    与运行时出站通道必须共用这一份取值，避免热重载后三处口径分裂。
    """
    return load_chat_config().output_mode


def idle_actions_enabled(cfg: ChatConfig | None = None, *, scanner=None) -> bool:
    """检查当前注册的动作是否有任一项启用。"""
    from ..tasks.idle_actions import idle_action_scanner

    current = cfg if cfg is not None else load_chat_config()
    return any(action.is_enabled(current) for action in (scanner or idle_action_scanner).registered_actions())
