"""统一用户设置清单:`<agent_custom_dir>/user_lists.yaml`,启动缓存 + 显式重载。

名单共住一个文件(缺档自动建档,模板见包内 config_templates):
  - blacklist:          全局黑名单（裸 ID 列表）——覆盖所有群聊与私聊。群聊为软拉黑
    （不置 explicit/addressed、不触发关键词与戳一戳，消息照常入 buffer）；私聊直接静默丢弃。
  - known_bots:         已知 bot 账号表（裸 ID 列表）——
    发言不钉委托锚,照常可被响应,全局生效。
  - private_allow:      私聊 MCP 白名单（裸 ID 列表）——
    允许 Agent 通过 send_file/poke_user/recall_message 等工具操作私聊的账号。
    未配置本键(或整文件缺失/坏档)时回落到管理员集合(本文件 admin_users);
    显式配置(含空表)以显式值为准,显式空表 = 不允许任何人。
  - admin_users:        敏感命令与管理操作的管理员集合（裸 ID 列表）。空集 = 默认 deny。
    手动重载先按旧集合鉴权,成功后再替换新集合。
  - master_users:       admin_users 中属于“主人”的唯一账号（裸 ID 列表）,可选键。
    缺键 = 沿用既有架构口径(admin_users 即 master_ids,整组按主人呈现);
    显式配置(含空表)时仅支持单个主人账号,填写多项时按书写顺序仅保留第一条有效条目并输出 WARN 日志,
    其余 admin_users 呈现为管理员。
  - allow_users:        私聊白名单（裸 ID 列表）,仅当 chat_config.yaml 的
    private_trigger = allowlist 时生效;与 private_allow 语义不同,不得合并。
  - allow_groups:       群聊白名单（裸群号列表）,空集 = 全部群。

纪律:文件缺失时启动补齐默认模板、缺档加载按全默认；坏档完整校验失败时启动退回全默认、重载保留旧快照；
所有名单条目在 YAML 中统一填写不含域前缀的裸 ID（加载进内存时按 .env 的 AGENT_SCOPE 附加 ``{scope}:`` 前缀）；
包含冒号或格式非法的条目打 WARN 日志并跳过；各段只允许数字/字母/下划线/横线。
此文件缺档时只写一次模板,手动重载不重排、不覆盖用户已有文件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from nonebot import logger

from ..adapter_norm import valid_bare_id
from ..config import configured_scope, resolve_custom_dir
from .approvals import admin_user_ids
from .config_store import ConfigSnapshotStore
from .config_templates import USER_LISTS_TEMPLATE

_CONFIG_FILENAME = "user_lists.yaml"
# 非法条目按“字段名 + 原值”去重，避免重载反复刷同一条 WARN。
_WARNED_INVALID: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class UserLists:
    """用户设置清单快照。frozen:单轮内共享一份,显式重载后才更换。"""

    blacklist: tuple[str, ...] = ()
    """全局黑名单（内部按 {scope}:{user_id} 存放）。群聊软拉黑，私聊静默丢弃。"""
    known_bots: tuple[str, ...] = ()
    """已知 bot 账号表({域}:{user_id} 复合 id,全局生效)。"""
    private_allow: tuple[str, ...] | None = None
    """私聊 MCP 下行白名单({域}:{user_id} 复合 id)。None = 未配置 → 回落管理员
    集合(见 private_allowed,读本文件 admin_users);显式配置(含空表)以显式值为准。"""
    admin_users: set[str] = field(default_factory=set)
    """管理员集合({adapter}:{user_id} 复合 id)。空集 = 默认 deny。"""
    master_users: set[str] | None = None
    """主人子集({adapter}:{user_id} 复合 id)。None = 未配置,整组 admin_users 即主人
    (与 active_session 的 master_ids 口径一致);显式空集 = 没有主人,全部按管理员。"""
    allow_users: set[str] = field(default_factory=set)
    """私聊 allowlist 被动聊天白名单({adapter}:{user_id} 复合 id)。与 private_allow 不混。"""
    allow_groups: set[str] = field(default_factory=set)
    """允许响应的群集合({adapter}:{group_id} 复合 id)。空集 = 全部群。"""


def warn_invalid_id(field_name: str, value: Any) -> None:
    """对非法或带域前缀的裸 ID 条目输出去重 WARN 日志。"""
    marker = (field_name, repr(value))
    if marker not in _WARNED_INVALID:
        _WARNED_INVALID.add(marker)
        if isinstance(value, str) and ":" in value:
            logger.warning(
                f"[ACP config] {field_name} 条目 {value!r} 包含域前缀"
                "（须为不含前缀的裸 ID，如 10001；作用域由 .env 的 AGENT_SCOPE 统一指定），已跳过"
            )
        else:
            logger.warning(
                f"[ACP config] {field_name} 条目 {value!r} 非法"
                "（须为裸 ID，仅允许数字、字母、下划线与横线，如 10001），已跳过"
            )


def parse_scoped_id_tuple(raw: Any, field_name: str, *, scope: str | None = None) -> tuple[str, ...]:
    """裸 ID 元组：严格校验不含冒号，加载进内存时附加 ``{scope}:`` 前缀；坏条目告警并跳过，保序去重。"""
    if not isinstance(raw, list):
        if raw is not None:
            warn_invalid_id(field_name, raw)
        return ()
    resolved_scope = (scope or configured_scope()).strip().lower()
    out: list[str] = []
    for item in raw:
        bid = valid_bare_id(item)
        if bid is None:
            warn_invalid_id(field_name, item)
            continue
        cid = f"{resolved_scope}:{bid}"
        if cid not in out:
            out.append(cid)
    return tuple(out)


def parse_scoped_id_set(raw: Any, field_name: str, *, scope: str | None = None) -> set[str]:
    """裸 ID 集合：严格校验不含冒号，加载进内存时附加 ``{scope}:`` 前缀；坏条目告警并跳过，自动去重。"""
    return set(parse_scoped_id_tuple(raw, field_name, scope=scope))


def _parse_optional_scoped_tuple(raw: Any, field_name: str) -> tuple[str, ...] | None:
    """可选裸 ID 元组:键缺席/形态坏 → None(按未配置回退);显式 [] → 空元组。"""
    if raw is None:
        return None
    if not isinstance(raw, list):
        warn_invalid_id(field_name, raw)
        return None
    return parse_scoped_id_tuple(raw, field_name)


def _parse_master_users(raw: Any) -> set[str] | None:
    """主人账号（可选）：仅支持单个有效裸 ID；多项时按书写顺序保留第一条并告警。"""
    items = _parse_optional_scoped_tuple(raw, "user_lists.master_users")
    if items is None:
        return None
    if not items:
        return set()
    if len(items) > 1:
        marker = ("user_lists.master_users.extra", repr(items))
        if marker not in _WARNED_INVALID:
            _WARNED_INVALID.add(marker)
            logger.warning(
                f"[ACP config] user_lists.master_users 仅支持单个主人账号，检测到 {len(items)} 条，"
                f"仅保留第一条 {items[0]!r}，其余 {list(items[1:])!r} 已忽略"
            )
    return {items[0]}


def parse_user_lists(doc: dict) -> UserLists:
    """解析 user_lists.yaml 顶层映射为 UserLists 快照（所有 ID 在内存中按 AGENT_SCOPE 拼回）。"""
    return UserLists(
        blacklist=parse_scoped_id_tuple(doc.get("blacklist"), "user_lists.blacklist"),
        known_bots=parse_scoped_id_tuple(doc.get("known_bots"), "user_lists.known_bots"),
        private_allow=_parse_optional_scoped_tuple(doc.get("private_allow"), "user_lists.private_allow"),
        admin_users=parse_scoped_id_set(doc.get("admin_users"), "user_lists.admin_users"),
        master_users=_parse_master_users(doc.get("master_users")),
        allow_users=parse_scoped_id_set(doc.get("allow_users"), "user_lists.allow_users"),
        allow_groups=parse_scoped_id_set(doc.get("allow_groups"), "user_lists.allow_groups"),
    )


def _path():
    base = resolve_custom_dir()
    return base / _CONFIG_FILENAME if base else None


_store = ConfigSnapshotStore(
    label="user_lists",
    path_provider=_path,
    parser=parse_user_lists,
    default_factory=UserLists,
    default_content=USER_LISTS_TEMPLATE,
)


def load_user_lists() -> UserLists:
    """返回启动加载或最近一次显式重载后的缓存快照；不再每次读盘。"""
    return _store.get()


def is_blacklisted(adapter_name: str, group_id: str | None, user_id: str) -> bool:
    """全局黑名单判定（同域匹配，覆盖所有群聊与私聊）。"""
    del group_id
    from .session import composite_matches

    return any(
        composite_matches(entry, adapter_name, user_id)
        for entry in load_user_lists().blacklist
    )


def is_known_bot(adapter_name: str, user_id: str) -> bool:
    """已知 bot 账号判定(复合 ID 同域匹配,全局生效)。"""
    from .session import composite_matches

    return any(
        composite_matches(entry, adapter_name, user_id)
        for entry in load_user_lists().known_bots
    )


def authority_role(adapter_name: str, user_id: str) -> str | None:
    """把现有权限事实映射成呈现档位:``"master"`` / ``"admin"`` / ``None``。

    唯一权限来源是 ``admin_users``;``master_users`` 只是它的可选细分子集,
    不另建一套身份表。缺键时整组管理员按主人呈现——这不是新约定,
    而是沿用 active_session 里 ``master_ids=admin_users`` 的既有口径;
    显式配置后只有子集是主人,其余是管理员。非管理员一律 None(普通用户)。
    """
    lists = load_user_lists()
    admins = set(admin_user_ids(set(lists.admin_users), adapter_name))
    if user_id not in admins:
        return None
    if lists.master_users is None:
        return "master"
    masters = set(admin_user_ids(set(lists.master_users), adapter_name))
    return "master" if user_id in masters else "admin"


def private_allowed(adapter_name: str, user_id: str) -> bool:
    """私聊 MCP 下行白名单硬闸(复合 ID 同域匹配)。

    显式配置了 private_allow(含空表)以显式值为准;未配置时回落本文件
    admin_users(复合键按业务会话域匹配取裸 id),不再读 plugin_config。
    """
    lists = load_user_lists()
    if lists.private_allow is not None:
        from .session import composite_matches

        return any(
            composite_matches(entry, adapter_name, user_id)
            for entry in lists.private_allow
        )
    return user_id in set(admin_user_ids(set(lists.admin_users), adapter_name))
