"""nonebot-plugin-acp 全屏配置实用程序（基于 Textual）。

核心特性：
- 保留 BIOS 式零冲突操作逻辑（1 行紧凑列表、▸ 整页钻入子页、居中弹窗改值、Esc 逐层返回）；
- 素净现代暗色终端配色（全直角细线，无花哨卡片与多余括号）；
- 以 ``core.config_templates`` 为单一真源自动覆盖全部 7 份配置、100 个配置项；
- 列表、字典、环境变量、压缩阶梯均提供钻入式增删子页，无需手敲 JSON；
- 左侧显示简洁中文名，右侧说明栏展示原始文件名、键值名、类型、默认值与官方中文注释。
"""

from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import shutil
from typing import Any

from rich.markup import escape as rich_escape
import yaml

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ListItem, ListView, RichLog, Static

from .adapter_norm import valid_bare_id, valid_scope
from .core.config_templates import (
    ENV_SPEC,
    FIELD_LABELS as _CN_LABELS,
    RESTART_REQUIRED_KEYS,
    RESTART_REQUIRED_ORDER,
    YAML_SPECS,
    _Group,
    _Key,
    _Section,
)
from .setup_cli import (
    DEFAULT_SCOPE,
    PLUGIN_MODULE_NAME,
    _DEFAULT_EMBEDDING_MODEL,
    _HF_MIRROR_ENDPOINT,
    _SCOPE_CHOICES,
    _load_yaml_dict,
    _merge_yaml_with_overrides,
    _normalize_hf_endpoint_input,
    _predownload_embedding_model,
    backup_and_write_atomic,
    check_pyproject_registration,
    clear_all_scoped_ids,
    default_cache_dir,
    has_any_scoped_ids,
    merge_env_text,
    parse_env_file,
    patch_pyproject_toml,
    resolve_config_dir,
    run_check,
)

# --------------------------------------------------------------------------- #
# 标签、中文名与枚举映射
# --------------------------------------------------------------------------- #

_MAIN_TABS: list[tuple[str, str]] = [
    ("main", "概览"),
    ("quick", "初始化配置"),
    ("detail", "详细配置"),
    ("memory", "记忆管理"),
    ("check", "体检"),
]

_DETAIL_FILES: list[tuple[str, str, str]] = [
    (".env", "环境与核心配置", "后端连接、接口超时、内嵌 MCP 与长期记忆环境变量。"),
    ("chat_config.yaml", "聊天与触发设置", "私聊／群聊触发策略、活跃窗口、防抖与闲置自动清理。"),
    ("user_lists.yaml", "身份与黑白名单", "主人、管理员、私聊／群聊白名单、黑名单与已知 bot。"),
    ("approval_policy.yaml", "工具审批策略", "高危工具审批开关、L2 智能审批与自动放行规则。"),
    ("media_config.yaml", "图片与媒体设置", "图片自动内联模式、压缩阶梯、表情包视觉与媒体白名单。"),
    ("misc_config.yaml", "杂项与存储设置", "机器人名称、表情库开关、消息长度与数据库保留策略。"),
    ("mcp_tools.yaml", "扩展 MCP 工具", "按需启用的可选扩展 MCP 工具合集。"),
]

_ENUM_OPTIONS: dict[tuple[str, str], list[tuple[str, str]]] = {
    (".env", "AGENT_ACP_BACKEND"): [
        ("未选择", ""),
        ("standard — WebSocket 服务（Hermes／DSH）", "standard"),
        ("standard_stdio — 本地子进程（DSH／通用）", "standard_stdio"),
        ("agy_stdio — Antigravity CLI 适配器", "agy_stdio"),
    ],
    ("chat_config.yaml", "output_mode"): [
        ("纯工具输出（tool，推荐）", "tool"),
        ("分节符信封（section）", "section"),
    ],
    ("chat_config.yaml", "private_trigger"): [
        ("全部响应（all）", "all"),
        ("仅白名单（allowlist）", "allowlist"),
    ],
    ("chat_config.yaml", "group_trigger"): [
        ("关键词／@／引用（keyword）", "keyword"),
        ("仅 @ 或引用（at）", "at"),
    ],
    ("media_config.yaml", "mode"): [
        ("全部内联（full）", "full"),
        ("半内联，含 @ 时（semi）", "semi"),
        ("全部降级占位（off）", "off"),
    ],
}

_ENUM_SHORT: dict[tuple[str, str], dict[str, str]] = {
    (".env", "AGENT_ACP_BACKEND"): {"": "未选择", "standard": "standard", "standard_stdio": "standard_stdio", "agy_stdio": "agy_stdio"},
    ("chat_config.yaml", "output_mode"): {"tool": "纯工具（tool）", "section": "信封（section）"},
    ("chat_config.yaml", "private_trigger"): {"all": "全部响应", "allowlist": "仅白名单"},
    ("chat_config.yaml", "group_trigger"): {"keyword": "关键词／@", "at": "仅 @／引用"},
    ("media_config.yaml", "mode"): {"full": "全部内联", "semi": "半内联", "off": "关闭内联"},
}

_MULTI_ENUM_OPTIONS: dict[tuple[str, str], list[tuple[str, str]]] = {
    ("mcp_tools.yaml", "enabled"): [
        ("vision_utils", "看图放大与二维码识别（vision_utils）"),
        ("web_read", "网页正文抓取（web_read）"),
        ("anime_media", "图站与以图搜图（anime_media）"),
    ],
    (".env", "AGENT_ACP_COMPAT_INCLUDE"): [
        ("memory", "长期记忆（memory）"),
        ("recentReferences", "近期引用（recentReferences）"),
        ("taskNotes", "任务笔记（taskNotes）"),
        ("pinnedTasks", "置顶任务（pinnedTasks）"),
    ],
}

_ID_LIST_KEYS = {
    ("user_lists.yaml", "blacklist"),
    ("user_lists.yaml", "known_bots"),
    ("user_lists.yaml", "private_allow"),
    ("user_lists.yaml", "allow_users"),
    ("user_lists.yaml", "allow_groups"),
    ("user_lists.yaml", "admin_users"),
    ("chat_config.yaml", "session_idle_reset_exempt.private"),
    ("chat_config.yaml", "session_idle_reset_exempt.group"),
    ("chat_config.yaml", "proactive_groups"),
}

_LADDER_KEYS = {
    ("media_config.yaml", "inline.ladder"),
    ("media_config.yaml", "fetch.ladder"),
}

_SECRET_KEYS = {(".env", "AGENT_ACP_BEARER"), (".env", "AGENT_API_KEY")}

_TYPE_CN: dict[str, str] = {
    "str": "文本（str）",
    "bool": "开关（bool）",
    "int": "整数（int）",
    "float": "小数（float）",
    "list": "列表（list）",
    "dict": "映射（dict）",
}


def _fmt_meta_rows(rows: list[tuple[str, str]]) -> str:
    """将键值对格式化为双色对齐的 Rich 标记文本（已转义）。"""
    return "\n".join(f"[#8f9aa8]{rich_escape(k)}[/]  [#f0f4f8]{rich_escape(v)}[/]" for k, v in rows)


def _cn(fn: str, path: str) -> str:
    return _CN_LABELS.get((fn, path), path)


def _file_cn(fn: str) -> str:
    for f, name, _ in _DETAIL_FILES:
        if f == fn:
            return name
    return fn


def _build_field_meta() -> dict[tuple[str, str], dict[str, Any]]:
    meta: dict[tuple[str, str], dict[str, Any]] = {}
    for name, default, ftype, comment in ENV_SPEC:
        meta[(".env", name)] = {"default": default, "type": ftype, "optional": False, "comment": "\n".join(comment)}
    for fn, spec in YAML_SPECS.items():
        for node in spec:
            if isinstance(node, _Key):
                meta[(fn, node.name)] = {"default": node.default, "type": node.type, "optional": node.optional, "comment": "\n".join(node.comment)}
            elif isinstance(node, _Group):
                grp_note = "\n".join(node.comment)
                for c in node.children:
                    meta[(fn, f"{node.name}.{c.name}")] = {
                        "default": c.default,
                        "type": c.type,
                        "optional": c.optional,
                        "comment": f"{grp_note}\n\n" + "\n".join(c.comment) if grp_note else "\n".join(c.comment),
                    }
    return meta


_FIELD_META = _build_field_meta()


def _file_key_count(fn: str) -> int:
    if fn == ".env":
        return len(ENV_SPEC)
    return sum(1 if isinstance(n, _Key) else (len(n.children) if isinstance(n, _Group) else 0) for n in YAML_SPECS[fn])


def _is_plain_str_list(fn: str, path: str) -> bool:
    if (fn, path) in _MULTI_ENUM_OPTIONS or (fn, path) in _LADDER_KEYS:
        return False
    if (fn, path) == ("user_lists.yaml", "master_users"):
        return False
    if (fn, path) == ("approval_policy.yaml", "custom_rules"):
        return False
    return _FIELD_META[(fn, path)]["type"] == "list"


def _fmt_val_markup(fn: str, path: str, val: Any) -> tuple[str, str]:
    """返回 (无括号纯文本值, CSS 样式类 val-on / val-off / val-muted / val-norm)。"""
    meta = _FIELD_META[(fn, path)]
    ftype = meta["type"]
    opt = meta["optional"]
    if (fn, path) in _SECRET_KEYS:
        return ("已配置" if val else "未配置"), ("val-on" if val else "val-muted")
    if val is None:
        return ("未配置（随默认）" if opt else "未配置"), "val-muted"
    if ftype == "bool":
        return ("已开启", "val-on") if val else ("已关闭", "val-off")
    if (fn, path) in _ENUM_SHORT:
        s = _ENUM_SHORT[(fn, path)].get(str(val), str(val))
        return s, ("val-muted" if val == "" else "val-norm")
    if (fn, path) == ("user_lists.yaml", "master_users"):
        if not val:
            return "0 项", "val-muted"
        return str(val[0]), "val-norm"
    if ftype in ("list", "dict"):
        n = len(val) if isinstance(val, (list, dict)) else 0
        return f"{n} 项", ("val-muted" if n == 0 else "val-norm")
    s = str(val)
    if s == "":
        return "未配置", "val-muted"
    if len(s) > 40:
        s = s[:37] + "…"
    return s, "val-norm"


def _fmt_default(val: Any, *, fn: str = "", path: str = "") -> str:
    if val is None:
        return "未配置（随默认）"
    if isinstance(val, bool):
        return "已开启" if val else "已关闭"
    if fn and path and (fn, path) in _ENUM_SHORT:
        sv = str(val)
        short = _ENUM_SHORT[(fn, path)].get(sv)
        if short and sv:
            return f"{short}（{sv}）" if short != sv else sv
    if isinstance(val, list):
        return "0 项" if not val else f"{len(val)} 项"
    if isinstance(val, dict):
        return "0 项" if not val else f"{len(val)} 项"
    return str(val) if val != "" else "未配置"


def _normalize_bare_id(raw: str) -> str:
    s = raw.strip()
    if not s:
        raise ValueError("不能为空。")
    if re.search(r"[,，\s]", s):
        raise ValueError("一次只能填写 1 个 ID，请勿包含逗号或空格。")
    if ":" in s:
        raise ValueError("请直接填写 ID（例如 10001），无需包含域前缀。")
    bid = valid_bare_id(s)
    if bid is None:
        raise ValueError("仅支持字母、数字、下划线或短横线。")
    return bid


# --------------------------------------------------------------------------- #
# 本账号多实例自动发现与近期路径缓存（零人手维护，限定当前用户可读范围）
# --------------------------------------------------------------------------- #

_SKIP_SCAN_DIRS: frozenset[str] = frozenset({
    "__pycache__",
    "node_modules",
    "venv",
    "site-packages",
    "dist",
    "build",
})
_NB_ENV_MARKERS: tuple[str, ...] = (
    "AGENT_ACP_BACKEND",
    "AGENT_ACP_URL",
    "AGENT_ACP_ARGV",
    "AGENT_SCOPE",
)
_CUSTOM_INSTANCE_SENTINEL = "__custom_path__"
_MAX_RECENT_INSTANCES = 16
_MAX_RESTART_NOTICE_ITEMS = 8


def _default_recent_instances_path() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
    return base / "nb-acp" / "recent_instances.json"


def _is_nb_project_dir(path: Path) -> bool:
    """判定某目录是否为当前账号可读的 NoneBot / 本插件项目目录。"""
    try:
        if not path.is_dir():
            return False
    except OSError:
        return False
    pyproj = path / "pyproject.toml"
    try:
        if pyproj.is_file():
            text = pyproj.read_text(encoding="utf-8", errors="ignore")
            if "nonebot" in text.lower():
                return True
    except OSError:
        pass
    env_file = path / ".env"
    try:
        if env_file.is_file():
            raw = parse_env_file(env_file)
            if any(k in raw for k in _NB_ENV_MARKERS):
                return True
    except OSError:
        pass
    return False


def _scan_home_nb_projects(home: Path) -> list[Path]:
    """浅扫当前用户主目录下 1～2 层子目录（跳过隐藏目录与依赖目录）。"""
    found: list[Path] = []
    try:
        first_level = sorted(home.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return found
    for d1 in first_level:
        if d1.name.startswith(".") or d1.name in _SKIP_SCAN_DIRS:
            continue
        try:
            if not d1.is_dir() or d1.is_symlink():
                continue
        except OSError:
            continue
        if _is_nb_project_dir(d1):
            found.append(d1.resolve())
            continue
        try:
            second_level = sorted(d1.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for d2 in second_level:
            if d2.name.startswith(".") or d2.name in _SKIP_SCAN_DIRS:
                continue
            try:
                if not d2.is_dir() or d2.is_symlink():
                    continue
            except OSError:
                continue
            if _is_nb_project_dir(d2):
                found.append(d2.resolve())
    return found


def _scan_own_running_nb_cwds(uid: int, proc_root: Path | None = Path("/proc")) -> list[Path]:
    """读取当前 uid 运行中的 NoneBot 进程工作目录（仅限本账号，非 Linux 返回空表）。"""
    if proc_root is None:
        return []
    try:
        if not proc_root.is_dir():
            return []
        entries = list(proc_root.iterdir())
    except OSError:
        return []
    found: list[Path] = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            raw_cmd = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw_cmd:
            continue
        parts = [p.decode("utf-8", errors="ignore") for p in raw_cmd.split(b"\x00") if p]
        joined = " ".join(parts).lower()
        is_nb_proc = (
            ("nonebot" in joined)
            or ("bot.py" in joined)
            or (any(Path(p).name == "nb" for p in parts[:2]) and "run" in parts[1:4])
        )
        if not is_nb_proc:
            continue
        try:
            cwd = (entry / "cwd").resolve()
        except OSError:
            continue
        if _is_nb_project_dir(cwd):
            found.append(cwd)
    return found


def _load_recent_instances(recent_file: Path) -> list[Path]:
    """读取自动记住的近期实例目录，自动剔除已不存在的目录。"""
    try:
        if not recent_file.is_file():
            return []
        raw = json.loads(recent_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    valid: list[Path] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            p = Path(item).expanduser().resolve()
            if p.is_dir():
                valid.append(p)
        except OSError:
            continue
    return valid


def _record_recent_instance(path: Path, recent_file: Path | None = None) -> None:
    """将用户显式指定或选中的目录记入近期缓存（自动去重并裁剪已删除目录）。"""
    target = recent_file or _default_recent_instances_path()
    try:
        resolved = path.expanduser().resolve()
        if not resolved.is_dir():
            return
    except OSError:
        return
    existing = _load_recent_instances(target)
    merged: list[str] = [str(resolved)]
    for item in existing:
        s = str(item)
        if s not in merged:
            merged.append(s)
    merged = merged[:_MAX_RECENT_INSTANCES]
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def discover_nb_instances(
    *,
    cwd: Path,
    home: Path | None = None,
    recent_file: Path | None = None,
    proc_root: Path | None = Path("/proc"),
) -> list[Path]:
    """发现当前账号下全部可选 NoneBot 实例目录（去重并保持优先级顺序）。"""
    resolved_home = (home or Path.home()).expanduser().resolve()
    resolved_cwd = cwd.expanduser().resolve()
    resolved_recent = recent_file or _default_recent_instances_path()

    candidates: list[Path] = []
    if _is_nb_project_dir(resolved_cwd):
        candidates.append(resolved_cwd)
    try:
        uid = os.getuid()
    except AttributeError:  # pragma: no cover - non-POSIX
        uid = -1
    if uid >= 0:
        candidates.extend(_scan_own_running_nb_cwds(uid, proc_root=proc_root))
    candidates.extend(_scan_home_nb_projects(resolved_home))
    candidates.extend(_load_recent_instances(resolved_recent))

    seen: set[str] = set()
    ordered: list[Path] = []
    for p in candidates:
        key = str(p)
        if key not in seen:
            seen.add(key)
            ordered.append(p)
    return ordered


def _format_instance_option(path: Path, *, current: Path | None = None) -> str:
    """将实例目录格式化为列表展示项（目录名 — 路径 + 后端摘要）。"""
    backend = ""
    try:
        env_file = path / ".env"
        if env_file.is_file():
            backend = str(parse_env_file(env_file).get("AGENT_ACP_BACKEND") or "").strip()
    except OSError:
        pass
    tag = f"（{backend}）" if backend else ""
    cur = " [当前]" if current is not None and path == current else ""
    return f"{path.name}{tag}{cur} — {path}"


# --------------------------------------------------------------------------- #
# 素净高对比暗色终端样式（全直角细线，无花哨卡片与多余括号）
# --------------------------------------------------------------------------- #

APP_CSS = """
Screen {
    background: #0f1217;
    color: #f0f4f8;
}

#topbar {
    height: 2;
    background: #1a2029;
    border-bottom: solid #455060;
    padding: 0 2;
    align-vertical: middle;
}

#tabs {
    width: 1fr;
    height: 1;
    background: transparent;
}

#hdr-title {
    width: auto;
    height: 1;
    color: #9aa6b8;
    content-align: right middle;
    padding: 0 0 0 2;
}

.tab-btn {
    min-width: 8;
    width: auto;
    height: 1;
    border: none;
    background: transparent;
    color: #c2cad6;
    padding: 0 2;
    margin: 0 1 0 0;
}

.tab-btn:hover {
    background: #27303f;
    color: #ffffff;
}

.tab-btn.-active {
    background: #2563eb;
    color: #ffffff;
    text-style: bold;
}

#body {
    height: 1fr;
    padding: 0;
}

#left {
    width: 2fr;
    height: 1fr;
    border: none;
    border-right: solid #455060;
    background: #0f1217;
    padding: 0 1;
}

#heading {
    height: 2;
    color: #93c5fd;
    text-style: bold;
    border-bottom: solid #303846;
    padding: 0 2;
    content-align: left middle;
}

#menu-list {
    height: 1fr;
    background: transparent;
    border: none;
    padding: 1 0;
    overflow-x: hidden;
}

#menu-list:focus {
    background-tint: transparent;
}

#menu-list > ListItem {
    height: 1;
    background: transparent;
    padding: 0 2;
    margin: 0;
}

#menu-list > ListItem.kind-sep {
    height: 2;
    margin: 1 0 0 0;
    border-bottom: solid #353e4d;
    padding: 0 2;
}

#menu-list > ListItem.kind-sep.is-first {
    margin: 0;
}

#menu-list > ListItem.kind-sep.is-blank {
    height: 1;
    margin: 0;
    border-bottom: none;
}

.row-box {
    height: 1;
    width: 1fr;
}

.row-l {
    width: 32;
    color: #f0f4f8;
}

.row-l-sub {
    width: 32;
    color: #79c0ff;
}

.row-l-act {
    width: 32;
    color: #56d4dd;
}

.row-l-sep {
    width: 1fr;
    color: #e5c07b;
    text-style: bold;
}

.row-l-info {
    width: 32;
    color: #c2cad6;
}

.row-wide {
    width: 1fr;
}

.row-r {
    width: 1fr;
    content-align: left middle;
    padding: 0 0 0 2;
}

.val-on { color: #7ee787; }
.val-off { color: #b0bac9; }
.val-muted { color: #8f9aa8; }
.val-norm { color: #ffffff; }

#menu-list > ListItem:hover,
#menu-list > ListItem.-hovered {
    background: #1c2432;
}

#menu-list > ListItem.-highlight,
#menu-list:focus > ListItem.-highlight {
    background: #2563eb;
    border-left: heavy #bfdbfe;
    padding: 0 2 0 1;
    text-style: bold;
}

#menu-list > ListItem.-highlight .row-l,
#menu-list > ListItem.-highlight .row-l-sub,
#menu-list > ListItem.-highlight .row-l-act,
#menu-list > ListItem.-highlight .row-r,
#menu-list:focus > ListItem.-highlight .row-l,
#menu-list:focus > ListItem.-highlight .row-l-sub,
#menu-list:focus > ListItem.-highlight .row-l-act,
#menu-list:focus > ListItem.-highlight .row-r {
    color: #ffffff;
}

#menu-list > ListItem.kind-sep.-highlight,
#menu-list > ListItem.kind-info.-highlight,
#menu-list:focus > ListItem.kind-sep.-highlight,
#menu-list:focus > ListItem.kind-info.-highlight {
    background: transparent;
    border-left: none;
    padding: 0 2;
    text-style: none;
}

#check-log {
    height: 1fr;
    background: #0f1217;
    color: #f0f4f8;
    border: none;
    padding: 1 2;
    overflow-x: hidden;
}

#right {
    width: 1fr;
    min-width: 32;
    max-width: 48;
    height: 1fr;
    border: none;
    background: #141920;
    padding: 1 2;
}

#help-meta {
    height: auto;
    color: #f0f4f8;
    padding: 0 0 1 0;
    margin: 0 0 1 0;
    border-bottom: solid #303846;
}

#help-body {
    height: 1fr;
    color: #d8dee9;
    padding: 0;
}

#ftr {
    height: 1;
    background: #1a2029;
    color: #d0d7e2;
    padding: 0 2;
}

#ftr-keys {
    width: 1fr;
}

#ftr-status {
    width: auto;
    color: #fbbf24;
    text-style: bold;
}

/* ---- 居中弹窗 ---- */

OptionsModal, MultiSelectModal, InputModal, PairInputModal, MessageModal {
    align: center middle;
    background: rgba(0, 0, 0, 0.55);
}

.modal-box {
    width: 58;
    max-width: 90%;
    height: auto;
    max-height: 22;
    background: #1a2029;
    color: #f0f4f8;
    border: solid #60a5fa;
    border-title-color: #ffffff;
    border-title-background: #1a2029;
    border-title-align: left;
    padding: 1 2;
}

.modal-box-wide {
    width: 72;
}

.modal-box-err {
    border: solid #f87171;
}

.modal-hint {
    color: #b8c2d0;
    margin: 0 0 1 0;
    height: auto;
}

.modal-err {
    color: #f87171;
    text-style: bold;
    height: auto;
    margin: 1 0 0 0;
}

.modal-list {
    height: auto;
    max-height: 14;
    background: transparent;
    border: none;
    overflow-x: hidden;
}

.modal-list:focus {
    background-tint: transparent;
}

.modal-list > ListItem {
    height: 1;
    background: transparent;
    color: #f0f4f8;
    padding: 0 2;
}

.modal-list > ListItem.-highlight,
.modal-list:focus > ListItem.-highlight {
    background: #2563eb;
    border-left: heavy #bfdbfe;
    padding: 0 2 0 1;
    color: #ffffff;
    text-style: bold;
}

.modal-input {
    height: 3;
    background: #0d1117;
    color: #ffffff;
    border: solid #4b5563;
    margin: 0 0 1 0;
}

.modal-input:focus {
    border: solid #60a5fa;
}

Input > .input--cursor {
    background: #60a5fa;
    color: #0f1217;
    text-style: bold;
}
"""


# --------------------------------------------------------------------------- #
# 居中弹窗组件
# --------------------------------------------------------------------------- #


class OptionsModal(ModalScreen[tuple[bool, Any]]):
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, title: str, options: list[tuple[str, Any]], current: Any) -> None:
        super().__init__()
        self._title = title
        self._options = options
        self._current = current

    def compose(self) -> ComposeResult:
        box = Vertical(
            ListView(
                *[ListItem(Label(lbl, markup=False)) for lbl, _ in self._options],
                id="opt-list",
                classes="modal-list",
            ),
            classes="modal-box",
        )
        box.border_title = f" {self._title} "
        yield box

    def on_mount(self) -> None:
        lv = self.query_one("#opt-list", ListView)
        lv.index = next((i for i, (_, v) in enumerate(self._options) if v == self._current), 0)
        lv.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        self.dismiss((True, self._options[event.list_view.index or 0][1]))

    def action_cancel(self) -> None:
        self.dismiss((False, None))


class MultiSelectModal(ModalScreen[tuple[bool, list[str]]]):
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("space", "toggle", show=False),
        Binding("enter", "confirm", show=False, priority=True),
    ]

    def __init__(self, title: str, options: list[tuple[str, str]], selected: list[str]) -> None:
        super().__init__()
        self._title = title
        self._options = options
        self._selected = set(selected)

    def _lbl(self, v: str, l: str) -> str:
        safe = rich_escape(l)
        if v in self._selected:
            return f"[bold #7ee787]✓[/]  {safe}"
        return f"[#9aa6b8]□[/]  {safe}"

    def compose(self) -> ComposeResult:
        box = Vertical(
            Static("↑↓ 移动  Space 勾选  Enter 确认  Esc 取消", classes="modal-hint", markup=False),
            ListView(
                *[ListItem(Label(self._lbl(v, l), id=f"ml-{i}", markup=True)) for i, (v, l) in enumerate(self._options)],
                id="ms-list",
                classes="modal-list",
            ),
            classes="modal-box modal-box-wide",
        )
        box.border_title = f" {self._title} "
        yield box

    def on_mount(self) -> None:
        lv = self.query_one("#ms-list", ListView)
        lv.index = 0
        lv.focus()

    def action_toggle(self) -> None:
        idx = self.query_one("#ms-list", ListView).index or 0
        v, l = self._options[idx]
        if v in self._selected:
            self._selected.remove(v)
        else:
            self._selected.add(v)
        self.query_one(f"#ml-{idx}", Label).update(self._lbl(v, l))

    def action_confirm(self) -> None:
        self.dismiss((True, [v for v, _ in self._options if v in self._selected]))

    def action_cancel(self) -> None:
        self.dismiss((False, []))


class InputModal(ModalScreen[tuple[bool, Any]]):
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, title: str, initial: str, hint: str, *, password: bool = False, validator: Any = None) -> None:
        super().__init__()
        self._title = title
        self._initial = initial
        self._hint = hint
        self._password = password
        self._validator = validator

    def compose(self) -> ComposeResult:
        box = Vertical(
            Static(self._hint, classes="modal-hint", markup=False),
            Input(value=self._initial, password=self._password, id="in-val", classes="modal-input"),
            Static("", id="in-err", classes="modal-err", markup=False),
            classes="modal-box modal-box-wide",
        )
        box.border_title = f" {self._title} "
        yield box

    def on_mount(self) -> None:
        inp = self.query_one("#in-val", Input)
        inp.focus()
        inp.cursor_position = len(inp.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        raw = event.value
        if self._validator is not None:
            try:
                self.dismiss((True, self._validator(raw)))
            except ValueError as exc:
                self.query_one("#in-err", Static).update(str(exc))
            return
        self.dismiss((True, raw))

    def action_cancel(self) -> None:
        self.dismiss((False, None))


class PairInputModal(ModalScreen[tuple[bool, tuple[Any, Any]]]):
    """双字段居中弹窗（用于压缩阶梯 长边/质量 或 环境变量 键/值）。"""

    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, title: str, l1: str, v1: str, l2: str, v2: str, validator: Any) -> None:
        super().__init__()
        self._title = title
        self._l1, self._v1 = l1, v1
        self._l2, self._v2 = l2, v2
        self._validator = validator

    def compose(self) -> ComposeResult:
        box = Vertical(
            Static("Tab 切换输入框  Enter 提交  Esc 取消", classes="modal-hint", markup=False),
            Static(self._l1, markup=False),
            Input(value=self._v1, id="p-1", classes="modal-input"),
            Static(self._l2, markup=False),
            Input(value=self._v2, id="p-2", classes="modal-input"),
            Static("", id="p-err", classes="modal-err", markup=False),
            classes="modal-box",
        )
        box.border_title = f" {self._title} "
        yield box

    def on_mount(self) -> None:
        self.query_one("#p-1", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "p-1":
            self.query_one("#p-2", Input).focus()
            return
        r1 = self.query_one("#p-1", Input).value
        r2 = self.query_one("#p-2", Input).value
        try:
            self.dismiss((True, self._validator(r1, r2)))
        except ValueError as exc:
            self.query_one("#p-err", Static).update(str(exc))

    def action_cancel(self) -> None:
        self.dismiss((False, (None, None)))


class MessageModal(ModalScreen[str]):
    """提示或错误居中弹窗。"""

    BINDINGS = [Binding("escape", "close", show=False), Binding("enter", "close", show=False)]

    def __init__(self, title: str, body: str, *, is_error: bool = False, choices: list[tuple[str, str]] | None = None) -> None:
        super().__init__()
        self._title = title
        self._body = body
        self._is_error = is_error
        self._choices = choices

    def compose(self) -> ComposeResult:
        cls = "modal-box modal-box-err" if self._is_error else "modal-box"
        if self._choices:
            box = Vertical(
                Static(self._body, classes="modal-hint", markup=False),
                ListView(*[ListItem(Label(lbl, markup=False)) for lbl, _ in self._choices], id="msg-list", classes="modal-list"),
                classes=cls,
            )
        else:
            box = Vertical(
                Static(self._body, markup=False),
                Static("\n按 Enter 或 Esc 关闭", classes="modal-hint", markup=False),
                classes=cls,
            )
        box.border_title = f" {self._title} "
        yield box

    def on_mount(self) -> None:
        if self._choices:
            lv = self.query_one("#msg-list", ListView)
            lv.index = 0
            lv.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if self._choices:
            self.dismiss(self._choices[event.list_view.index or 0][1])

    def action_close(self) -> None:
        if self._choices:
            self.dismiss("cancel")
        else:
            self.dismiss("ok")


# --------------------------------------------------------------------------- #
# 菜单行模型
# --------------------------------------------------------------------------- #


@dataclass
class _Entry:
    kind: str  # sep | info | sub | field | custom | action | list_item | dict_item | ladder_item | rule_item
    left: str
    right: str = ""
    right_cls: str = "val-norm"
    help_meta: str = ""
    help_body: str = ""
    payload: Any = None


# --------------------------------------------------------------------------- #
# 主应用
# --------------------------------------------------------------------------- #


class SetupTuiApp(App[int]):
    """nonebot-plugin-acp 全屏配置实用程序。"""

    CSS = APP_CSS
    BINDINGS = [
        Binding("f10", "save_all", show=False),
        Binding("ctrl+s", "save_all", show=False),
        Binding("ctrl+r", "goto_check", show=False),
        Binding("escape", "go_back", show=False),
        Binding("ctrl+c", "request_quit", show=False, priority=True),
        Binding("ctrl+q", "request_quit", show=False, priority=True),
        Binding("left", "prev_tab", show=False),
        Binding("right", "next_tab", show=False),
        Binding("up", "check_scroll_line(-1)", show=False),
        Binding("down", "check_scroll_line(1)", show=False),
        Binding("pageup", "check_scroll_page(-1)", show=False),
        Binding("pagedown", "check_scroll_page(1)", show=False),
        Binding("space", "cycle_val(1)", show=False),
        Binding("plus", "cycle_val(1)", show=False),
        Binding("equals_sign", "cycle_val(1)", show=False),
        Binding("minus", "cycle_val(-1)", show=False),
        Binding("delete", "delete_item", show=False),
        Binding("backspace", "delete_item", show=False),
    ]

    def __init__(
        self,
        project_dir: Path,
        custom_dir: Path | None = None,
        *,
        dry_run: bool = False,
        initial_tab: str | None = None,
        explicit_project_dir: bool = True,
        discovered_instances: list[Path] | None = None,
        recent_file: Path | None = None,
    ) -> None:
        super().__init__()
        self.project_dir = project_dir.expanduser().resolve()
        self.custom_dir = custom_dir
        self.dry_run = dry_run
        self._explicit_project_dir = explicit_project_dir
        self._injected_instances = discovered_instances
        self._recent_file = recent_file
        self.env_path = self.project_dir / ".env"
        self.cfg_dir = resolve_config_dir(self.project_dir, self.custom_dir)

        self._tab_idx = next((i for i, (tid, _) in enumerate(_MAIN_TABS) if tid == initial_tab), 0)
        self._stack: list[tuple[str, str, int]] = []
        self._entries: list[_Entry] = []
        self._draft: dict[str, dict[str, Any]] = {}
        self._baseline: dict[str, dict[str, Any]] = {}
        self._saved_snapshot: dict[str, dict[str, Any]] = {}
        self._modified_files: set[str] = set()
        self._pending_agy_agent: str = ""
        self.exit_restart_notice: str = ""
        from .memory.tui import MemoryTuiController

        self._memory_ctl = MemoryTuiController(self)
        self._load_all_from_disk()
        if self._explicit_project_dir and not self.dry_run and _is_nb_project_dir(self.project_dir):
            _record_recent_instance(self.project_dir, self._recent_file)

    @property
    def _dirty(self) -> bool:
        return bool(self._modified_files)

    def _load_all_from_disk(self) -> None:
        self.cfg_dir = resolve_config_dir(self.project_dir, self.custom_dir)
        raw_env = parse_env_file(self.env_path)
        env_draft: dict[str, Any] = {}
        for name, default, ftype, _ in ENV_SPEC:
            if name not in raw_env or raw_env[name].strip() == "":
                env_draft[name] = list(default) if isinstance(default, list) else (dict(default) if isinstance(default, dict) else default)
                continue
            vs = raw_env[name].strip()
            if ftype == "bool":
                env_draft[name] = vs.lower() in ("true", "1", "yes")
            elif ftype == "int":
                env_draft[name] = int(vs) if vs.lstrip("-").isdigit() else default
            elif ftype in ("list", "dict"):
                try:
                    p = json.loads(vs)
                    env_draft[name] = p if isinstance(p, (list if ftype == "list" else dict)) else default
                except json.JSONDecodeError:
                    env_draft[name] = default
            else:
                env_draft[name] = vs
        if env_draft.get("AGENT_ACP_CWD") == "/" and "AGENT_ACP_CWD" not in raw_env:
            env_draft["AGENT_ACP_CWD"] = str(self.project_dir)
        self._draft[".env"] = env_draft

        for fn, spec in YAML_SPECS.items():
            disk = _load_yaml_dict(self.cfg_dir / fn)
            doc: dict[str, Any] = {}
            for node in spec:
                if isinstance(node, _Key):
                    doc[node.name] = disk[node.name] if node.name in disk else (
                        list(node.default) if isinstance(node.default, list) else (dict(node.default) if isinstance(node.default, dict) else node.default)
                    )
                elif isinstance(node, _Group):
                    sd = disk.get(node.name) if isinstance(disk.get(node.name), dict) else {}
                    doc[node.name] = {
                        c.name: sd.get(c.name, list(c.default) if isinstance(c.default, list) else (dict(c.default) if isinstance(c.default, dict) else c.default))
                        for c in node.children
                    }
            self._draft[fn] = doc
        argv = env_draft.get("AGENT_ACP_ARGV") if isinstance(env_draft.get("AGENT_ACP_ARGV"), list) else []
        if env_draft.get("AGENT_ACP_BACKEND") == "agy_stdio" and "--agent" in argv and argv.index("--agent") + 1 < len(argv):
            self._pending_agy_agent = argv[argv.index("--agent") + 1]
        self._baseline = copy.deepcopy(self._draft)
        self._saved_snapshot = copy.deepcopy(self._draft)
        self._modified_files.clear()

    def _get(self, fn: str, path: str) -> Any:
        if "." in path and fn != ".env":
            g, s = path.split(".", 1)
            return self._draft[fn].get(g, {}).get(s)
        return self._draft[fn].get(path)

    def _set_raw(self, fn: str, path: str, val: Any) -> None:
        if "." in path and fn != ".env":
            g, s = path.split(".", 1)
            self._draft[fn].setdefault(g, {})[s] = val
        else:
            self._draft[fn][path] = val
        self._modified_files.add(fn)
        self._set_status()

    def _apply_field_update(self, fn: str, path: str, val: Any) -> None:
        """统一写回并执行跨字段联动（Enter 弹窗与 Space/+- 快捷切换共用）。"""
        self._set_raw(fn, path, val)
        if (fn, path) == (".env", "AGENT_ACP_BACKEND"):
            if val == "standard":
                self._set_raw(".env", "AGENT_ACP_ARGV", [])
            elif val in ("standard_stdio", "agy_stdio"):
                self._set_raw(".env", "AGENT_ACP_URL", "")
                self._set_raw(".env", "AGENT_ACP_BEARER", "")
            if val != "agy_stdio" and self._get("chat_config.yaml", "gemini_strict_mode"):
                self._set_raw("chat_config.yaml", "gemini_strict_mode", False)
        elif (fn, path) == ("chat_config.yaml", "gemini_strict_mode") and bool(val):
            self._set_raw("chat_config.yaml", "private_trigger", "allowlist")
            self._set_raw("chat_config.yaml", "group_trigger", "at")

    def compose(self) -> ComposeResult:
        tag = "（演练模式）" if self.dry_run else ""
        with Horizontal(id="topbar"):
            with Horizontal(id="tabs"):
                for i, (tid, lbl) in enumerate(_MAIN_TABS):
                    btn = Button(lbl, id=f"mtab-{tid}", classes="tab-btn" + (" -active" if i == 0 else ""))
                    btn.can_focus = False
                    yield btn
            yield Static(f"nonebot-plugin-acp 配置工具{tag}", id="hdr-title", markup=False)
        with Horizontal(id="body"):
            with Vertical(id="left"):
                yield Static("", id="heading", markup=False)
                yield ListView(id="menu-list")
                log = RichLog(id="check-log", highlight=False, markup=True, wrap=True, min_width=1)
                log.can_focus = False
                yield log
            with Vertical(id="right"):
                yield Static("", id="help-meta", markup=True)
                yield Static("", id="help-body", markup=False)
        with Horizontal(id="ftr"):
            yield Static(
                "←→ 切页  ↑↓ 选行  Enter 进入／修改  Space 切换  Del 删除条目  F10／Ctrl+S 保存  Esc 返回／退出",
                id="ftr-keys",
                markup=False,
            )
            yield Static("", id="ftr-status", markup=False)

    def on_mount(self) -> None:
        self._render_current()
        if not self._explicit_project_dir:
            instances = self._discover_instances()
            if len(instances) >= 2:
                self._open_instance_selector(instances=instances, on_startup=True)

    def _discover_instances(self) -> list[Path]:
        if self._injected_instances is not None:
            return [p.expanduser().resolve() for p in self._injected_instances]
        return discover_nb_instances(cwd=self.project_dir, recent_file=self._recent_file)

    def _switch_project_dir(self, target_dir: Path) -> None:
        resolved = target_dir.expanduser().resolve()
        self.project_dir = resolved
        self.custom_dir = None
        self.env_path = self.project_dir / ".env"
        self._stack.clear()
        self._pending_agy_agent = ""
        self._memory_ctl.reset_for_instance_switch()
        self._load_all_from_disk()
        if not self.dry_run:
            _record_recent_instance(self.project_dir, self._recent_file)
        self._render_current()
        self._set_status(f"已切换实例：{self.project_dir.name}")

    def _open_custom_path_modal(self) -> None:
        def validate_dir(raw: str) -> Path:
            text = raw.strip()
            if not text:
                raise ValueError("路径不能为空。")
            p = Path(text).expanduser().resolve()
            if not p.is_dir():
                raise ValueError(f"目录不存在：{p}")
            if not os.access(p, os.R_OK):
                raise ValueError(f"当前账号无权读取该目录：{p}")
            return p

        def on_custom_done(res: tuple[bool, Any] | None) -> None:
            if res and res[0] and isinstance(res[1], Path):
                self._switch_project_dir(res[1])

        self.push_screen(
            InputModal(
                "自定义 NoneBot 项目路径",
                str(self.project_dir),
                "输入 NoneBot 项目根目录绝对路径（含 .env 或 pyproject.toml）",
                validator=validate_dir,
            ),
            on_custom_done,
        )

    def _open_instance_selector(self, *, instances: list[Path] | None = None, on_startup: bool = False) -> None:
        items = list(instances) if instances is not None else self._discover_instances()
        if self.project_dir not in items and _is_nb_project_dir(self.project_dir):
            items.insert(0, self.project_dir)
        options: list[tuple[str, Any]] = [
            (_format_instance_option(p, current=self.project_dir), p) for p in items
        ]
        options.append(("自定义路径…", _CUSTOM_INSTANCE_SENTINEL))
        title = "选择要配置的 NoneBot 实例" if on_startup else "切换 NoneBot 实例"

        def on_picked(res: tuple[bool, Any] | None) -> None:
            if not res or not res[0]:
                return
            chosen = res[1]
            if chosen == _CUSTOM_INSTANCE_SENTINEL:
                self._open_custom_path_modal()
            elif isinstance(chosen, Path):
                if chosen != self.project_dir or on_startup:
                    self._switch_project_dir(chosen)

        self.push_screen(OptionsModal(title, options, self.project_dir), on_picked)

    # ---- 行构造 ----

    def _field_entry(self, fn: str, path: str, *, label: str | None = None, help_override: str | None = None) -> _Entry:
        meta = _FIELD_META[(fn, path)]
        ftype = meta["type"]
        opt = meta["optional"]
        val = self._get(fn, path)
        lbl = label or _cn(fn, path)
        r_text, r_cls = _fmt_val_markup(fn, path, val)
        type_label = _TYPE_CN.get(ftype, ftype) + ("（可选）" if opt else "")
        h_meta = _fmt_meta_rows([
            ("文件", fn),
            ("键名", path),
            ("类型", type_label),
            ("默认", _fmt_default(meta["default"], fn=fn, path=path)),
        ])
        h_body = help_override if help_override is not None else meta["comment"]

        # 集合类型在菜单里直接显示为可钻入子页（子菜单右侧只保留文件与键名）
        sub_meta = _fmt_meta_rows([("文件", fn), ("键名", path)])
        if (fn, path) == (".env", "AGENT_ACP_ENV"):
            return _Entry("sub", f"▸ {lbl}", r_text, r_cls, sub_meta, h_body, (f"envdict:", f"{_file_cn(fn)} / {lbl}"))
        if (fn, path) in _LADDER_KEYS:
            return _Entry("sub", f"▸ {lbl}", r_text, r_cls, sub_meta, h_body, (f"ladder:{fn}|{path}", f"{_file_cn(fn)} / {lbl}"))
        if (fn, path) == ("approval_policy.yaml", "custom_rules"):
            return _Entry("sub", f"▸ {lbl}", r_text, r_cls, sub_meta, h_body, (f"rules:", f"{_file_cn(fn)} / {lbl}"))
        if (fn, path) == ("media_config.yaml", "exemptions"):
            return _Entry("sub", f"▸ {lbl}", r_text, r_cls, sub_meta, h_body, (f"exempt:", f"{_file_cn(fn)} / {lbl}"))
        if _is_plain_str_list(fn, path):
            return _Entry("sub", f"▸ {lbl}", r_text, r_cls, sub_meta, h_body, (f"list:{fn}|{path}", f"{_file_cn(fn)} / {lbl}"))
        if (fn, path) in _MULTI_ENUM_OPTIONS:
            return _Entry("field", lbl, r_text, r_cls, h_meta, h_body, (fn, path))
        if (fn, path) == (".env", "AGENT_SCOPE"):
            cur_s = str(val or DEFAULT_SCOPE).strip() or DEFAULT_SCOPE
            return _Entry("custom", lbl, cur_s, "val-norm", h_meta, h_body, "agent_scope")
        if (fn, path) == (".env", "AGENT_MEMORY_HF_ENDPOINT"):
            disp = "官方源" if not val else ("社区镜像" if str(val).rstrip("/") == _HF_MIRROR_ENDPOINT else str(val))
            return _Entry("custom", lbl, disp, "val-norm" if val else "val-muted", h_meta, h_body, "hf_endpoint")
        if (fn, path) == ("user_lists.yaml", "master_users"):
            return _Entry("custom", lbl, r_text, r_cls, h_meta, h_body, "master_single")
        return _Entry("field", lbl, r_text, r_cls, h_meta, h_body, (fn, path))

    def _build_entries(self) -> tuple[str, list[_Entry]]:
        if self._stack:
            route, heading, _ = self._stack[-1]
            if route.startswith("file:"):
                return heading, self._build_file_entries(route[5:])
            if route.startswith("group:"):
                fn, grp = route[6:].split("|", 1)
                return heading, self._build_group_entries(fn, grp)
            if route.startswith("list:"):
                fn, path = route[5:].split("|", 1)
                return heading, self._build_list_entries(fn, path)
            if route == "envdict:":
                return heading, self._build_envdict_entries()
            if route.startswith("ladder:"):
                fn, path = route[7:].split("|", 1)
                return heading, self._build_ladder_entries(fn, path)
            if route == "rules:":
                return heading, self._build_rules_entries()
            if route == "exempt:":
                return heading, self._build_exempt_entries()
            if route.startswith("mem:"):
                return self._memory_ctl.build_route_entries(route, heading)

        tid = _MAIN_TABS[self._tab_idx][0]
        if tid == "main":
            return self._build_main_entries()
        if tid == "quick":
            return self._build_quick_entries()
        if tid == "detail":
            rows = [_Entry("sep", "选择配置分类（Enter 进入，Esc 返回）")]
            for fn, cname, desc in _DETAIL_FILES:
                cnt = _file_key_count(fn)
                rows.append(_Entry(
                    "sub",
                    f"▸ {cname}",
                    f"{cnt} 项",
                    "val-muted",
                    _fmt_meta_rows([("文件", fn), ("条目", f"{cnt} 项")]),
                    desc,
                    (f"file:{fn}", f"详细配置 / {cname}"),
                ))
            return "详细配置", rows
        if tid == "memory":
            return self._memory_ctl.build_tab_entries()
        return "只读配置体检", []

    def _pyproject_status_text(self) -> str:
        pyproj = self.project_dir / "pyproject.toml"
        if not pyproj.is_file():
            return "未发现"
        st = check_pyproject_registration(pyproj.read_text(encoding="utf-8"))
        return {"registered": "已登记", "legacy": "旧插件名", "missing": "未登记", "no_nonebot": "无插件段"}.get(st, st)

    def _build_main_entries(self) -> tuple[str, list[_Entry]]:
        env = self._draft[".env"]
        backend = str(env.get("AGENT_ACP_BACKEND") or "").strip() or "未配置"
        scope = str(env.get("AGENT_SCOPE") or DEFAULT_SCOPE).strip() or DEFAULT_SCOPE
        mem_on = "已开启" if env.get("AGENT_MEMORY_ENABLED") else "已关闭"
        pyst = self._pyproject_status_text()
        return "概览", [
            _Entry("info", "项目目录", str(self.project_dir), "val-muted"),
            _Entry("info", "配置目录", str(self.cfg_dir), "val-muted"),
            _Entry("info", "ACP 后端类型", backend, "val-norm" if backend != "未配置" else "val-muted"),
            _Entry("info", "平台作用域", scope, "val-norm"),
            _Entry("info", "启用长期向量记忆", mem_on, "val-on" if mem_on == "已开启" else "val-off"),
            _Entry("info", "插件登记状态", pyst, "val-on" if pyst == "已登记" else "val-muted"),
            _Entry("info", "配置覆盖范围", f"7 份文件 · {len(_FIELD_META)} 项", "val-muted"),
            _Entry("sep", ""),
            _Entry("action", "切换实例／自定义路径", "", "val-norm", _fmt_meta_rows([("操作", "切换实例"), ("当前目录", str(self.project_dir))]), "在本账号发现的 NoneBot 实例间切换，或手动输入自定义项目目录路径。", "switch_instance"),
            _Entry("action", "保存", "F10", "val-muted", _fmt_meta_rows([("操作", "保存"), ("按键", "F10 / Ctrl+S")]), "校验并写入已修改的配置文件（写入前自动备份），保留在当前界面。", "save"),
            _Entry("action", "保存并退出", "", "val-norm", _fmt_meta_rows([("操作", "保存并退出")]), "校验并写入已修改的配置文件，成功后退出配置工具。", "save_exit"),
            _Entry("action", "放弃并退出", "", "val-norm", _fmt_meta_rows([("操作", "放弃并退出")]), "不保存本次未落盘修改并退出配置工具。", "discard_exit"),
        ]

    def _build_quick_entries(self) -> tuple[str, list[_Entry]]:
        env = self._draft[".env"]
        chat = self._draft["chat_config.yaml"]
        users = self._draft["user_lists.yaml"]
        backend = str(env.get("AGENT_ACP_BACKEND") or "").strip()
        argv = env.get("AGENT_ACP_ARGV") if isinstance(env.get("AGENT_ACP_ARGV"), list) else []
        strict = backend == "agy_stdio" and bool(chat.get("gemini_strict_mode", False))

        rows: list[_Entry] = [
            _Entry("sep", "ACP 后端与模型"),
            self._field_entry(".env", "AGENT_ACP_BACKEND"),
        ]
        if backend == "standard":
            rows.append(self._field_entry(".env", "AGENT_ACP_URL", label=f"{_cn('.env', 'AGENT_ACP_URL')} *"))
            rows.append(self._field_entry(".env", "AGENT_ACP_BEARER"))
        elif backend == "standard_stdio":
            cmd_s = shlex.join(argv) if argv else ""
            rows.append(_Entry(
                "custom", "子进程启动命令 *", cmd_s or "未配置", "val-norm" if cmd_s else "val-muted",
                _fmt_meta_rows([("文件", ".env"), ("键名", "AGENT_ACP_ARGV"), ("类型", "命令（必填）")]),
                "必填，空格分隔，首项须为可执行文件绝对路径。\n例如：/path/to/agent-acp --flag",
                "q_stdio_cmd",
            ))
        elif backend == "agy_stdio":
            b = argv[0] if argv else ""
            ag = argv[argv.index("--agent") + 1] if ("--agent" in argv and argv.index("--agent") + 1 < len(argv)) else self._pending_agy_agent
            rows.append(_Entry(
                "custom", "agy 绝对路径 *", b or "未配置", "val-norm" if b else "val-muted",
                _fmt_meta_rows([("文件", ".env"), ("键名", "AGENT_ACP_ARGV"), ("类型", "路径（必填）")]),
                "必填，agy 可执行文件绝对路径。\n例如：/usr/local/bin/agy",
                "q_agy_bin",
            ))
            rows.append(_Entry(
                "custom", "自定义 --agent 名称", ag or "未配置（随默认）", "val-norm" if ag else "val-muted",
                _fmt_meta_rows([("文件", ".env"), ("键名", "AGENT_ACP_ARGV"), ("类型", "文本（可选）")]),
                "可选，留空使用默认代理。",
                "q_agy_agent",
            ))
            rows.append(self._field_entry(
                "chat_config.yaml", "gemini_strict_mode",
                help_override="仅 agy_stdio 提示。个人订阅制 AGY 账号条款要求仅限本人独占使用；开启后仅响应主人私聊，静默跳过全部群聊与他人。",
            ))
        rows.append(self._field_entry(".env", "AGENT_ACP_CWD", label=f"{_cn('.env', 'AGENT_ACP_CWD')} *"))
        rows.append(self._field_entry(
            ".env", "AGENT_ACP_MODEL",
            help_override="可选，例如 模型名 或 提供商/模型，根据不同后端传入要求会有变化；直接回车留空则使用后端默认模型。",
        ))

        masters = users.get("master_users") if isinstance(users.get("master_users"), list) else []
        master_id = masters[0] if masters else ""
        ex_priv = chat.get("session_idle_reset_exempt", {}).get("private", [])
        exempt_on = bool(master_id and master_id in ex_priv)
        rows.extend([
            _Entry("sep", "身份与作用域"),
            self._field_entry(".env", "AGENT_SCOPE"),
            self._field_entry("user_lists.yaml", "master_users", label=f"{_cn('user_lists.yaml', 'master_users')} *" if strict else None),
            self._field_entry("user_lists.yaml", "admin_users"),
            _Entry(
                "custom", "主人私聊豁免闲置清理", "已开启" if exempt_on else ("需先填主人" if not master_id else "已关闭"),
                "val-on" if exempt_on else "val-muted",
                _fmt_meta_rows([("文件", "chat_config.yaml"), ("键名", "session_idle_reset_exempt.private"), ("类型", "开关")]),
                "开启后将主人私聊加入清理豁免名单，避免长期私聊上下文被自动清空。",
                "q_exempt",
            ),
            _Entry("sep", "消息触发"),
        ])
        if strict:
            rows.append(_Entry("info", "主人独占模式已生效", "仅放行主人私聊", "val-on"))
        else:
            rows.append(self._field_entry("chat_config.yaml", "private_trigger"))
            rows.append(self._field_entry("chat_config.yaml", "group_trigger"))
            if str(chat.get("group_trigger") or "at") == "keyword":
                rows.append(self._field_entry("chat_config.yaml", "keywords"))

        rows.extend([
            _Entry("sep", "MCP 与长期记忆"),
            self._field_entry(".env", "AGENT_MCP_ENABLED"),
        ])
        if bool(env.get("AGENT_MCP_ENABLED", False)):
            rows.append(self._field_entry(".env", "AGENT_MCP_PORT"))
        rows.append(self._field_entry("mcp_tools.yaml", "enabled"))
        rows.append(self._field_entry(".env", "AGENT_MEMORY_ENABLED"))
        if bool(env.get("AGENT_MEMORY_ENABLED", False)):
            rows.append(self._field_entry(".env", "AGENT_MEMORY_HF_ENDPOINT"))
            rows.append(_Entry("action", "立即预下载嵌入模型", "", "val-norm", _fmt_meta_rows([("操作", "模型预下载")]), "临时切回终端执行嵌入模型预下载（显示完整进度条），完成后按回车返回。", "predownload"))
        pyst = self._pyproject_status_text()
        rows.extend([
            _Entry("sep", "项目登记"),
            _Entry("action", "登记 pyproject.toml", pyst, "val-on" if pyst == "已登记" else "val-muted", _fmt_meta_rows([("文件", "pyproject.toml")]), f"在当前项目的 pyproject.toml 中登记 {PLUGIN_MODULE_NAME}（修改前自动备份）。", "patch_pyproj"),
        ])
        return "初始化配置", rows

    def _build_file_entries(self, fn: str) -> list[_Entry]:
        rows: list[_Entry] = []
        if fn == ".env":
            env_groups: list[tuple[str, set[str]]] = [
                ("ACP 后端与连接", {
                    "AGENT_ACP_BACKEND", "AGENT_SCOPE", "AGENT_ACP_URL", "AGENT_ACP_CWD",
                    "AGENT_ACP_BEARER", "AGENT_ACP_ARGV", "AGENT_ACP_ENV", "AGENT_ACP_MODEL",
                    "AGENT_ACP_ELICITATION_FORM", "AGENT_ACP_COMPAT_MODE", "AGENT_ACP_COMPAT_INCLUDE",
                    "AGENT_API_TIMEOUT",
                }),
                ("反向 MCP 与目录", {
                    "AGENT_MCP_ENABLED", "AGENT_MCP_HOST", "AGENT_MCP_PORT",
                    "AGENT_API_KEY", "AGENT_PLUGIN_CUSTOM_DIR",
                }),
                ("长期向量记忆与辅助模型", {
                    "AGENT_MEMORY_ENABLED", "AGENT_MEMORY_DATA_DIR", "AGENT_MEMORY_EMBEDDING_MODEL",
                    "AGENT_MEMORY_EMBEDDING_CACHE_DIR", "AGENT_MEMORY_HF_ENDPOINT",
                    "AGENT_MEMORY_CROSS_SCOPE_ENABLED", "AGENT_MEMORY_RECALL_MIN_CHARS", "AGENT_AUX_MODEL",
                }),
            ]
            seen: set[str] = set()
            all_names = [name for name, _d, _t, _c in ENV_SPEC]
            for title, keys in env_groups:
                matched = [n for n in all_names if n in keys]
                if not matched:
                    continue
                rows.append(_Entry("sep", title))
                for n in matched:
                    rows.append(self._field_entry(".env", n))
                    seen.add(n)
                if title == "长期向量记忆与辅助模型":
                    rows.append(_Entry("action", "立即预下载嵌入模型", "", "val-norm", _fmt_meta_rows([("操作", "模型预下载")]), "按当前模型、缓存目录与下载源，临时切回终端预下载。", "predownload"))
            leftover = [n for n in all_names if n not in seen]
            if leftover:
                rows.append(_Entry("sep", "其他"))
                for n in leftover:
                    rows.append(self._field_entry(".env", n))
            return rows
        for node in YAML_SPECS[fn]:
            if isinstance(node, _Section):
                rows.append(_Entry("sep", node.title))
            elif isinstance(node, _Key):
                rows.append(self._field_entry(fn, node.name))
            elif isinstance(node, _Group):
                cname = _cn(fn, node.name)
                rows.append(_Entry(
                    "sub", f"▸ {cname}", f"{len(node.children)} 项", "val-muted",
                    _fmt_meta_rows([("文件", fn), ("分组", node.name), ("条目", f"{len(node.children)} 项")]),
                    "\n".join(node.comment),
                    (f"group:{fn}|{node.name}", f"{_file_cn(fn)} / {cname}"),
                ))
        return rows

    def _build_group_entries(self, fn: str, grp: str) -> list[_Entry]:
        rows: list[_Entry] = []
        for node in YAML_SPECS[fn]:
            if isinstance(node, _Group) and node.name == grp:
                for c in node.children:
                    rows.append(self._field_entry(fn, f"{grp}.{c.name}"))
        return rows

    def _build_list_entries(self, fn: str, path: str) -> list[_Entry]:
        meta = _FIELD_META[(fn, path)]
        val = self._get(fn, path)
        h_meta = _fmt_meta_rows([("文件", fn), ("键名", path)])
        rows: list[_Entry] = [
            _Entry("action", "+ 添加新条目", "", "val-norm", h_meta, "添加一条新记录。", ("list_add", fn, path)),
        ]
        if meta["optional"]:
            if val is None:
                rows.append(_Entry("action", "设为显式空列表", "", "val-muted", h_meta, "当前为“未配置”（使用默认回退逻辑）；改为显式空列表表示一个也不放行。", ("list_empty", fn, path)))
            else:
                rows.append(_Entry("action", "恢复为未配置", "", "val-muted", h_meta, "恢复为未配置（回退默认逻辑）。", ("list_unset", fn, path)))
        if val is None:
            rows.append(_Entry("info", "当前状态：未配置（回退默认）", "", "val-muted"))
        elif not val:
            rows.append(_Entry("info", "当前列表为空", "", "val-muted"))
        else:
            for i, item in enumerate(val):
                rows.append(_Entry(
                    "list_item", f"{i + 1}. {item}", "", "val-norm",
                    h_meta, "Enter 编辑此项，Delete／Backspace 删除此项。",
                    (fn, path, i),
                ))
        return rows

    def _build_envdict_entries(self) -> list[_Entry]:
        ed = self._get(".env", "AGENT_ACP_ENV") or {}
        h_meta = _fmt_meta_rows([("文件", ".env"), ("键名", "AGENT_ACP_ENV")])
        rows: list[_Entry] = [
            _Entry("action", "+ 添加环境变量", "", "val-norm", h_meta, "添加一对传给子进程的环境变量键值。", ("env_add",)),
        ]
        if not ed:
            rows.append(_Entry("info", "当前无附加环境变量", "", "val-muted"))
        else:
            for k, v in ed.items():
                rows.append(_Entry("dict_item", str(k), str(v), "val-norm", h_meta, "Enter 修改值，Delete／Backspace 删除此变量。", ("env_kv", str(k))))
        return rows

    def _build_ladder_entries(self, fn: str, path: str) -> list[_Entry]:
        lad = self._get(fn, path) or []
        h_meta = _fmt_meta_rows([("文件", fn), ("键名", path)])
        rows: list[_Entry] = [
            _Entry("action", "+ 添加压缩档位", "", "val-norm", h_meta, "输入最大长边像素与压缩质量（1-100）。", ("lad_add", fn, path)),
        ]
        if not lad:
            rows.append(_Entry("info", "当前无压缩档位", "", "val-muted"))
        else:
            for i, pair in enumerate(lad):
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    rows.append(_Entry("ladder_item", f"档位 {i + 1}", f"长边 {pair[0]}px · 质量 {pair[1]}", "val-norm", h_meta, "Enter 修改长边与质量，Delete／Backspace 删除。", (fn, path, i)))
        return rows

    def _build_rules_entries(self) -> list[_Entry]:
        rules = self._get("approval_policy.yaml", "custom_rules") or []
        h_meta = _fmt_meta_rows([("文件", "approval_policy.yaml"), ("键名", "custom_rules")])
        rows: list[_Entry] = [
            _Entry("action", "+ 添加规则（高级 YAML／JSON）", "", "val-norm", h_meta, "单条自定义规则结构较灵活，请输入单条映射对象（如 {tool: run_command, action: ask}）。", ("rule_add",)),
        ]
        if not rules:
            rows.append(_Entry("info", "当前无自定义规则", "", "val-muted"))
        else:
            for i, r in enumerate(rules):
                preview = str(r.get("name") or r.get("tool") or f"规则 {i + 1}") if isinstance(r, dict) else f"规则 {i + 1}"
                rows.append(_Entry("rule_item", f"{i + 1}. {preview}", "", "val-norm", h_meta, "Enter 编辑该条规则，Delete／Backspace 删除。", (i,)))
        return rows

    def _build_exempt_entries(self) -> list[_Entry]:
        ex = self._get("media_config.yaml", "exemptions") or {}
        h_meta = _fmt_meta_rows([("文件", "media_config.yaml"), ("键名", "exemptions")])
        rows: list[_Entry] = [
            _Entry("action", "+ 添加豁免项（高级）", "", "val-norm", h_meta, "输入目标域键与规则值（支持 YAML／JSON）。", ("ex_add",)),
        ]
        if not ex:
            rows.append(_Entry("info", "当前无媒体豁免项", "", "val-muted"))
        else:
            for k, v in ex.items():
                rows.append(_Entry("dict_item", str(k), str(v) if not isinstance(v, (dict, list)) else "已配置", "val-norm", h_meta, "Enter 修改，Delete／Backspace 删除。", ("ex_kv", str(k))))
        return rows

    # ---- 渲染 ----

    def _render_tabs(self) -> None:
        in_sub = bool(self._stack)
        for i, (tid, _) in enumerate(_MAIN_TABS):
            btn = self.query_one(f"#mtab-{tid}", Button)
            btn.set_class(i == self._tab_idx, "-active")
            btn.display = (i == self._tab_idx) if in_sub else True

    def _render_current(self, *, select_index: int | None = None) -> None:
        self._render_tabs()
        heading, entries = self._build_entries()
        self._entries = entries
        heading_w = self.query_one("#heading", Static)
        if self._stack:
            heading_w.display = True
            heading_w.update(f"{heading}  （Esc 返回）")
        else:
            heading_w.display = False

        tid = _MAIN_TABS[self._tab_idx][0]
        lv = self.query_one("#menu-list", ListView)
        log = self.query_one("#check-log", RichLog)
        if not self._stack and tid == "check":
            lv.display = False
            log.display = True
            self.set_focus(None)
            self.call_after_refresh(self._run_check_into_log)
            self._set_help(
                _fmt_meta_rows([("命令", "nb-acp check"), ("模式", "只读检查")]),
                "只读检查当前已落盘的配置。\n\n可用 ↑↓ 或 PgUp／PgDn 滚动报告，←→ 切换标签页。\n未保存的修改请先按 F10 保存。",
            )
            return

        log.display = False
        lv.display = True
        lv.clear()
        for i, e in enumerate(entries):
            l_cls = {
                "sub": "row-l-sub",
                "mem_fact": "row-l-sub",
                "action": "row-l-act",
                "sep": "row-l-sep",
                "info": "row-l-info",
            }.get(e.kind, "row-l")
            if e.right:
                box = Horizontal(
                    Label(e.left, classes=l_cls, markup=False),
                    Label(e.right, classes=f"row-r {e.right_cls}", markup=False),
                    classes="row-box",
                )
            else:
                box = Horizontal(Label(e.left, classes=f"{l_cls} row-wide", markup=False), classes="row-box")
            item = ListItem(box)
            if e.kind in ("sep", "info"):
                item.add_class(f"kind-{e.kind}")
                item.disabled = True
                if e.kind == "sep":
                    if i == 0:
                        item.add_class("is-first")
                    if not e.left.strip():
                        item.add_class("is-blank")
            lv.append(item)

        first = next((i for i, e in enumerate(entries) if e.kind not in ("sep", "info")), 0)
        idx = first if select_index is None else min(max(0, select_index), max(0, len(entries) - 1))
        if entries and entries[idx].kind in ("sep", "info"):
            idx = first
        lv.index = idx
        lv.focus()
        self.call_after_refresh(self._sync_list_highlight, idx)
        self._show_help_for(idx)

    def _sync_list_highlight(self, idx: int) -> None:
        lv = self.query_one("#menu-list", ListView)
        if not lv.display or not lv.children:
            return
        target = min(max(0, idx), len(lv.children) - 1)
        lv.index = target
        for i, child in enumerate(lv.children):
            if isinstance(child, ListItem):
                child.highlighted = i == target

    def _set_help(self, meta_markup: str, body: str) -> None:
        hm = self.query_one("#help-meta", Static)
        hm.update(meta_markup)
        hm.display = bool(meta_markup)
        self.query_one("#help-body", Static).update(body)

    def _show_help_for(self, idx: int | None) -> None:
        if idx is None or not (0 <= idx < len(self._entries)):
            self._set_help("", "")
            return
        e = self._entries[idx]
        self._set_help(e.help_meta, e.help_body)

    def _set_status(self, msg: str = "") -> None:
        if msg:
            self.query_one("#ftr-status", Static).update(msg)
        else:
            n = len(self._modified_files)
            self.query_one("#ftr-status", Static).update(f"● {n} 个文件待保存" if n else "")

    def _run_check_into_log(self) -> None:
        log = self.query_one("#check-log", RichLog)
        log.clear()
        lines: list[str] = []
        run_check(self.project_dir, self.custom_dir, output_fn=lines.append)
        for line in lines:
            safe = rich_escape(line)
            if line.startswith("[OK]"):
                log.write(f"[bold #7ee787]{safe}[/]")
            elif line.startswith("[WARN]"):
                log.write(f"[bold #fbbf24]{safe}[/]")
            elif line.startswith("[FAIL]"):
                log.write(f"[bold #f87171]{safe}[/]")
            else:
                log.write(safe)

    # ---- 事件 ----

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if event.list_view.id == "menu-list":
            self._show_help_for(event.list_view.index)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "menu-list":
            return
        idx = event.list_view.index
        if idx is None or not (0 <= idx < len(self._entries)):
            return
        e = self._entries[idx]
        if self._memory_ctl.handle_select(e, idx):
            return
        if e.kind == "sub":
            route, heading = e.payload
            self._stack.append((route, heading, idx))
            self._render_current()
        elif e.kind == "action":
            self._run_action(e.payload)
        elif e.kind == "field":
            self._edit_field(e.payload[0], e.payload[1], idx)
        elif e.kind == "custom":
            self._edit_custom(e.payload, idx)
        elif e.kind == "list_item":
            self._edit_list_item(*e.payload, idx)
        elif e.kind == "dict_item":
            self._edit_dict_item(e.payload, idx)
        elif e.kind == "ladder_item":
            self._edit_ladder_item(*e.payload, idx)
        elif e.kind == "rule_item":
            self._edit_rule_item(e.payload[0], idx)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid.startswith("mtab-") and not self._stack:
            tid = bid[5:]
            self._tab_idx = next(i for i, (t, _) in enumerate(_MAIN_TABS) if t == tid)
            self._render_current()

    # ---- 编辑弹窗 ----

    def _edit_field(self, fn: str, path: str, idx: int) -> None:
        meta = _FIELD_META[(fn, path)]
        ftype = meta["type"]
        cur = self._get(fn, path)
        title = _cn(fn, path)

        if ftype == "bool":
            def on_bool(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    self._apply_field_update(fn, path, bool(res[1]))
                    self._render_current(select_index=idx)
            self.push_screen(OptionsModal(title, [("已开启", True), ("已关闭", False)], bool(cur)), on_bool)
            return

        if (fn, path) in _ENUM_OPTIONS:
            def on_enum(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    self._apply_field_update(fn, path, str(res[1]))
                    self._render_current(select_index=idx)
            self.push_screen(OptionsModal(title, _ENUM_OPTIONS[(fn, path)], str(cur or "")), on_enum)
            return

        if (fn, path) in _MULTI_ENUM_OPTIONS:
            def on_multi(res: tuple[bool, list[str]] | None) -> None:
                if res and res[0]:
                    self._apply_field_update(fn, path, res[1])
                    self._render_current(select_index=idx)
            self.push_screen(MultiSelectModal(title, _MULTI_ENUM_OPTIONS[(fn, path)], list(cur or [])), on_multi)
            return

        def validate_scalar(raw: str) -> Any:
            s = raw.strip()
            if ftype == "str":
                return s
            if ftype == "int":
                if not s:
                    raise ValueError("请输入整数。")
                return int(s)
            if ftype == "float":
                if not s:
                    raise ValueError("请输入数字。")
                return float(s)
            return s

        hint = f"键名：{path}  |  类型：{_TYPE_CN.get(ftype, ftype)}  |  默认：{_fmt_default(meta['default'], fn=fn, path=path)}\nEnter 确认  Esc 取消"

        def on_text(res: tuple[bool, Any] | None) -> None:
            if res and res[0]:
                self._apply_field_update(fn, path, res[1])
                self._render_current(select_index=idx)

        self.push_screen(
            InputModal(title, "" if cur is None else str(cur), hint, password=(fn, path) in _SECRET_KEYS, validator=validate_scalar),
            on_text,
        )

    def _edit_custom(self, key: str, idx: int) -> None:
        env = self._draft[".env"]
        users = self._draft["user_lists.yaml"]
        chat = self._draft["chat_config.yaml"]

        if key == "agent_scope":
            cur = valid_scope(str(env.get("AGENT_SCOPE") or "")) or DEFAULT_SCOPE
            opts = [(lbl, val) for val, lbl in _SCOPE_CHOICES]
            cur_tag = cur if any(val == cur for _, val in opts) else "custom"

            def apply_new_scope(new_scope: str) -> None:
                if new_scope == cur:
                    return
                if not has_any_scoped_ids(users, chat):
                    self._set_raw(".env", "AGENT_SCOPE", new_scope)
                    self._render_current(select_index=idx)
                    return

                def on_confirm(choice: str | None) -> None:
                    if choice == "clear":
                        clear_all_scoped_ids(users, chat)
                        self._modified_files.update(("user_lists.yaml", "chat_config.yaml"))
                        self._set_raw(".env", "AGENT_SCOPE", new_scope)
                        self._render_current(select_index=idx)
                    elif choice == "keep":
                        self._set_raw(".env", "AGENT_SCOPE", new_scope)
                        self._render_current(select_index=idx)

                self.push_screen(
                    MessageModal(
                        "确认切换平台作用域",
                        f"作用域将从 {cur} 切换为 {new_scope}。\n现有所有名单、豁免与巡查群中的 ID 将按新作用域解析，容易造成串号：",
                        choices=[
                            ("切换并清空现有账号 ID（推荐）", "clear"),
                            ("仅切换并保留现有 ID", "keep"),
                            ("取消", "cancel"),
                        ],
                    ),
                    on_confirm,
                )

            def on_pick(res: tuple[bool, Any] | None) -> None:
                if not (res and res[0]):
                    return
                picked = str(res[1])
                if picked != "custom":
                    apply_new_scope(picked)
                    return

                def val_s(raw: str) -> str:
                    parsed = valid_scope(raw)
                    if parsed is None:
                        raise ValueError("仅支持字母、数字、下划线或短横线。")
                    return parsed

                def on_custom(cr: tuple[bool, Any] | None) -> None:
                    if cr and cr[0]:
                        apply_new_scope(str(cr[1]))

                self.push_screen(
                    InputModal("自定义平台作用域", cur if cur_tag == "custom" else "", "仅支持字母、数字、下划线或短横线", validator=val_s),
                    on_custom,
                )

            self.push_screen(OptionsModal("平台作用域", opts, cur_tag), on_pick)
        elif key == "q_stdio_cmd":
            argv = env.get("AGENT_ACP_ARGV") if isinstance(env.get("AGENT_ACP_ARGV"), list) else []
            def val_cmd(raw: str) -> list[str]:
                parts = shlex.split(raw.strip())
                if not parts or not Path(parts[0]).expanduser().is_absolute():
                    raise ValueError("不能为空，且首项须为绝对路径。")
                return parts
            def done(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    self._set_raw(".env", "AGENT_ACP_ARGV", res[1])
                    self._render_current(select_index=idx)
            self.push_screen(InputModal("子进程启动命令", shlex.join(argv), "空格分隔，例如 /path/to/agent-acp --flag", validator=val_cmd), done)
        elif key == "q_agy_bin":
            argv = env.get("AGENT_ACP_ARGV") if isinstance(env.get("AGENT_ACP_ARGV"), list) else []
            cur = argv[0] if argv else (shutil.which("agy") or "")
            def val_bin(raw: str) -> str:
                s = raw.strip()
                if not s or not Path(s).expanduser().is_absolute():
                    raise ValueError("请填写绝对路径。")
                return str(Path(s).expanduser())
            def done(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    new_argv = [res[1], "acp", "--process-per-session"]
                    ag = argv[argv.index("--agent") + 1] if ("--agent" in argv and argv.index("--agent") + 1 < len(argv)) else self._pending_agy_agent
                    if ag:
                        new_argv.extend(["--agent", ag])
                    self._set_raw(".env", "AGENT_ACP_ARGV", new_argv)
                    self._render_current(select_index=idx)
            self.push_screen(InputModal("agy 绝对路径", cur, "例如 /usr/local/bin/agy", validator=val_bin), done)
        elif key == "q_agy_agent":
            argv = env.get("AGENT_ACP_ARGV") if isinstance(env.get("AGENT_ACP_ARGV"), list) else []
            cur = argv[argv.index("--agent") + 1] if ("--agent" in argv and argv.index("--agent") + 1 < len(argv)) else self._pending_agy_agent
            def done(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    ag = str(res[1]).strip()
                    self._pending_agy_agent = ag
                    base_bin = argv[0] if argv else (shutil.which("agy") or "")
                    if base_bin:
                        new_argv = [base_bin, "acp", "--process-per-session"]
                        if ag:
                            new_argv.extend(["--agent", ag])
                        self._set_raw(".env", "AGENT_ACP_ARGV", new_argv)
                    else:
                        self.push_screen(MessageModal("已暂存", "已暂存 --agent 名称，请继续填写“agy 绝对路径”使其生效。"))
                    self._render_current(select_index=idx)
            self.push_screen(InputModal("自定义 --agent 名称", cur, "可选，留空使用默认代理"), done)
        elif key == "q_exempt":
            masters = users.get("master_users") if isinstance(users.get("master_users"), list) else []
            if not masters:
                self.push_screen(MessageModal("提示", "请先填写“主人账号”，再开启主人私聊豁免。"))
                return
            mcid = masters[0]
            ex = dict(chat.get("session_idle_reset_exempt") or {"private": [], "group": []})
            priv = list(ex.get("private") or [])
            if mcid in priv:
                priv = [x for x in priv if x != mcid]
            else:
                priv.insert(0, mcid)
            ex["private"] = priv
            self._set_raw("chat_config.yaml", "session_idle_reset_exempt", ex)
            self._render_current(select_index=idx)
        elif key == "master_single":
            masters = users.get("master_users") if isinstance(users.get("master_users"), list) else []
            cur = str(masters[0]) if masters else ""
            def val_m(raw: str) -> str:
                if not raw.strip():
                    return ""
                return _normalize_bare_id(raw)
            def done(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    mid = res[1]
                    self._set_raw("user_lists.yaml", "master_users", [mid] if mid else None)
                    if mid:
                        admins = list(users.get("admin_users") or [])
                        if mid not in admins:
                            admins.insert(0, mid)
                            self._set_raw("user_lists.yaml", "admin_users", admins)
                    self._render_current(select_index=idx)
            self.push_screen(InputModal("主人账号（限 1 个）", cur, "填写账号 ID（例如 10001）；留空表示未配置（随默认）", validator=val_m), done)
        elif key == "hf_endpoint":
            cur = str(env.get("AGENT_MEMORY_HF_ENDPOINT") or "").strip().rstrip("/")
            cur_tag = "official" if not cur else ("mirror" if cur == _HF_MIRROR_ENDPOINT else "custom")
            opts = [
                ("Hugging Face 官方源（huggingface.co）", "official"),
                (f"社区镜像（{_HF_MIRROR_ENDPOINT}）", "mirror"),
                ("自定义地址…", "custom"),
            ]
            def on_pick(res: tuple[bool, Any] | None) -> None:
                if not (res and res[0]):
                    return
                if res[1] == "official":
                    self._set_raw(".env", "AGENT_MEMORY_HF_ENDPOINT", "")
                    self._render_current(select_index=idx)
                elif res[1] == "mirror":
                    self._set_raw(".env", "AGENT_MEMORY_HF_ENDPOINT", _HF_MIRROR_ENDPOINT)
                    self._render_current(select_index=idx)
                else:
                    def on_url(ur: tuple[bool, Any] | None) -> None:
                        if ur and ur[0]:
                            self._set_raw(".env", "AGENT_MEMORY_HF_ENDPOINT", ur[1])
                            self._render_current(select_index=idx)
                    self.push_screen(
                        InputModal("自定义下载源地址", cur if cur_tag == "custom" else "", "须以 http:// 或 https:// 开头", validator=_normalize_hf_endpoint_input),
                        on_url,
                    )
            self.push_screen(OptionsModal("嵌入模型下载源", opts, cur_tag), on_pick)

    def _edit_list_item(self, fn: str, path: str, item_idx: int, row_idx: int) -> None:
        lst = list(self._get(fn, path) or [])
        is_id = (fn, path) in _ID_LIST_KEYS
        validator = _normalize_bare_id if is_id else (lambda r: r.strip() or (_ for _ in ()).throw(ValueError("不能为空。")))
        hint = "直接输入账号／群号 ID（例如 10001）" if is_id else "输入文本内容"
        def done(res: tuple[bool, Any] | None) -> None:
            if res and res[0]:
                lst[item_idx] = res[1]
                self._set_raw(fn, path, lst)
                self._render_current(select_index=row_idx)
        self.push_screen(InputModal(f"编辑{_cn(fn, path)}", str(lst[item_idx]), hint, validator=validator), done)

    def _edit_dict_item(self, payload: tuple, row_idx: int) -> None:
        kind = payload[0]
        if kind == "env_kv":
            _, k = payload
            ed = dict(self._get(".env", "AGENT_ACP_ENV") or {})
            def done(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    ed[k] = str(res[1])
                    self._set_raw(".env", "AGENT_ACP_ENV", ed)
                    self._render_current(select_index=row_idx)
            self.push_screen(InputModal(f"修改 {k}", str(ed[k]), "输入变量值"), done)
        elif kind == "ex_kv":
            _, k = payload
            ex = dict(self._get("media_config.yaml", "exemptions") or {})
            def val_ex(raw: str) -> Any:
                return yaml.safe_load(raw) if raw.strip() else ""
            def done(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    ex[k] = res[1]
                    self._set_raw("media_config.yaml", "exemptions", ex)
                    self._render_current(select_index=row_idx)
            self.push_screen(InputModal(f"修改豁免项 {k}", json.dumps(ex[k], ensure_ascii=False) if isinstance(ex[k], (dict, list)) else str(ex[k]), "支持 YAML／JSON", validator=val_ex), done)

    def _edit_ladder_item(self, fn: str, path: str, item_idx: int, row_idx: int) -> None:
        lad = [list(x) for x in (self._get(fn, path) or [])]
        cur = lad[item_idx]
        def val_pair(r1: str, r2: str) -> list[int]:
            px, q = int(r1.strip()), int(r2.strip())
            if px <= 0 or not (1 <= q <= 100):
                raise ValueError("长边须大于 0，质量须在 1 到 100 之间。")
            return [px, q]
        def done(res: tuple[bool, Any] | None) -> None:
            if res and res[0]:
                lad[item_idx] = res[1]
                self._set_raw(fn, path, lad)
                self._render_current(select_index=row_idx)
        self.push_screen(PairInputModal(f"编辑档位 {item_idx + 1}", "最大长边（像素）", str(cur[0]), "JPEG 质量（1-100）", str(cur[1]), val_pair), done)

    def _edit_rule_item(self, item_idx: int, row_idx: int) -> None:
        rules = list(self._get("approval_policy.yaml", "custom_rules") or [])
        def val_r(raw: str) -> Any:
            p = yaml.safe_load(raw)
            if not isinstance(p, dict):
                raise ValueError("规则须为映射对象（例如 {tool: run_command, action: ask}）。")
            return p
        def done(res: tuple[bool, Any] | None) -> None:
            if res and res[0]:
                rules[item_idx] = res[1]
                self._set_raw("approval_policy.yaml", "custom_rules", rules)
                self._render_current(select_index=row_idx)
        self.push_screen(InputModal(f"编辑规则 {item_idx + 1}", json.dumps(rules[item_idx], ensure_ascii=False), "支持 YAML／JSON 映射对象", validator=val_r), done)

    def _run_action(self, act: Any) -> None:
        if isinstance(act, tuple):
            op = act[0]
            if op == "list_add":
                _, fn, path = act
                is_id = (fn, path) in _ID_LIST_KEYS
                validator = _normalize_bare_id if is_id else (lambda r: r.strip() or (_ for _ in ()).throw(ValueError("不能为空。")))
                hint = "直接输入账号／群号 ID（例如 10001）" if is_id else "输入文本内容"
                def done(res: tuple[bool, Any] | None) -> None:
                    if res and res[0]:
                        lst = list(self._get(fn, path) or [])
                        if res[1] not in lst:
                            lst.append(res[1])
                        self._set_raw(fn, path, lst)
                        self._render_current()
                self.push_screen(InputModal(f"添加{_cn(fn, path)}", "", hint, validator=validator), done)
            elif op == "list_empty":
                self._set_raw(act[1], act[2], [])
                self._render_current()
            elif op == "list_unset":
                self._set_raw(act[1], act[2], None)
                self._render_current()
            elif op == "env_add":
                def val_kv(k: str, v: str) -> tuple[str, str]:
                    kk = k.strip()
                    if not kk or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", kk):
                        raise ValueError("变量名仅支持字母、数字和下划线，且不能以数字开头。")
                    return kk, v
                def done(res: tuple[bool, Any] | None) -> None:
                    if res and res[0]:
                        ed = dict(self._get(".env", "AGENT_ACP_ENV") or {})
                        ed[res[1][0]] = res[1][1]
                        self._set_raw(".env", "AGENT_ACP_ENV", ed)
                        self._render_current()
                self.push_screen(PairInputModal("添加环境变量", "变量名", "", "变量值", "", val_kv), done)
            elif op == "lad_add":
                _, fn, path = act
                def val_pair(r1: str, r2: str) -> list[int]:
                    px, q = int(r1.strip()), int(r2.strip())
                    if px <= 0 or not (1 <= q <= 100):
                        raise ValueError("长边须大于 0，质量须在 1 到 100 之间。")
                    return [px, q]
                def done(res: tuple[bool, Any] | None) -> None:
                    if res and res[0]:
                        lad = [list(x) for x in (self._get(fn, path) or [])]
                        lad.append(res[1])
                        self._set_raw(fn, path, lad)
                        self._render_current()
                self.push_screen(PairInputModal("添加压缩档位", "最大长边（像素）", "1024", "JPEG 质量（1-100）", "75", val_pair), done)
            elif op == "rule_add":
                def val_r(raw: str) -> dict:
                    p = yaml.safe_load(raw)
                    if not isinstance(p, dict):
                        raise ValueError("规则须为映射对象（例如 {tool: run_command, action: ask}）。")
                    return p
                def done(res: tuple[bool, Any] | None) -> None:
                    if res and res[0]:
                        rules = list(self._get("approval_policy.yaml", "custom_rules") or [])
                        rules.append(res[1])
                        self._set_raw("approval_policy.yaml", "custom_rules", rules)
                        self._render_current()
                self.push_screen(InputModal("添加自定义审批规则", "", "输入单条 YAML／JSON 映射对象", validator=val_r), done)
            elif op == "ex_add":
                def val_kv(k: str, v: str) -> tuple[str, Any]:
                    kk = k.strip()
                    if not kk:
                        raise ValueError("键不能为空。")
                    return kk, (yaml.safe_load(v) if v.strip() else "")
                def done(res: tuple[bool, Any] | None) -> None:
                    if res and res[0]:
                        ex = dict(self._get("media_config.yaml", "exemptions") or {})
                        ex[res[1][0]] = res[1][1]
                        self._set_raw("media_config.yaml", "exemptions", ex)
                        self._render_current()
                self.push_screen(PairInputModal("添加媒体豁免项", "目标键", "", "规则值（YAML／JSON）", "", val_kv), done)
            return

        if act == "switch_instance":
            if self._dirty:
                def on_switch_dirty(choice: str | None) -> None:
                    if choice == "save":
                        if self._do_save():
                            self._open_instance_selector()
                    elif choice == "discard":
                        self._open_instance_selector()
                self.push_screen(
                    MessageModal(
                        "切换实例确认",
                        f"当前有 {len(self._modified_files)} 个文件存在未保存修改，切换实例前如何处理？",
                        choices=[("先保存再切换", "save"), ("放弃修改并切换", "discard"), ("取消", "cancel")],
                    ),
                    on_switch_dirty,
                )
            else:
                self._open_instance_selector()
        elif act == "save":
            self.action_save_all()
        elif act == "save_exit":
            if self._do_save():
                self._finish_exit(draft=self._saved_snapshot, allow_cancel=False)
        elif act == "discard_exit":
            if not self._dirty:
                self._finish_exit(draft=self._saved_snapshot, allow_cancel=True)
                return
            def on_discard(choice: str | None) -> None:
                if choice == "discard":
                    self._finish_exit(draft=self._saved_snapshot, allow_cancel=False)
            self.push_screen(
                MessageModal(
                    "确认放弃并退出",
                    f"当前有 {len(self._modified_files)} 个文件存在未保存修改，确定放弃并退出？",
                    choices=[("放弃并退出", "discard"), ("取消", "cancel")],
                ),
                on_discard,
            )
        elif act == "patch_pyproj":
            pyproj = self.project_dir / "pyproject.toml"
            if not pyproj.is_file():
                self.push_screen(MessageModal("提示", f"未找到 {pyproj}。"))
                return
            new_t, changed = patch_pyproject_toml(pyproj.read_text(encoding="utf-8"))
            if not changed:
                self.push_screen(MessageModal("提示", f"已正确登记 {PLUGIN_MODULE_NAME}，无需修改。"))
                return
            if self.dry_run:
                self.push_screen(MessageModal("演练模式", "校验通过，将更新 pyproject.toml（未写盘）。"))
                return
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_and_write_atomic(pyproj, new_t, timestamp=ts)
            self._render_current()
            self._set_status(f"已登记 pyproject.toml (.bak.{ts})")
        elif act == "predownload":
            env = self._draft[".env"]
            ep_raw = str(env.get("AGENT_MEMORY_HF_ENDPOINT") or "").strip()
            try:
                ep = _normalize_hf_endpoint_input(ep_raw) if ep_raw else ""
            except ValueError as exc:
                self.push_screen(MessageModal("下载源无效", str(exc), is_error=True))
                return
            model = str(env.get("AGENT_MEMORY_EMBEDDING_MODEL") or "").strip() or _DEFAULT_EMBEDDING_MODEL
            cache_raw = str(env.get("AGENT_MEMORY_EMBEDDING_CACHE_DIR") or "").strip()
            cache_dir = Path(cache_raw).expanduser() if cache_raw else default_cache_dir()
            with self.suspend():
                print("=== 嵌入模型预下载 ===")
                ok = _predownload_embedding_model(model_name=model, cache_dir=cache_dir, endpoint=ep, output_fn=print)
                try:
                    input("\n按回车键返回配置工具...")
                except (EOFError, KeyboardInterrupt):
                    pass
            if ok:
                self._set_status("嵌入模型已就绪")

    # ---- 快捷键 ----

    def action_prev_tab(self) -> None:
        if not self._stack:
            self._tab_idx = (self._tab_idx - 1) % len(_MAIN_TABS)
            self._render_current()

    def action_next_tab(self) -> None:
        if not self._stack:
            self._tab_idx = (self._tab_idx + 1) % len(_MAIN_TABS)
            self._render_current()

    def action_check_scroll_line(self, delta: int) -> None:
        if not self._stack and _MAIN_TABS[self._tab_idx][0] == "check":
            log = self.query_one("#check-log", RichLog)
            if delta < 0:
                log.scroll_up(animate=False)
            else:
                log.scroll_down(animate=False)

    def action_check_scroll_page(self, delta: int) -> None:
        if not self._stack and _MAIN_TABS[self._tab_idx][0] == "check":
            log = self.query_one("#check-log", RichLog)
            if delta < 0:
                log.scroll_page_up(animate=False)
            else:
                log.scroll_page_down(animate=False)

    def action_goto_check(self) -> None:
        self._stack.clear()
        self._tab_idx = next(i for i, (tid, _) in enumerate(_MAIN_TABS) if tid == "check")
        self._render_current()

    def action_cycle_val(self, step: int) -> None:
        lv = self.query_one("#menu-list", ListView)
        if not lv.display or lv.index is None or not (0 <= lv.index < len(self._entries)):
            return
        idx = lv.index
        e = self._entries[idx]
        if e.kind == "custom" and e.payload in ("q_exempt", "agent_scope"):
            self._edit_custom(e.payload, idx)
            return
        if e.kind != "field":
            return
        fn, path = e.payload
        ftype = _FIELD_META[(fn, path)]["type"]
        if ftype == "bool":
            self._apply_field_update(fn, path, not bool(self._get(fn, path)))
            self._render_current(select_index=idx)
        elif (fn, path) in _ENUM_OPTIONS:
            vals = [v for _, v in _ENUM_OPTIONS[(fn, path)]]
            cur = str(self._get(fn, path) or "")
            pos = vals.index(cur) if cur in vals else 0
            self._apply_field_update(fn, path, vals[(pos + step) % len(vals)])
            self._render_current(select_index=idx)

    def action_delete_item(self) -> None:
        lv = self.query_one("#menu-list", ListView)
        if not lv.display or lv.index is None or not (0 <= lv.index < len(self._entries)):
            return
        idx = lv.index
        e = self._entries[idx]
        if self._memory_ctl.handle_delete(e, idx):
            return
        if e.kind == "list_item":
            fn, path, ii = e.payload
            lst = list(self._get(fn, path) or [])
            lst.pop(ii)
            self._set_raw(fn, path, lst)
            self._render_current(select_index=idx)
        elif e.kind == "dict_item":
            p = e.payload
            if p[0] == "env_kv":
                ed = dict(self._get(".env", "AGENT_ACP_ENV") or {})
                ed.pop(p[1], None)
                self._set_raw(".env", "AGENT_ACP_ENV", ed)
            elif p[0] == "ex_kv":
                ex = dict(self._get("media_config.yaml", "exemptions") or {})
                ex.pop(p[1], None)
                self._set_raw("media_config.yaml", "exemptions", ex)
            self._render_current(select_index=idx)
        elif e.kind == "ladder_item":
            fn, path, ii = e.payload
            lad = [list(x) for x in (self._get(fn, path) or [])]
            lad.pop(ii)
            self._set_raw(fn, path, lad)
            self._render_current(select_index=idx)
        elif e.kind == "rule_item":
            rules = list(self._get("approval_policy.yaml", "custom_rules") or [])
            rules.pop(e.payload[0])
            self._set_raw("approval_policy.yaml", "custom_rules", rules)
            self._render_current(select_index=idx)

    def action_go_back(self) -> None:
        if self._stack:
            _, _, saved = self._stack.pop()
            self._render_current(select_index=saved)
            return
        self.action_request_quit()

    @staticmethod
    def _read_from_snapshot(snapshot: dict[str, dict[str, Any]], fn: str, path: str) -> Any:
        doc = snapshot.get(fn, {})
        if "." in path and fn != ".env":
            g, s = path.split(".", 1)
            sub = doc.get(g)
            return sub.get(s) if isinstance(sub, dict) else None
        return doc.get(path)

    def _changed_restart_keys(self, draft: dict[str, dict[str, Any]]) -> list[tuple[str, str]]:
        """比对本次会话基线与目标快照，返回发生净变更且需重启 NB 才生效的配置键。"""
        changed: list[tuple[str, str]] = []
        for fn, path in RESTART_REQUIRED_ORDER:
            if (fn, path) not in RESTART_REQUIRED_KEYS:
                continue
            old_val = self._read_from_snapshot(self._baseline, fn, path)
            new_val = self._read_from_snapshot(draft, fn, path)
            if old_val != new_val:
                changed.append((fn, path))
        return changed

    @staticmethod
    def _format_restart_notice(keys: list[tuple[str, str]]) -> str:
        lines = ["配置已保存，以下设置需要重启 NoneBot 才会生效："]
        shown = keys[:_MAX_RESTART_NOTICE_ITEMS]
        for fn, path in shown:
            lines.append(f"  • {_cn(fn, path)}（{fn}: {path}）")
        if len(keys) > len(shown):
            lines.append(f"  ……等共 {len(keys)} 项")
        return "\n".join(lines)

    def _finish_exit(self, *, draft: dict[str, dict[str, Any]], allow_cancel: bool = False) -> None:
        if self.dry_run:
            self.exit(0)
            return
        restart_keys = self._changed_restart_keys(draft)
        if not restart_keys:
            self.exit(0)
            return
        notice = self._format_restart_notice(restart_keys)
        self.exit_restart_notice = notice
        choices = [("知道了，退出", "exit")]
        if allow_cancel:
            choices.append(("返回配置", "cancel"))

        def on_notice_done(choice: str | None) -> None:
            if allow_cancel and choice == "cancel":
                self.exit_restart_notice = ""
                return
            self.exit(0)

        self.push_screen(
            MessageModal("需要重启 NoneBot 生效", notice, choices=choices),
            on_notice_done,
        )

    def action_request_quit(self) -> None:
        if not self._dirty:
            self._finish_exit(draft=self._saved_snapshot, allow_cancel=True)
            return
        def on_exit(choice: str | None) -> None:
            if choice == "save":
                if self._do_save():
                    self._finish_exit(draft=self._saved_snapshot, allow_cancel=False)
            elif choice == "discard":
                self._finish_exit(draft=self._saved_snapshot, allow_cancel=False)
        self.push_screen(
            MessageModal(
                "确认退出",
                f"当前有 {len(self._modified_files)} 个文件存在未保存修改：",
                choices=[("保存并退出", "save"), ("放弃并退出", "discard"), ("取消", "cancel")],
            ),
            on_exit,
        )

    def _do_save(self) -> bool:
        env = self._draft[".env"]
        chat = self._draft["chat_config.yaml"]
        users = self._draft["user_lists.yaml"]

        if ".env" in self._modified_files or not self.env_path.is_file():
            scope_val = valid_scope(str(env.get("AGENT_SCOPE") or DEFAULT_SCOPE))
            if scope_val is None:
                self.push_screen(MessageModal("保存失败", "平台作用域（AGENT_SCOPE）仅允许字母、数字、下划线或横线。", is_error=True))
                return False
            env["AGENT_SCOPE"] = scope_val
            backend = str(env.get("AGENT_ACP_BACKEND") or "").strip()
            if backend not in ("standard", "standard_stdio", "agy_stdio"):
                self.push_screen(MessageModal("保存失败", "请先选择 ACP 后端类型。", is_error=True))
                return False
            if backend == "standard":
                url = str(env.get("AGENT_ACP_URL") or "").strip()
                if not (url.lower().startswith(("ws://", "wss://")) and len(url) > 6):
                    self.push_screen(MessageModal("保存失败", "standard 模式必须填写 ws:// 或 wss:// 地址。", is_error=True))
                    return False
                env["AGENT_ACP_ARGV"] = []
            else:
                argv = env.get("AGENT_ACP_ARGV")
                if not isinstance(argv, list) or not argv or not Path(str(argv[0])).expanduser().is_absolute():
                    self.push_screen(MessageModal("保存失败", f"{backend} 模式必须填写绝对路径启动命令。", is_error=True))
                    return False
                env["AGENT_ACP_URL"] = ""
                env["AGENT_ACP_BEARER"] = ""
            cwd = str(env.get("AGENT_ACP_CWD") or "").strip()
            if not cwd or not Path(cwd).expanduser().is_absolute():
                self.push_screen(MessageModal("保存失败", "Agent 工作目录（AGENT_ACP_CWD）必须为绝对路径。", is_error=True))
                return False
            if bool(env.get("AGENT_MCP_ENABLED")) and int(env.get("AGENT_MCP_PORT") or 0) < 1024:
                self.push_screen(MessageModal("保存失败", "MCP 监听端口不能小于 1024。", is_error=True))
                return False
            ep_raw = str(env.get("AGENT_MEMORY_HF_ENDPOINT") or "").strip()
            if ep_raw:
                try:
                    env["AGENT_MEMORY_HF_ENDPOINT"] = _normalize_hf_endpoint_input(ep_raw)
                except ValueError as exc:
                    self.push_screen(MessageModal("保存失败", f"嵌入模型下载源无效：{exc}", is_error=True))
                    return False

        masters = users.get("master_users")
        if isinstance(masters, list) and len(masters) > 1:
            self.push_screen(MessageModal("保存失败", "主人账号（master_users）仅限 1 个，请删去多余项。", is_error=True))
            return False
        if bool(chat.get("gemini_strict_mode")) and (not isinstance(masters, list) or len(masters) == 0):
            self.push_screen(MessageModal("保存失败", "已开启主人独占模式，必须配置 1 个主人账号。", is_error=True))
            return False

        # allowlist 自动带入管理员，避免新手锁死自己
        auto_note = ""
        if str(chat.get("private_trigger")) == "allowlist" and not users.get("allow_users") and users.get("admin_users"):
            users["allow_users"] = list(users["admin_users"])
            self._modified_files.add("user_lists.yaml")
            auto_note = "（已自动将管理员加入私聊白名单）"

        if self.custom_dir is not None and (".env" in self._modified_files or not self.env_path.is_file()):
            env["AGENT_PLUGIN_CUSTOM_DIR"] = str(self.cfg_dir)

        if self.dry_run:
            self._modified_files.clear()
            self._set_status("演练校验通过，未写盘")
            return True

        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        saved: list[str] = []
        if ".env" in self._modified_files or not self.env_path.is_file():
            old_env = self.env_path.read_text(encoding="utf-8") if self.env_path.is_file() else ""
            backup_and_write_atomic(self.env_path, merge_env_text(old_env, env), timestamp=ts, restrict_mode=True)
            saved.append(".env")
        for fn in YAML_SPECS:
            target = self.cfg_dir / fn
            if fn in self._modified_files:
                backup_and_write_atomic(target, _merge_yaml_with_overrides(target, fn, self._draft[fn]), timestamp=ts)
                saved.append(fn)

        self._saved_snapshot = copy.deepcopy(self._draft)
        self._modified_files.clear()
        self._render_current()
        if saved:
            self._set_status(f"已保存 {len(saved)} 个文件{auto_note}")
        else:
            self._set_status("无待保存更改")
        return True

    def action_save_all(self) -> None:
        self._do_save()


def run_tui(
    project_dir: Path,
    custom_dir: Path | None = None,
    *,
    dry_run: bool = False,
    initial_tab: str | None = None,
    explicit_project_dir: bool = True,
) -> int:
    app = SetupTuiApp(
        project_dir,
        custom_dir,
        dry_run=dry_run,
        initial_tab=initial_tab,
        explicit_project_dir=explicit_project_dir,
    )
    result = app.run()
    if app.exit_restart_notice:
        print("\n" + app.exit_restart_notice)
    return int(result) if isinstance(result, int) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nb-acp-tui", description="nonebot-plugin-acp 全屏配置工具。")
    parser.add_argument("--project-dir", type=Path, default=None)
    parser.add_argument("--custom-dir", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    explicit = args.project_dir is not None
    proj = (args.project_dir or Path(".")).expanduser().resolve()
    return run_tui(proj, args.custom_dir, dry_run=args.dry_run, explicit_project_dir=explicit)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
