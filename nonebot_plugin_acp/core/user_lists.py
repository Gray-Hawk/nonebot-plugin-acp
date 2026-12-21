"""统一用户设置清单:`<agent_custom_dir>/user_lists.yaml`,启动缓存 + 显式重载。

名单按“访问控制层”与“用户组等级”两层收口(缺档自动建档,模板见包内 config_templates):
  一、访问控制层（独立于用户组体系）：
  - blacklist:          全局黑名单（裸 ID 列表）——最高优先级，覆盖所有群聊与私聊。
    压制全部访问权限配置与用户组：私聊直接静默丢弃；群聊软拉黑（不置 explicit/addressed、
    不触发关键词与戳一戳，消息照常入 buffer 并在聊天行头标为 [黑名单]）。
  - allow_users:        私聊访问白名单（裸 ID 列表）——统一管控私聊入站聊天与私聊 MCP
    主动下行操作（send_file／poke_user／recall_message 等）；仅在 chat_config.yaml 的
    private_trigger = allowlist 时生效，仅受 blacklist 压制，与用户组等级互不干扰。
  - allow_groups:       群聊白名单（裸群号列表），空集 = 全部群。

  二、用户组等级（仅对未被拉黑的可访问账号生效，冲突一律按更低等级执行与显示）：
  - known_bots:         已知 bot 账号表（最低用户组）——发言不钉委托锚、受 bot 回复延迟约束，
    冲突时压制 admin_users 与 master_users。
  - 普通用户:            未命中任何特殊用户组时的默认档位。
  - admin_users:        管理员集合——敏感命令与管理操作权限，空集 = 默认 deny。
    手动重载先按旧集合鉴权，成功后再替换新集合。
  - master_users:       主人账号（最高用户组，admin_users 的可选唯一子集，正常包含不算冲突）。
    缺键 = 沿用既有架构口径(admin_users 即 master_ids，整组按主人呈现)；
    显式配置(含空表)时仅支持单个主人账号，填写多项时按书写顺序仅保留第一条有效条目并输出 WARN 日志，
    其余 admin_users 呈现为管理员。

纪律:文件缺失时启动补齐默认模板、缺档加载按全默认；坏档完整校验失败时启动退回全默认、重载保留旧快照；
所有名单条目在 YAML 中统一填写不含域前缀的裸 ID（加载进内存时按 .env 的 AGENT_SCOPE 附加 ``{scope}:`` 前缀）；
包含冒号或格式非法的条目打 WARN 日志并跳过；各段只允许数字/字母/下划线/横线。
此文件缺档时只写一次模板,手动重载不重排、不覆盖用户已有文件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

from nonebot import logger

from ..adapter_norm import valid_bare_id
from ..config import configured_scope, resolve_custom_dir
from .approvals import admin_user_ids
from .config_store import ConfigSnapshotStore
from .config_templates import USER_LISTS_TEMPLATE

_CONFIG_FILENAME = "user_lists.yaml"
# 非法条目或冲突降级按“(字段名, 关键值)”去重，避免重载反复刷同一条 WARN。
_WARNED_INVALID: set[tuple[str, str]] = set()


class UserGroup(IntEnum):
    """可访问用户的用户组等级（从低到高；冲突一律按更低等级执行与显示）。

    访问控制层（blacklist / allow_users / allow_groups）独立于本等级体系：
    黑名单连访问都不允许，不进入用户组体系。
    """

    KNOWN_BOT = 0
    USER = 1
    ADMIN = 2
    MASTER = 3


@dataclass(frozen=True)
class UserLists:
    """用户设置清单快照。frozen:单轮内共享一份,显式重载后才更换。"""

    blacklist: tuple[str, ...] = ()
    """全局黑名单（内部按 {scope}:{user_id} 存放）。压过全部访问配置与用户组。"""
    known_bots: tuple[str, ...] = ()
    """已知 bot 账号表({域}:{user_id} 复合 id,最低用户组,全局生效)。"""
    admin_users: set[str] = field(default_factory=set)
    """管理员集合({adapter}:{user_id} 复合 id)。空集 = 默认 deny。"""
    master_users: set[str] | None = None
    """主人子集({adapter}:{user_id} 复合 id)。None = 未配置,整组 admin_users 即主人
    (与 active_session 的 master_ids 口径一致);显式空集 = 没有主人,全部按管理员。"""
    allow_users: set[str] = field(default_factory=set)
    """私聊访问白名单({adapter}:{user_id} 复合 id)，私聊入站与私聊 MCP 共用。"""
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


def _warn_conflict(target_field: str, blocker_field: str, entry: str, reason: str) -> None:
    """对权限分层冲突导致的剔除输出去重 WARN 日志。"""
    marker = (f"{target_field}<-{blocker_field}", entry)
    if marker not in _WARNED_INVALID:
        _WARNED_INVALID.add(marker)
        logger.warning(
            f"[ACP config] {target_field} 中的 {entry!r} 同时存在于 {blocker_field}，"
            f"{reason}，已忽略 {target_field} 中的该条目"
        )


def _strip_from_tuple(
    items: tuple[str, ...],
    blocked: set[str],
    *,
    target_field: str,
    blocker_field: str,
    reason: str,
) -> tuple[str, ...]:
    if not items or not blocked:
        return items
    kept: list[str] = []
    for entry in items:
        if entry in blocked:
            _warn_conflict(target_field, blocker_field, entry, reason)
            continue
        kept.append(entry)
    return tuple(kept)


def _strip_from_set(
    items: set[str],
    blocked: set[str],
    *,
    target_field: str,
    blocker_field: str,
    reason: str,
) -> set[str]:
    if not items or not blocked:
        return items
    kept: set[str] = set()
    for entry in sorted(items):
        if entry in blocked:
            _warn_conflict(target_field, blocker_field, entry, reason)
            continue
        kept.add(entry)
    return kept


def parse_user_lists(doc: dict) -> UserLists:
    """解析 user_lists.yaml 顶层映射为 UserLists 快照（所有 ID 在内存中按 AGENT_SCOPE 拼回）。

    按两层口径做冲突收口：
    1. 访问控制层：blacklist 最高优先级，压制 allow_users 与全部用户组（known_bots／admin_users／master_users）；
    2. 用户组等级：known_bots 为最低用户组，冲突时压制 admin_users／master_users（不压制独立访问权限 allow_users）。
    显式配置的 master_users 若被剔空，保持为空集 set() 而不回退为 None。
    """
    blacklist = parse_scoped_id_tuple(doc.get("blacklist"), "user_lists.blacklist")
    known_bots = parse_scoped_id_tuple(doc.get("known_bots"), "user_lists.known_bots")
    admin_users = parse_scoped_id_set(doc.get("admin_users"), "user_lists.admin_users")
    master_users = _parse_master_users(doc.get("master_users"))
    allow_users = parse_scoped_id_set(doc.get("allow_users"), "user_lists.allow_users")
    allow_groups = parse_scoped_id_set(doc.get("allow_groups"), "user_lists.allow_groups")

    bl_set = set(blacklist)
    if bl_set:
        bl_reason = "按黑名单最高优先级执行"
        allow_users = _strip_from_set(
            allow_users, bl_set,
            target_field="user_lists.allow_users",
            blocker_field="user_lists.blacklist",
            reason=bl_reason,
        )
        known_bots = _strip_from_tuple(
            known_bots, bl_set,
            target_field="user_lists.known_bots",
            blocker_field="user_lists.blacklist",
            reason=bl_reason,
        )
        admin_users = _strip_from_set(
            admin_users, bl_set,
            target_field="user_lists.admin_users",
            blocker_field="user_lists.blacklist",
            reason=bl_reason,
        )
        if master_users is not None:
            master_users = _strip_from_set(
                master_users, bl_set,
                target_field="user_lists.master_users",
                blocker_field="user_lists.blacklist",
                reason=bl_reason,
            )

    bot_set = set(known_bots)
    if bot_set:
        bot_reason = "按较低用户组等级 known_bots 执行"
        admin_users = _strip_from_set(
            admin_users, bot_set,
            target_field="user_lists.admin_users",
            blocker_field="user_lists.known_bots",
            reason=bot_reason,
        )
        if master_users is not None:
            master_users = _strip_from_set(
                master_users, bot_set,
                target_field="user_lists.master_users",
                blocker_field="user_lists.known_bots",
                reason=bot_reason,
            )

    return UserLists(
        blacklist=blacklist,
        known_bots=known_bots,
        admin_users=admin_users,
        master_users=master_users,
        allow_users=allow_users,
        allow_groups=allow_groups,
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
    """已知 bot 账号判定(复合 ID 同域匹配,全局生效；黑名单优先压制)。"""
    if is_blacklisted(adapter_name, None, user_id):
        return False
    from .session import composite_matches

    return any(
        composite_matches(entry, adapter_name, user_id)
        for entry in load_user_lists().known_bots
    )


def authority_role(adapter_name: str, user_id: str) -> str | None:
    """把现有权限事实映射成管理权限档位:``"master"`` / ``"admin"`` / ``None``。

    黑名单与已知 bot（最低用户组）均压制管理员与主人身份，直接返回 None。
    唯一管理权限来源是 ``admin_users``；``master_users`` 是它的可选唯一子集（正常包含不算冲突）。
    缺键时整组管理员按主人呈现；显式配置后只有子集是主人，其余是管理员。
    """
    if is_blacklisted(adapter_name, None, user_id) or is_known_bot(adapter_name, user_id):
        return None
    lists = load_user_lists()
    admins = set(admin_user_ids(set(lists.admin_users), adapter_name))
    if user_id not in admins:
        return None
    if lists.master_users is None:
        return "master"
    masters = set(admin_user_ids(set(lists.master_users), adapter_name))
    return "master" if user_id in masters else "admin"


def user_group(adapter_name: str, user_id: str) -> UserGroup | None:
    """按统一分层口径返回账号的用户组等级；命中黑名单时返回 None（不进入用户组体系）。"""
    if is_blacklisted(adapter_name, None, user_id):
        return None
    if is_known_bot(adapter_name, user_id):
        return UserGroup.KNOWN_BOT
    role = authority_role(adapter_name, user_id)
    if role == "master":
        return UserGroup.MASTER
    if role == "admin":
        return UserGroup.ADMIN
    return UserGroup.USER


def private_allowed(
    adapter_name: str,
    user_id: str,
    *,
    lists: UserLists | None = None,
    private_trigger: str | None = None,
) -> bool:
    """统一私聊访问判定（私聊入站与私聊 MCP 主动下行共用同一口径）。

    规则：
    1. 须属于当前配置的业务会话域且非空 ID；
    2. 命中黑名单一律拒绝；
    3. private_trigger == "allowlist" 时须命中 allow_users；
    4. private_trigger == "all" 时放行同域下全部非黑名单账号。
    """
    from .chat_config import load_chat_config
    from .session import composite_matches, same_session_domain

    if not user_id or not same_session_domain(adapter_name, configured_scope()):
        return False
    snap = lists if lists is not None else load_user_lists()
    if any(composite_matches(entry, adapter_name, user_id) for entry in snap.blacklist):
        return False
    trigger = private_trigger if private_trigger is not None else load_chat_config().private_trigger
    if trigger == "allowlist":
        return any(
            composite_matches(entry, adapter_name, user_id)
            for entry in snap.allow_users
        )
    return True
