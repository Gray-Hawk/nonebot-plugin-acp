"""统一用户设置清单:`<agent_custom_dir>/user_lists.yaml`,启动缓存 + 显式重载。

名单共住一个文件(缺档自动建档,模板见包内 config_templates):
  - blacklist:          黑名单 {复合群ID: [复合用户ID, ...]}——名单账号的消息不置
    explicit/addressed,仅群聊生效(私聊不受名单影响)。
  - known_bots:         已知 bot 账号表({域}:{user_id} 复合 id,同一会话域规则)——
    发言不钉委托锚,仍可被正常响应,全局生效。
  - private_allow:      私聊 MCP 下行白名单({域}:{user_id} 复合 id,同一会话域规则)——
    允许 Agent 通过 send_file/poke_user/recall_message 等工具操作私聊的账号。
    未配置本键(或整文件缺失/坏档)时回落到管理员集合(本文件 admin_users,复合键按
    业务会话域匹配取裸 id);显式配置(含空表)以显式值为准,显式空表 = 不允许任何人。
  - admin_users:        敏感命令与管理操作的管理员集合({adapter}:{user_id} 复合 id，
    adapter 段按业务会话域匹配：onebotv11 / onebotv12 / milky / icqq / qqtpc 互相
    命中；官方 QQ 与其它平台各自隔离)。空集 = 默认 deny。手动重载先按旧集合鉴权,
    成功后再替换新集合。
  - master_users:       admin_users 中属于“主人”的子集({adapter}:{user_id} 复合 id,
    同一会话域规则),可选键。缺键 = 沿用既有架构口径(admin_users 即 master_ids,
    整组按主人呈现);显式配置(含空表)只把列出的账号当主人,其余 admin_users
    呈现为管理员。
  - allow_users:        私聊 allowlist 模式的被动聊天白名单({adapter}:{user_id} 复合
    id,同一会话域规则),仅当 chat_config.yaml 的 private_trigger = allowlist 时生效;
    与 private_allow 语义不同,不得合并。
  - allow_groups:       允许响应的群集合({adapter}:{group_id} 复合 id,同一会话域
    规则),空集 = 全部群。

纪律:文件缺失时启动补齐默认模板、缺档加载按全默认；坏档完整校验失败时启动退回全默认、重载保留旧快照；
所有名单条目统一使用 {域}:{id} 复合 id（QQ 第三方客户端统一域 qqtpc 覆盖 onebotv11/onebotv12/milky/icqq），
坏条目或旧裸 id 打 WARN 日志并跳过；各段只允许数字/字母/下划线/横线。
此文件缺档时只写一次模板,手动重载不重排、不覆盖用户已有文件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from nonebot import logger

from ..config import resolve_custom_dir
from .approvals import admin_user_ids
from .config_store import ConfigSnapshotStore
from .config_templates import USER_LISTS_TEMPLATE

_CONFIG_FILENAME = "user_lists.yaml"
# 非法条目按“字段名 + 原值”去重，避免重载反复刷同一条 WARN。
_WARNED_INVALID: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class UserLists:
    """用户设置清单快照。frozen:单轮内共享一份,显式重载后才更换。"""

    blacklist: dict[str, tuple[str, ...]] = field(default_factory=dict)
    """黑名单:{复合群ID: (复合用户ID, ...)}。仅群聊生效。"""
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


def valid_composite(value: Any) -> str | None:
    """复合 ID 校验:adapter:id 两段、各段非空且只含数字/字母/下划线/横线。"""
    if isinstance(value, bool) or not isinstance(value, str):
        return None
    s = value.strip()
    if not s or s.count(":") != 1:
        return None
    adapter, uid = s.split(":")
    if not adapter or not uid:
        return None
    if not all(c.isalnum() or c in "_-" for c in adapter):
        return None
    if not all(c.isalnum() or c in "_-" for c in uid):
        return None
    return s


def warn_invalid_composite(field_name: str, value: Any) -> None:
    """对非法或漏写冒号的复合 ID 条目输出去重 WARN 日志。"""
    marker = (field_name, repr(value))
    if marker not in _WARNED_INVALID:
        _WARNED_INVALID.add(marker)
        logger.warning(
            f"[ACP config] {field_name} 条目 {value!r} 非法（须为 <域>:<ID> 复合 ID，如 qqtpc:10001），已跳过"
        )


def parse_composite_tuple(raw: Any, field_name: str) -> tuple[str, ...]:
    """复合 id 元组:[adapter:id, ...];非 list/坏条目告警并跳过，保序去重。"""
    if not isinstance(raw, list):
        if raw is not None:
            warn_invalid_composite(field_name, raw)
        return ()
    out: list[str] = []
    for item in raw:
        cid = valid_composite(item)
        if cid is None:
            warn_invalid_composite(field_name, item)
            continue
        if cid not in out:
            out.append(cid)
    return tuple(out)


def parse_composite_set(raw: Any, field_name: str) -> set[str]:
    """复合 id 集合:[adapter:id, ...];坏条目告警并跳过，自动去重。"""
    return set(parse_composite_tuple(raw, field_name))


def _parse_blacklist(raw: Any) -> dict[str, tuple[str, ...]]:
    """黑名单:{复合群ID: [复合用户ID, ...]}。群键与成员均须为复合 id,坏条目告警并跳过。"""
    out: dict[str, tuple[str, ...]] = {}
    if not isinstance(raw, dict):
        if raw is not None:
            warn_invalid_composite("user_lists.blacklist", raw)
        return out
    for gk, gv in raw.items():
        gid = valid_composite(gk)
        if gid is None:
            warn_invalid_composite("user_lists.blacklist(group)", gk)
            continue
        if not isinstance(gv, list):
            warn_invalid_composite(f"user_lists.blacklist[{gid}]", gv)
            continue
        out[gid] = parse_composite_tuple(gv, f"user_lists.blacklist[{gid}]")
    return out


def _parse_optional_composite_tuple(raw: Any, field_name: str) -> tuple[str, ...] | None:
    """可选复合 id 元组:键缺席/形态坏 → None(按未配置回退);显式 [] → 空元组。"""
    if raw is None:
        return None
    if not isinstance(raw, list):
        warn_invalid_composite(field_name, raw)
        return None
    return parse_composite_tuple(raw, field_name)


def _parse_optional_composite_set(raw: Any, field_name: str) -> set[str] | None:
    """可选复合 id 集合:键缺席/形态坏 → None(按未配置回退);显式 [] → 空集。"""
    if raw is None:
        return None
    if not isinstance(raw, list):
        warn_invalid_composite(field_name, raw)
        return None
    return parse_composite_set(raw, field_name)


def parse_user_lists(doc: dict) -> UserLists:
    """解析 user_lists.yaml 顶层映射为 UserLists 快照。"""
    return UserLists(
        blacklist=_parse_blacklist(doc.get("blacklist")),
        known_bots=parse_composite_tuple(doc.get("known_bots"), "user_lists.known_bots"),
        private_allow=_parse_optional_composite_tuple(doc.get("private_allow"), "user_lists.private_allow"),
        admin_users=parse_composite_set(doc.get("admin_users"), "user_lists.admin_users"),
        master_users=_parse_optional_composite_set(doc.get("master_users"), "user_lists.master_users"),
        allow_users=parse_composite_set(doc.get("allow_users"), "user_lists.allow_users"),
        allow_groups=parse_composite_set(doc.get("allow_groups"), "user_lists.allow_groups"),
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
    """黑名单判定(复合 ID 同域匹配)。仅群聊生效;私聊(None 群)恒不命中。"""
    if not group_id:
        return False
    from .session import composite_matches

    for group_entry, users in load_user_lists().blacklist.items():
        if composite_matches(group_entry, adapter_name, group_id) and any(
            composite_matches(user_entry, adapter_name, user_id) for user_entry in users
        ):
            return True
    return False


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
