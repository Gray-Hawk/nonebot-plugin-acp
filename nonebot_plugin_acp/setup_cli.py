"""交互式配置实用程序与只读体检工具（``nb-acp``）。

纯标准库 + PyYAML 实现，不导入 NoneBot 运行时，直接复用
``core.config_templates`` 作为配置键与注释的单一真源。
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile
from typing import Any, Callable, Mapping

import yaml

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

from .core.config_templates import ENV_SPEC, YAML_SPECS, _Group, _Key, render_yaml

PLUGIN_DIST_NAME = "nonebot-plugin-acp"
PLUGIN_MODULE_NAME = "nonebot_plugin_acp"
LEGACY_DIST_NAME = "nonebot-plugin-harness-acp"
LEGACY_MODULE_NAME = "nonebot_plugin_harness_acp"

_ENV_TYPE_MAP = {name: type_ for name, _default, type_, _comment in ENV_SPEC}
_ENV_LINE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_MCP_BUNDLE_OPTIONS = ("vision_utils", "web_read", "anime_media")
_VALID_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


# --------------------------------------------------------------------------- #
# 路径与基础读写工具（零 NoneBot 依赖）
# --------------------------------------------------------------------------- #


def default_data_dir() -> Path:
    """按 XDG 规范推导 localstore 默认插件数据目录。"""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "nonebot2" / PLUGIN_MODULE_NAME


def parse_env_file(path: Path) -> dict[str, str]:
    """轻量解析 .env 中的明文键值对，不执行 shell 展开。"""
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        m = _ENV_LINE_RE.match(raw_line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        out[key] = val
    return out


def format_env_value(key: str, value: object) -> str:
    """将配置值格式化为 .env 行右侧字符串，口径与 config_templates 一致。"""
    type_ = _ENV_TYPE_MAP.get(key, "str")
    if type_ == "bool":
        return "true" if bool(value) else "false"
    if type_ == "int":
        return str(int(value))  # type: ignore[arg-type]
    if type_ == "list":
        return "'" + json.dumps(list(value), ensure_ascii=False) + "'"  # type: ignore[arg-type]
    if type_ == "dict":
        return "'" + json.dumps(dict(value), ensure_ascii=False) + "'"  # type: ignore[arg-type]
    text = str(value)
    if any(ch in text for ch in (" ", "#", "\t")) and not (text.startswith('"') and text.endswith('"')):
        return json.dumps(text, ensure_ascii=False)
    return text


def merge_env_text(existing: str, updates: Mapping[str, object]) -> str:
    """按 key 合并更新 .env 内容，原样保留用户的其他 NoneBot／协议端配置。"""
    lines = existing.splitlines() if existing else []
    rendered = {k: f"{k}={format_env_value(k, v)}" for k, v in updates.items()}
    seen: set[str] = set()
    out: list[str] = []

    for line in lines:
        m = _ENV_LINE_RE.match(line)
        if m and m.group(1) in rendered:
            key = m.group(1)
            if key not in seen:
                out.append(rendered[key])
                seen.add(key)
            continue
        out.append(line)

    missing = [rendered[k] for k in updates if k not in seen]
    if missing:
        if out and out[-1].strip():
            out.append("")
        if not any("nonebot-plugin-acp" in ln for ln in out):
            out.append("# ---- nonebot-plugin-acp ----")
        out.extend(missing)

    return "\n".join(out) + ("\n" if out else "")


def render_yaml_with_overrides(filename: str, overrides: Mapping[str, Any]) -> str:
    """基于 config_templates 单一真源渲染带完整注释的 YAML 文本。"""
    spec = YAML_SPECS[filename]
    values: dict[str, Any] = {}
    for node in spec:
        if isinstance(node, _Key):
            values[node.name] = overrides.get(node.name, node.default)
        elif isinstance(node, _Group):
            sub_override = overrides.get(node.name, {})
            if not isinstance(sub_override, Mapping):
                sub_override = {}
            values[node.name] = {c.name: sub_override.get(c.name, c.default) for c in node.children}
    return render_yaml(spec, values)


def backup_and_write_atomic(
    path: Path,
    content: str,
    *,
    timestamp: str,
    restrict_mode: bool = False,
) -> Path | None:
    """若文件已存在且内容有变化先做带时间戳备份，再原子落盘。返回备份路径（如有）。"""
    backup_path: Path | None = None
    if path.is_file():
        old_text = path.read_text(encoding="utf-8")
        if old_text == content:
            return None
        backup_path = path.with_name(f"{path.name}.bak.{timestamp}")
        shutil.copy2(path, backup_path)

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".nb-acp-tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if restrict_mode:
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return backup_path


# --------------------------------------------------------------------------- #
# pyproject.toml 插件注册检查与补齐
# --------------------------------------------------------------------------- #


def check_pyproject_registration(text: str) -> str:
    """检查 pyproject.toml 中插件登记状态：registered / legacy / missing / no_nonebot。"""
    if PLUGIN_MODULE_NAME in text:
        return "registered"
    if LEGACY_MODULE_NAME in text or LEGACY_DIST_NAME in text:
        return "legacy"
    if "[tool.nonebot" in text:
        return "missing"
    return "no_nonebot"


def patch_pyproject_toml(text: str) -> tuple[str, bool]:
    """为 pyproject.toml 补齐或迁移插件登记，返回 (新文本, 是否发生变更)。"""
    status = check_pyproject_registration(text)
    if status == "registered":
        return text, False

    if status == "legacy":
        updated = text.replace(LEGACY_DIST_NAME, PLUGIN_DIST_NAME).replace(
            LEGACY_MODULE_NAME, PLUGIN_MODULE_NAME
        )
        _verify_toml(updated)
        return updated, updated != text

    lines = text.splitlines()
    # 情况 1：存在 [tool.nonebot.plugins] 表（NoneBot 2.4+ 常见格式）
    section_idx = next(
        (i for i, ln in enumerate(lines) if ln.strip() == "[tool.nonebot.plugins]"),
        None,
    )
    if section_idx is not None:
        insert_at = len(lines)
        for i in range(section_idx + 1, len(lines)):
            stripped = lines[i].strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                insert_at = i
                break
        while insert_at > section_idx + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        lines.insert(insert_at, f'{PLUGIN_DIST_NAME} = ["{PLUGIN_MODULE_NAME}"]')
        updated = "\n".join(lines) + "\n"
        _verify_toml(updated)
        return updated, True

    # 情况 2：存在 [tool.nonebot] 节且有单行 plugins = [...]
    nb_idx = next((i for i, ln in enumerate(lines) if ln.strip() == "[tool.nonebot]"), None)
    if nb_idx is not None:
        end_idx = len(lines)
        for i in range(nb_idx + 1, len(lines)):
            stripped = lines[i].strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                end_idx = i
                break
        for i in range(nb_idx + 1, end_idx):
            m = re.match(r"^(\s*plugins\s*=\s*\[)(.*)(\]\s*)$", lines[i])
            if m:
                inner = m.group(2).strip()
                new_inner = f'{inner}, "{PLUGIN_MODULE_NAME}"' if inner else f'"{PLUGIN_MODULE_NAME}"'
                lines[i] = f"{m.group(1)}{new_inner}{m.group(3)}"
                updated = "\n".join(lines) + "\n"
                _verify_toml(updated)
                return updated, True

    # 情况 3：追加独立的 [tool.nonebot.plugins] 表
    if lines and lines[-1].strip():
        lines.append("")
    lines.extend([
        "[tool.nonebot.plugins]",
        f'{PLUGIN_DIST_NAME} = ["{PLUGIN_MODULE_NAME}"]',
    ])
    updated = "\n".join(lines) + "\n"
    _verify_toml(updated)
    return updated, True


def _verify_toml(text: str) -> None:
    if tomllib is not None:
        tomllib.loads(text)


# --------------------------------------------------------------------------- #
# 只读体检（nb-acp check / --check）
# --------------------------------------------------------------------------- #


def resolve_config_dir(project_dir: Path, custom_dir: Path | None) -> Path:
    if custom_dir is not None:
        return custom_dir.expanduser()
    env_vals = parse_env_file(project_dir / ".env")
    env_custom = env_vals.get("AGENT_PLUGIN_CUSTOM_DIR", "").strip()
    if env_custom:
        return Path(env_custom).expanduser()
    return default_data_dir()


def run_check(
    project_dir: Path,
    custom_dir: Path | None = None,
    *,
    output_fn: Callable[[str], None] = print,
) -> int:
    """只读检查项目 .env、pyproject.toml 与 YAML 配置一致性。"""
    issues: list[str] = []
    warnings: list[str] = []

    env_path = project_dir / ".env"
    env_vals = parse_env_file(env_path)
    cfg_dir = resolve_config_dir(project_dir, custom_dir)

    output_fn(f"[nb-acp check] 项目目录：{project_dir}")
    output_fn(f"[nb-acp check] YAML 配置目录：{cfg_dir}")

    # 1. .env 核查
    if not env_path.is_file():
        issues.append(f"缺少 .env 文件：{env_path}")
    else:
        backend = env_vals.get("AGENT_ACP_BACKEND", "").strip()
        if backend not in ("standard", "standard_stdio", "agy_stdio"):
            issues.append(f"AGENT_ACP_BACKEND 未设置或非法（当前={backend!r}，可选 standard / standard_stdio / agy_stdio）")
        elif backend == "standard":
            url = env_vals.get("AGENT_ACP_URL", "").strip()
            if not url:
                issues.append("AGENT_ACP_BACKEND=standard 时必须填写 AGENT_ACP_URL")
        else:
            raw_argv = env_vals.get("AGENT_ACP_ARGV", "").strip()
            try:
                parsed_argv = json.loads(raw_argv) if raw_argv else []
            except json.JSONDecodeError:
                parsed_argv = None
            if not isinstance(parsed_argv, list) or not parsed_argv or not all(isinstance(x, str) for x in parsed_argv):
                issues.append(f"{backend} 模式下 AGENT_ACP_ARGV 必须是非空 JSON 字符串数组")
            if env_vals.get("AGENT_ACP_BEARER", "").strip():
                issues.append(f"{backend} 模式下 AGENT_ACP_BEARER 必须留空")
            if backend == "agy_stdio" and env_vals.get("AGENT_ACP_URL", "").strip():
                issues.append("agy_stdio 模式下 AGENT_ACP_URL 必须留空")

        cwd_val = env_vals.get("AGENT_ACP_CWD", "").strip()
        if not cwd_val or not Path(cwd_val).is_absolute():
            issues.append(f"AGENT_ACP_CWD 应为绝对路径（当前={cwd_val!r}）")

    # 2. pyproject.toml 插件登记核查
    pyproj_path = project_dir / "pyproject.toml"
    if not pyproj_path.is_file():
        warnings.append(f"未找到 {pyproj_path}，请确认 NoneBot 启动配置中已加载 {PLUGIN_MODULE_NAME}")
    else:
        status = check_pyproject_registration(pyproj_path.read_text(encoding="utf-8"))
        if status == "legacy":
            issues.append(f"{pyproj_path} 仍登记着旧插件名 {LEGACY_MODULE_NAME}，需切换为 {PLUGIN_MODULE_NAME}")
        elif status != "registered":
            issues.append(f"{pyproj_path} 未登记插件 {PLUGIN_MODULE_NAME}，nb run 不会自动加载本插件")

    # 3. YAML 配置核查
    chat_doc = _load_yaml_checked(cfg_dir / "chat_config.yaml", issues)
    users_doc = _load_yaml_checked(cfg_dir / "user_lists.yaml", issues)
    _load_yaml_checked(cfg_dir / "mcp_tools.yaml", issues)

    if isinstance(chat_doc, dict):
        strict = bool(chat_doc.get("gemini_strict_mode", False))
        masters = users_doc.get("master_users") if isinstance(users_doc, dict) else None
        if strict and (not isinstance(masters, list) or len(masters) == 0):
            issues.append(
                "chat_config.yaml 开启了 gemini_strict_mode=true，但 user_lists.yaml 未显式配置非空 master_users（启动后会静默拒绝全部用户）"
            )
        proactive = int(chat_doc.get("proactive_interval_sec", 0) or 0)
        keepalive = int(chat_doc.get("session_cache_keepalive_sec", 0) or 0)
        if env_vals.get("AGENT_ACP_BACKEND", "").strip() == "agy_stdio" and (proactive > 0 or keepalive > 0):
            warnings.append(
                "当前使用 agy_stdio 且开启了定时巡查或缓存保活；个人订阅账号建议保持 proactive_interval_sec=0 与 session_cache_keepalive_sec=0"
            )
        _check_idle_reset_exempt(chat_doc.get("session_idle_reset_exempt"), warnings)

    if isinstance(users_doc, dict):
        _check_user_lists_composites(users_doc, warnings)

    if warnings:
        for w in warnings:
            output_fn(f"[WARN] {w}")
    if issues:
        for item in issues:
            output_fn(f"[FAIL] {item}")
        output_fn(f"检查未通过：共 {len(issues)} 项问题，{len(warnings)} 项提醒。")
        return 1

    output_fn(f"[OK] 配置检查通过（{len(warnings)} 项提醒）。")
    return 0


def _load_yaml_checked(path: Path, issues: list[str]) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        issues.append(f"{path} YAML 语法错误：{exc}")
        return None
    if doc is not None and not isinstance(doc, dict):
        issues.append(f"{path} 顶层必须是键值映射")
        return None
    return doc or {}


def _check_composite_items(field_label: str, raw: Any, warnings: list[str]) -> None:
    if raw is None:
        return
    if not isinstance(raw, list):
        warnings.append(f"{field_label} 应为列表，当前为 {type(raw).__name__}（将被忽略）")
        return
    from .core.user_lists import valid_composite

    for item in raw:
        if valid_composite(item) is None:
            warnings.append(f"{field_label} 包含非复合 ID 条目 {item!r}（须为 <域>:<ID>，如 qqtpc:10001；运行期将被跳过）")


def _check_user_lists_composites(users_doc: dict[str, Any], warnings: list[str]) -> None:
    for key in ("known_bots", "private_allow", "allow_users", "allow_groups", "admin_users", "master_users"):
        _check_composite_items(f"user_lists.yaml.{key}", users_doc.get(key), warnings)
    bl = users_doc.get("blacklist")
    if bl is None:
        return
    if not isinstance(bl, dict):
        warnings.append(f"user_lists.yaml.blacklist 应为映射，当前为 {type(bl).__name__}（将被忽略）")
        return
    from .core.user_lists import valid_composite

    for gk, gv in bl.items():
        if valid_composite(gk) is None:
            warnings.append(
                f"user_lists.yaml.blacklist 群键 {gk!r} 非复合 ID（须为 <域>:<群号>，如 \"qqtpc:10001\"；运行期将被跳过）"
            )
            continue
        _check_composite_items(f"user_lists.yaml.blacklist[{gk}]", gv, warnings)


def _check_idle_reset_exempt(raw: Any, warnings: list[str]) -> None:
    if raw is None:
        return
    if not isinstance(raw, dict):
        warnings.append(
            "chat_config.yaml.session_idle_reset_exempt 须为 {private: [...], group: [...]} 映射，"
            "旧列表格式已失效（运行期将被忽略，请迁移为分键复合 ID）"
        )
        return
    for extra in raw:
        if extra not in ("private", "group"):
            warnings.append(f"chat_config.yaml.session_idle_reset_exempt 包含未知子键 {extra!r}（将被忽略）")
    _check_composite_items("chat_config.yaml.session_idle_reset_exempt.private", raw.get("private"), warnings)
    _check_composite_items("chat_config.yaml.session_idle_reset_exempt.group", raw.get("group"), warnings)


# --------------------------------------------------------------------------- #
# 交互式配置向导（nb-acp / nb-acp setup）
# --------------------------------------------------------------------------- #


def _ask(
    prompt: str,
    default: str,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> str:
    suffix = f" [默认: {default}]" if default != "" else ""
    raw = input_fn(f"{prompt}{suffix}: ").strip()
    return raw if raw else default


def _ask_yes_no(
    prompt: str,
    default: bool,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        raw = input_fn(f"{prompt} ({hint}): ").strip().lower()
        if not raw:
            return default
        if raw in ("y", "yes", "1", "true", "是"):
            return True
        if raw in ("n", "no", "0", "false", "否"):
            return False
        output_fn("请输入 y 或 n。")


def _ask_int(
    prompt: str,
    default: int,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
    *,
    min_value: int = 0,
) -> int:
    while True:
        raw = _ask(prompt, str(default), input_fn, output_fn)
        try:
            val = int(raw)
        except ValueError:
            output_fn("请输入有效整数。")
            continue
        if val < min_value:
            output_fn(f"数值不能小于 {min_value}。")
            continue
        return val


def _split_ids(raw: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[,，\s]+", raw) if p.strip()]
    return [p for p in parts if _VALID_ID_RE.match(p)]


def _normalize_composite_list(adapter: str, raw_ids: list[str]) -> list[str]:
    out: list[str] = []
    for item in raw_ids:
        val = item if ":" in item else f"{adapter}:{item}"
        if val not in out:
            out.append(val)
    return out


def run_wizard(
    project_dir: Path,
    custom_dir: Path | None = None,
    *,
    dry_run: bool = False,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> int:
    """运行交互式配置向导并安全生成／更新配置文件。"""
    output_fn("=== nonebot-plugin-acp 交互式配置向导 ===")
    output_fn("直接回车采用方括号中的默认值；已有配置文件在修改前会自动生成备份。\n")

    env_path = project_dir / ".env"
    existing_env = parse_env_file(env_path)
    cfg_dir = resolve_config_dir(project_dir, custom_dir)

    # ---- 步骤 1：ACP 后端选择 ----
    output_fn("【步骤 1/5】选择 ACP 后端类型")
    output_fn("  1) standard_stdio — 本地标准 ACP v2／v1 子进程（如 DSH 及通用 ACP CLI）")
    output_fn("  2) agy_stdio      — 本地 Antigravity CLI（agy acp）独立适配器")
    output_fn("  3) standard       — ACP v2 WebSocket 服务（如 Hermes 网关）")

    backend_map = {"1": "standard_stdio", "2": "agy_stdio", "3": "standard"}
    default_choice = {"standard_stdio": "1", "agy_stdio": "2", "standard": "3"}.get(
        existing_env.get("AGENT_ACP_BACKEND", "").strip(), "1"
    )
    while True:
        choice = _ask("请选择后端编号 (1/2/3)", default_choice, input_fn, output_fn)
        if choice in backend_map:
            backend = backend_map[choice]
            break
        output_fn("请输入 1、2 或 3。")

    env_updates: dict[str, object] = {"AGENT_ACP_BACKEND": backend}

    if backend == "standard":
        url_default = existing_env.get("AGENT_ACP_URL", "ws://127.0.0.1:8080/acp") or "ws://127.0.0.1:8080/acp"
        url = _ask("ACP WebSocket URL（本机可用 ws://，远程请用 wss://）", url_default, input_fn, output_fn)
        bearer = _ask("ACP WebSocket Bearer 凭据（本机回环可留空）", existing_env.get("AGENT_ACP_BEARER", ""), input_fn, output_fn)
        env_updates["AGENT_ACP_URL"] = url
        env_updates["AGENT_ACP_BEARER"] = bearer
        env_updates["AGENT_ACP_ARGV"] = []
    elif backend == "agy_stdio":
        agy_bin = shutil.which("agy") or "/usr/local/bin/agy"
        bin_path = _ask("agy 可执行文件绝对路径", agy_bin, input_fn, output_fn)
        agent_name = _ask("自定义 --agent 名称（留空使用默认代理）", "", input_fn, output_fn)
        argv = [bin_path, "acp", "--process-per-session"]
        if agent_name:
            argv.extend(["--agent", agent_name])
        env_updates["AGENT_ACP_ARGV"] = argv
        env_updates["AGENT_ACP_URL"] = ""
        env_updates["AGENT_ACP_BEARER"] = ""
    else:
        cmd_raw = _ask(
            "ACP 子进程启动命令（以空格分隔，首项须为可执行文件绝对路径）",
            "/usr/local/bin/dsh --profile acp",
            input_fn,
            output_fn,
        )
        env_updates["AGENT_ACP_ARGV"] = shlex.split(cmd_raw)
        env_updates["AGENT_ACP_URL"] = ""
        env_updates["AGENT_ACP_BEARER"] = ""

    default_cwd = existing_env.get("AGENT_ACP_CWD", "") or str(project_dir.resolve())
    while True:
        cwd_input = _ask("Agent 工作目录绝对路径（AGENT_ACP_CWD）", default_cwd, input_fn, output_fn)
        cwd_path = Path(cwd_input).expanduser()
        if cwd_path.is_absolute():
            env_updates["AGENT_ACP_CWD"] = str(cwd_path)
            break
        output_fn("请填写绝对路径（以 / 开头）。")

    model_val = _ask(
        "主会话模型标识 AGENT_ACP_MODEL（留空跟随后端默认）",
        existing_env.get("AGENT_ACP_MODEL", ""),
        input_fn,
        output_fn,
    )
    env_updates["AGENT_ACP_MODEL"] = model_val

    # ---- 步骤 2：订阅与合规场景引导 ----
    output_fn("\n【步骤 2/5】使用场景与订阅条款提醒")
    is_sub_default = backend == "agy_stdio"
    using_subscription = _ask_yes_no("是否通过个人订阅制 CLI 账号接入（非按量 API）", is_sub_default, input_fn, output_fn)

    gemini_strict = False
    if using_subscription:
        output_fn(
            "  提示：部分个人订阅制 CLI 服务条款要求账号仅限本人独占使用，且不鼓励无人值守的周期性自动轮询。\n"
            "  建议：保持定时巡查（proactive_interval_sec）与缓存保活（session_cache_keepalive_sec）为 0；\n"
            "  若所用订阅明确要求仅限本人私聊独占，请开启下方 gemini_strict_mode 并务必填写 master_users。"
        )
        gemini_strict = _ask_yes_no("是否开启 gemini_strict_mode（仅响应 master_users 主人私聊，静默跳过全部群聊与他人）", False, input_fn, output_fn)

    # ---- 步骤 3：平台身份与触发策略 ----
    output_fn("\n【步骤 3/5】平台身份与消息触发")
    adapter_name = _ask(
        "身份域前缀（QQ 第三方客户端填 qqtpc，涵盖 OneBot v11/v12、Milky、icqq；官方 QQ 填 qq）",
        "qqtpc",
        input_fn,
        output_fn,
    ).lower()

    while True:
        master_raw = _ask("主人账号 ID（多个用逗号分隔，例如 10001）", "", input_fn, output_fn)
        master_bare = _split_ids(master_raw)
        if gemini_strict and not master_bare:
            output_fn("已开启 gemini_strict_mode，必须至少填写一个主人账号，否则所有消息都会被拒绝。")
            continue
        break

    admin_raw = _ask("额外管理员账号 ID（可留空，主人默认拥有管理员权限）", "", input_fn, output_fn)
    admin_bare = list(dict.fromkeys([*master_bare, *_split_ids(admin_raw)]))

    master_users = _normalize_composite_list(adapter_name, master_bare) if master_bare else None
    admin_users = _normalize_composite_list(adapter_name, admin_bare)

    private_trigger = "all"
    group_trigger = "keyword"
    keywords = ["/ai"]
    if not gemini_strict:
        private_only_allow = _ask_yes_no("私聊是否仅响应白名单用户（allowlist）", False, input_fn, output_fn)
        private_trigger = "allowlist" if private_only_allow else "all"
        at_only = _ask_yes_no("群聊是否仅在 @ 或引用回复时激活（关闭关键词激活）", False, input_fn, output_fn)
        group_trigger = "at" if at_only else "keyword"
        if group_trigger == "keyword":
            kw_raw = _ask("群聊激活关键词（多个用逗号分隔）", "/ai", input_fn, output_fn)
            parsed_kw = [k.strip() for k in re.split(r"[,，]+", kw_raw) if k.strip()]
            if parsed_kw:
                keywords = parsed_kw

    # ---- 步骤 4：闲置压缩、清理与巡查 ----
    output_fn("\n【步骤 4/5】闲置压缩与会话清理节奏（巡查与保活默认 0 关闭）")
    compress_sec = _ask_int("闲置自动单次压缩间隔（秒，默认 900 = 15 分钟，0 = 关闭）", 900, input_fn, output_fn)
    reset_sec = _ask_int("闲置自动清理换代间隔（秒，默认 7200 = 2 小时，0 = 关闭）", 7200, input_fn, output_fn)

    reset_exempt: dict[str, list[str]] = {"private": [], "group": []}
    if reset_sec > 0 and master_bare:
        if _ask_yes_no("是否将主人私聊加入清理豁免名单（避免长期私聊上下文被自动清空）", True, input_fn, output_fn):
            reset_exempt["private"] = _normalize_composite_list(adapter_name, master_bare)

    # ---- 步骤 5：反向 MCP、可选扩展工具与长期记忆 ----
    output_fn("\n【步骤 5/5】反向 MCP、可选扩展工具与长期记忆")
    mcp_enabled = _ask_yes_no("是否启用插件内嵌 MCP Server（供 Agent 反向拉消息／取图／发表情）", True, input_fn, output_fn)
    env_updates["AGENT_MCP_ENABLED"] = mcp_enabled
    if mcp_enabled:
        mcp_port = _ask_int("内嵌 MCP 监听端口（仅回环 127.0.0.1）", 8643, input_fn, output_fn, min_value=1)
        env_updates["AGENT_MCP_HOST"] = "127.0.0.1"
        env_updates["AGENT_MCP_PORT"] = mcp_port

    output_fn("  可选扩展 MCP 工具合集：vision_utils（看图放大与二维码）、web_read（网页抓取）、anime_media（图站与以图搜图）")
    bundle_raw = _ask("启用的扩展合集（逗号分隔，填 none 全部关闭）", "vision_utils", input_fn, output_fn)
    if bundle_raw.lower() in ("none", "off", "[]"):
        enabled_bundles: list[str] = []
    else:
        enabled_bundles = [b.strip() for b in re.split(r"[,，\s]+", bundle_raw) if b.strip()]

    mem_enabled = _ask_yes_no("是否启用可选长期向量记忆（需安装 [memory] 依赖）", False, input_fn, output_fn)
    env_updates["AGENT_MEMORY_ENABLED"] = mem_enabled
    if custom_dir is not None:
        env_updates["AGENT_PLUGIN_CUSTOM_DIR"] = str(cfg_dir)

    # ---- 生成目标文本 ----
    existing_env_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    new_env_text = merge_env_text(existing_env_text, env_updates)

    chat_overrides: dict[str, Any] = {
        "gemini_strict_mode": gemini_strict,
        "private_trigger": private_trigger,
        "group_trigger": group_trigger,
        "keywords": keywords,
        "session_auto_compress_sec": compress_sec,
        "session_idle_reset_sec": reset_sec,
        "session_idle_reset_exempt": reset_exempt,
        "session_cache_keepalive_sec": 0,
        "proactive_interval_sec": 0,
        "greet_on_join": False,
    }
    new_chat_yaml = render_yaml_with_overrides("chat_config.yaml", chat_overrides)

    user_overrides: dict[str, Any] = {
        "admin_users": admin_users,
        "master_users": master_users,
        "allow_users": list(admin_users) if private_trigger == "allowlist" else [],
    }
    new_users_yaml = render_yaml_with_overrides("user_lists.yaml", user_overrides)
    new_mcp_yaml = render_yaml_with_overrides("mcp_tools.yaml", {"enabled": enabled_bundles})

    # ---- pyproject.toml 登记检查 ----
    pyproj_path = project_dir / "pyproject.toml"
    update_pyproj = False
    new_pyproj_text = ""
    if pyproj_path.is_file():
        old_pyproj = pyproj_path.read_text(encoding="utf-8")
        reg_status = check_pyproject_registration(old_pyproj)
        if reg_status == "registered":
            output_fn(f"\n[pyproject.toml] 已正确登记 {PLUGIN_MODULE_NAME}，无需修改。")
        else:
            hint = "检测到旧插件名登记，建议迁移" if reg_status == "legacy" else f"未登记 {PLUGIN_MODULE_NAME}，nb run 不会自动加载"
            output_fn(f"\n[pyproject.toml] {hint}：{pyproj_path}")
            if _ask_yes_no(f"是否自动更新 {pyproj_path} 登记 {PLUGIN_MODULE_NAME}", True, input_fn, output_fn):
                new_pyproj_text, update_pyproj = patch_pyproject_toml(old_pyproj)
    else:
        output_fn(f"\n[提示] 当前目录未发现 {pyproj_path}；请记得在 NoneBot 项目的 pyproject.toml 中登记 {PLUGIN_MODULE_NAME}。")

    # ---- 变更摘要与确认 ----
    output_fn("\n=== 即将写入的配置摘要 ===")
    output_fn(f"  1) {env_path}（按键合并更新 {len(env_updates)} 个 AGENT_* 键）")
    output_fn(f"  2) {cfg_dir / 'chat_config.yaml'}（compress={compress_sec}s, reset={reset_sec}s, strict={gemini_strict}, proactive=0）")
    output_fn(f"  3) {cfg_dir / 'user_lists.yaml'}（admins={len(admin_users)}, masters={len(master_users or [])}）")
    output_fn(f"  4) {cfg_dir / 'mcp_tools.yaml'}（enabled={enabled_bundles}）")
    if update_pyproj:
        output_fn(f"  5) {pyproj_path}（登记插件 {PLUGIN_MODULE_NAME}）")

    if dry_run:
        output_fn("\n[DRY-RUN] 仅预览，未修改任何文件。")
        return 0

    if not _ask_yes_no("\n确认写入上述配置文件", True, input_fn, output_fn):
        output_fn("已取消写入，未修改任何文件。")
        return 0

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    written: list[tuple[Path, Path | None]] = [
        (env_path, backup_and_write_atomic(env_path, new_env_text, timestamp=ts, restrict_mode=True)),
        (cfg_dir / "chat_config.yaml", backup_and_write_atomic(cfg_dir / "chat_config.yaml", new_chat_yaml, timestamp=ts)),
        (cfg_dir / "user_lists.yaml", backup_and_write_atomic(cfg_dir / "user_lists.yaml", new_users_yaml, timestamp=ts)),
        (cfg_dir / "mcp_tools.yaml", backup_and_write_atomic(cfg_dir / "mcp_tools.yaml", new_mcp_yaml, timestamp=ts)),
    ]
    if update_pyproj:
        written.append((pyproj_path, backup_and_write_atomic(pyproj_path, new_pyproj_text, timestamp=ts)))

    output_fn("\n写入完成：")
    for target, bak in written:
        bak_note = f"（已备份原档至 {bak.name}）" if bak else ""
        output_fn(f"  - {target}{bak_note}")
    output_fn("\n下一步：运行 `nb-acp check` 复核配置，确认无误后重启 NoneBot 生效。")
    return 0


# --------------------------------------------------------------------------- #
# CLI 入口
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nb-acp",
        description="nonebot-plugin-acp 交互式配置向导与只读体检工具。",
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=("setup", "check"),
        default=None,
        help="子命令：setup（默认，启动交互向导）或 check（只读配置体检）。",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="等价于 `nb-acp check`，仅只读检查配置不写盘。",
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=Path("."),
        help="NoneBot 项目根目录（默认当前目录，用于读写 .env 与检查 pyproject.toml）。",
    )
    parser.add_argument(
        "--custom-dir",
        type=Path,
        default=None,
        help="显式指定 YAML 配置目录（缺省跟随 .env 的 AGENT_PLUGIN_CUSTOM_DIR 或 localstore 默认路径）。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="交互向导只预览变更摘要，不写入任何文件。",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    project_dir = args.project_dir.expanduser().resolve()
    if args.check or args.action == "check":
        return run_check(project_dir, args.custom_dir)
    return run_wizard(project_dir, args.custom_dir, dry_run=args.dry_run)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
