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
DEFAULT_SCOPE = "qqtpc"
_SCOPE_CHOICES: list[tuple[str, str]] = [
    ("qqtpc", "qqtpc — QQ 第三方客户端（OneBot v11／v12、Milky、icqq）"),
    ("qq", "qq — QQ 官方接口"),
    ("telegram", "telegram — Telegram"),
    ("discord", "discord — Discord"),
    ("custom", "自定义作用域…"),
]
_DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
_HF_MIRROR_ENDPOINT = "https://hf-mirror.com"


# --------------------------------------------------------------------------- #
# 路径与基础读写工具（零 NoneBot 依赖）
# --------------------------------------------------------------------------- #


def default_data_dir() -> Path:
    """按 XDG 规范推导 localstore 默认插件数据目录。"""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "nonebot2" / PLUGIN_MODULE_NAME


def default_cache_dir() -> Path:
    """按 XDG 规范推导嵌入模型默认缓存目录（与 memory/service.py 回退口径一致）。"""
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "nonebot2" / PLUGIN_MODULE_NAME / "fastembed"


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


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    """读取已有 YAML 的顶层映射；缺失或非法时返回空字典。"""
    if not path.is_file():
        return {}
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return dict(doc) if isinstance(doc, Mapping) else {}


def _merge_yaml_with_overrides(path: Path, filename: str, updates: Mapping[str, Any]) -> str:
    """读取已有 YAML 后合并 updates 并按模板重新渲染，保留未涉及的手写配置项。"""
    merged = _load_yaml_dict(path)
    for key, val in updates.items():
        if val is None:
            merged.pop(key, None)
        else:
            merged[key] = val
    return render_yaml_with_overrides(filename, merged)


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

        scope_val = env_vals.get("AGENT_SCOPE", "").strip()
        if scope_val:
            from .adapter_norm import valid_scope

            if valid_scope(scope_val) is None:
                issues.append(f"AGENT_SCOPE 格式无效（当前={scope_val!r}，仅允许字母、数字、下划线或横线）")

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
        _check_bare_id_items("chat_config.yaml.proactive_groups", chat_doc.get("proactive_groups"), warnings)

    if isinstance(users_doc, dict):
        _check_user_lists_ids(users_doc, warnings)
        masters_raw = users_doc.get("master_users")
        if isinstance(masters_raw, list):
            from .adapter_norm import valid_bare_id

            valid_masters: list[str] = []
            for item in masters_raw:
                bid = valid_bare_id(item)
                if bid and bid not in valid_masters:
                    valid_masters.append(bid)
            if len(valid_masters) > 1:
                warnings.append(
                    f"user_lists.yaml.master_users 仅支持单个主人账号，检测到 {len(valid_masters)} 条有效条目，"
                    f"运行期仅第一条 {valid_masters[0]!r} 生效，其余将被忽略"
                )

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


def _check_bare_id_items(field_label: str, raw: Any, warnings: list[str]) -> None:
    if raw is None:
        return
    if not isinstance(raw, list):
        warnings.append(f"{field_label} 应为列表，当前为 {type(raw).__name__}（将被忽略）")
        return
    from .adapter_norm import valid_bare_id

    for item in raw:
        if valid_bare_id(item) is None:
            if isinstance(item, str) and ":" in item:
                warnings.append(
                    f"{field_label} 包含带域前缀的条目 {item!r}（须为不含前缀的裸 ID，如 10001；作用域由 .env 的 AGENT_SCOPE 统一指定；运行期将被跳过）"
                )
            else:
                warnings.append(
                    f"{field_label} 包含非法 ID 条目 {item!r}（仅允许字母、数字、下划线或横线；运行期将被跳过）"
                )


def _check_user_lists_ids(users_doc: dict[str, Any], warnings: list[str]) -> None:
    for key in ("blacklist", "known_bots", "private_allow", "allow_users", "allow_groups", "admin_users", "master_users"):
        _check_bare_id_items(f"user_lists.yaml.{key}", users_doc.get(key), warnings)


def _check_idle_reset_exempt(raw: Any, warnings: list[str]) -> None:
    if raw is None:
        return
    if not isinstance(raw, dict):
        warnings.append(
            "chat_config.yaml.session_idle_reset_exempt 须为 {private: [...], group: [...]} 映射，"
            "旧列表格式已失效（运行期将被忽略，请迁移为分键裸 ID）"
        )
        return
    for extra in raw:
        if extra not in ("private", "group"):
            warnings.append(f"chat_config.yaml.session_idle_reset_exempt 包含未知子键 {extra!r}（将被忽略）")
    _check_bare_id_items("chat_config.yaml.session_idle_reset_exempt.private", raw.get("private"), warnings)
    _check_bare_id_items("chat_config.yaml.session_idle_reset_exempt.group", raw.get("group"), warnings)


# --------------------------------------------------------------------------- #
# 交互式配置向导（nb-acp / nb-acp setup / nb-acp init）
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
        if raw == "":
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


def _can_use_tui(
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
    use_tui: bool | None,
) -> bool:
    """仅在真实交互 TTY、未注入自定义 IO 且已安装 noneprompt 时启用轻量 TUI。"""
    if use_tui is False:
        return False
    if input_fn is not input or output_fn is not print:
        return False
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return False
    except Exception:
        return False
    import importlib.util  # noqa: PLC0415 - 避免顶层开销

    return importlib.util.find_spec("noneprompt") is not None


class _Prompter:
    """统一交互壳：优先使用 noneprompt 方向键选项，缺依赖或非 TTY 自动退回纯文本。"""

    def __init__(
        self,
        *,
        input_fn: Callable[[str], str] = input,
        output_fn: Callable[[str], None] = print,
        use_tui: bool | None = None,
    ) -> None:
        self.input_fn = input_fn
        self.output_fn = output_fn
        self.is_tui = _can_use_tui(input_fn, output_fn, use_tui)

    def say(self, text: str = "") -> None:
        self.output_fn(text)

    def input(self, prompt: str, default: str = "") -> str:
        if not self.is_tui:
            return _ask(prompt, default, self.input_fn, self.output_fn)
        from noneprompt import CancelledError, InputPrompt  # noqa: PLC0415

        try:
            res = InputPrompt(prompt, default_text=default if default != "" else None).prompt()
        except CancelledError as exc:
            raise KeyboardInterrupt from exc
        cleaned = str(res or "").strip()
        return cleaned if cleaned else default

    def confirm(self, prompt: str, default: bool = False) -> bool:
        if not self.is_tui:
            return _ask_yes_no(prompt, default, self.input_fn, self.output_fn)
        from noneprompt import CancelledError, ConfirmPrompt  # noqa: PLC0415

        try:
            return bool(ConfirmPrompt(prompt, default_choice=default).prompt())
        except CancelledError as exc:
            raise KeyboardInterrupt from exc

    def ask_int(self, prompt: str, default: int, *, min_value: int = 0) -> int:
        while True:
            raw = self.input(prompt, str(default))
            try:
                val = int(raw)
            except ValueError:
                self.say("请输入有效整数。")
                continue
            if val < min_value:
                self.say(f"数值不能小于 {min_value}。")
                continue
            return val

    def select(
        self,
        prompt: str,
        options: list[tuple[str, str]],
        default_value: str | None = None,
    ) -> str:
        default_idx = 0
        if default_value is not None:
            for i, (val, _label) in enumerate(options):
                if val == default_value:
                    default_idx = i
                    break

        if self.is_tui:
            from noneprompt import CancelledError, Choice, ListPrompt  # noqa: PLC0415

            choices = [Choice(label, data=val) for val, label in options]
            try:
                picked = ListPrompt(
                    prompt,
                    choices,
                    allow_filter=False,
                    default_select=default_idx,
                    annotation="（方向键选择，回车确认，Ctrl-C 取消）",
                ).prompt()
            except CancelledError as exc:
                raise KeyboardInterrupt from exc
            return str(picked.data)

        for i, (_val, label) in enumerate(options, start=1):
            self.say(f"  {i}) {label}")
        num_range = "/".join(str(i) for i in range(1, len(options) + 1))
        while True:
            raw = _ask(f"{prompt} ({num_range})", str(default_idx + 1), self.input_fn, self.output_fn).strip()
            if raw.isdigit():
                idx = int(raw) - 1
                if 0 <= idx < len(options):
                    return options[idx][0]
            self.say(f"请输入 {num_range}。")

    def multiselect(
        self,
        prompt: str,
        options: list[tuple[str, str]],
        default_values: list[str] | None = None,
    ) -> list[str]:
        selected_set = set(default_values or [])
        default_idxs = [i for i, (val, _label) in enumerate(options) if val in selected_set]

        if self.is_tui:
            from noneprompt import CancelledError, CheckboxPrompt, Choice  # noqa: PLC0415

            choices = [Choice(label, data=val) for val, label in options]
            try:
                picked = CheckboxPrompt(
                    prompt,
                    choices,
                    default_select=default_idxs,
                    annotation="（方向键移动，空格勾选，回车确认，Ctrl-C 取消）",
                ).prompt()
            except CancelledError as exc:
                raise KeyboardInterrupt from exc
            return [str(item.data) for item in picked]

        for val, label in options:
            self.say(f"  - {val}：{label}")
        default_str = ",".join(val for val, _label in options if val in selected_set) or "none"
        raw = _ask(f"{prompt}（逗号分隔，填 none 全关）", default_str, self.input_fn, self.output_fn)
        if raw.lower() in ("none", "off", "[]"):
            return []
        return [b.strip() for b in re.split(r"[,，\s]+", raw) if b.strip()]


def _split_ids(raw: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[,，\s]+", raw) if p.strip()]
    return [p for p in parts if _VALID_ID_RE.match(p)]


def _normalize_bare_id_list(raw_ids: list[str]) -> list[str]:
    from .adapter_norm import valid_bare_id

    out: list[str] = []
    for item in raw_ids:
        bid = valid_bare_id(item)
        if bid is None:
            if ":" in str(item):
                raise ValueError(f"账号 ID {item!r} 不能包含域前缀，请直接填写 ID（如 10001）。")
            raise ValueError(f"账号 ID {item!r} 仅支持字母、数字、下划线或短横线。")
        if bid not in out:
            out.append(bid)
    return out


def _normalize_single_bare_id(raw: str) -> str:
    """校验单个裸账号 ID；拒绝冒号、逗号、空格与多项。"""
    from .adapter_norm import valid_bare_id

    text = str(raw or "").strip()
    if not text:
        return ""
    if re.search(r"[,，\s]", text):
        raise ValueError("主人账号仅限填写 1 个，请勿输入多个。")
    if ":" in text:
        raise ValueError("请直接填写账号 ID（如 10001），无需包含域前缀。")
    bid = valid_bare_id(text)
    if bid is None:
        raise ValueError("账号 ID 仅支持字母、数字、下划线或短横线。")
    return bid


def has_any_scoped_ids(users_doc: Mapping[str, Any], chat_doc: Mapping[str, Any]) -> bool:
    for key in ("blacklist", "known_bots", "private_allow", "allow_users", "allow_groups", "admin_users", "master_users"):
        val = users_doc.get(key)
        if isinstance(val, list) and val:
            return True
    ex = chat_doc.get("session_idle_reset_exempt")
    if isinstance(ex, Mapping):
        if (isinstance(ex.get("private"), list) and ex["private"]) or (isinstance(ex.get("group"), list) and ex["group"]):
            return True
    pg = chat_doc.get("proactive_groups")
    return isinstance(pg, list) and bool(pg)


def clear_all_scoped_ids(users_doc: dict[str, Any], chat_doc: dict[str, Any]) -> None:
    """清空所有归属到 AGENT_SCOPE 的账号与群聊 ID（切换作用域确认清空时使用）。"""
    for key in ("blacklist", "known_bots", "allow_users", "allow_groups", "admin_users"):
        users_doc[key] = []
    users_doc["private_allow"] = None
    users_doc["master_users"] = None
    chat_doc["session_idle_reset_exempt"] = {"private": [], "group": []}
    chat_doc["proactive_groups"] = []


def _parse_existing_argv(existing_env: Mapping[str, str]) -> list[str]:
    raw = str(existing_env.get("AGENT_ACP_ARGV") or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
            return parsed
    except json.JSONDecodeError:
        pass
    return []


def _extract_domain_hint(existing_users: Mapping[str, Any]) -> str:
    for key in ("master_users", "admin_users"):
        vals = existing_users.get(key)
        if isinstance(vals, list):
            for item in vals:
                text = str(item or "").strip()
                if ":" in text:
                    prefix = text.split(":", 1)[0].strip().lower()
                    if prefix:
                        return prefix
    return "qqtpc"


def _strip_domain_for_display(cid: str, adapter: str) -> str:
    prefix = f"{adapter}:"
    return cid[len(prefix):] if cid.startswith(prefix) else cid


def _normalize_hf_endpoint_input(raw: str) -> str:
    """校验向导输入的下载源地址；空串非法（仅用于自定义 URL 选项）。"""
    text = str(raw or "").strip()
    lowered = text.lower()
    if lowered.startswith("https://"):
        prefix_len = 8
    elif lowered.startswith("http://"):
        prefix_len = 7
    else:
        raise ValueError("地址必须以 http:// 或 https:// 开头。")
    cleaned = text.rstrip("/")
    if len(cleaned) <= prefix_len:
        raise ValueError("地址缺少主机名。")
    return cleaned


def _ask_memory_hf_endpoint(existing_env: Mapping[str, str], ui: _Prompter) -> str:
    """交互选择长期记忆嵌入模型的 Hugging Face 下载源；空串代表默认官方源。"""
    current = str(existing_env.get("AGENT_MEMORY_HF_ENDPOINT") or "").strip().rstrip("/")
    if not current:
        default_choice = "official"
        custom_default = ""
    elif current == _HF_MIRROR_ENDPOINT:
        default_choice = "mirror"
        custom_default = ""
    else:
        default_choice = "custom"
        custom_default = current

    choice = ui.select(
        "选择嵌入模型下载源（用于首次拉取模型权重）",
        [
            ("official", "Hugging Face 官方源（https://huggingface.co，默认）"),
            ("mirror", f"社区镜像（{_HF_MIRROR_ENDPOINT}，可用性受第三方网络波动影响）"),
            ("custom", "自定义地址（手动输入 http:// 或 https:// 开头的 URL）"),
        ],
        default_value=default_choice,
    )
    if choice == "official":
        return ""
    if choice == "mirror":
        return _HF_MIRROR_ENDPOINT
    while True:
        raw_url = ui.input("请输入自定义下载源 URL", custom_default)
        try:
            return _normalize_hf_endpoint_input(raw_url)
        except ValueError as exc:
            ui.say(f"输入无效：{exc}")


def _predownload_embedding_model(
    *,
    model_name: str,
    cache_dir: Path,
    endpoint: str,
    output_fn: Callable[[str], None],
) -> bool:
    """在配置落盘后触发一次本地嵌入模型预下载；失败或中断不破坏已写入配置。"""
    import importlib.util  # noqa: PLC0415 - 仅在勾选预下载时加载

    if importlib.util.find_spec("fastembed") is None:
        output_fn(
            "[跳过] 未检测到 fastembed 依赖，跳过预下载。请先安装 `nonebot-plugin-acp[memory]`，"
            "安装后可重新运行向导或待首次启动自动拉取。"
        )
        return False

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        output_fn(f"[警告] 无法创建模型缓存目录 {cache_dir}：{exc}。已写入的配置不受影响。")
        return False

    source_label = endpoint or "https://huggingface.co"
    output_fn(
        f"\n正在准备嵌入模型：{model_name}（下载源：{source_label}；"
        "网络不通时底层会自动重试，可随时按 Ctrl-C 跳过）..."
    )
    backend: Any = None
    try:
        from .memory.embedding import FastEmbedBackend  # noqa: PLC0415 - 延迟导入

        backend = FastEmbedBackend(model_name, cache_dir=str(cache_dir), endpoint=endpoint or None)
        backend._ensure_model()  # noqa: SLF001 - 复用与运行期一致的懒加载与 HF_ENDPOINT 注入逻辑
    except KeyboardInterrupt:
        output_fn("\n[中断] 已取消模型下载；刚写入的配置文件已保留，后续可重新运行向导或等待首次启动拉取。")
        return False
    except Exception as exc:  # noqa: BLE001 - 网络或依赖异常收敛为提示，不阻断向导收尾
        detail = str(exc).replace(" (check network or AGENT_MEMORY_HF_ENDPOINT)", "").strip()
        output_fn(
            f"[警告] 嵌入模型预下载失败（{detail}）。刚写入的配置文件已保留，"
            "请检查网络／代理或 AGENT_MEMORY_HF_ENDPOINT。"
        )
        return False
    finally:
        if backend is not None:
            backend.close()

    output_fn(f"[OK] 嵌入模型已就绪，缓存目录：{cache_dir}")
    output_fn(
        "  提示：若后续切换其他系统账号运行 NoneBot（如独立的 systemd User），"
        "请复制该目录或在 .env 中设置 AGENT_MEMORY_EMBEDDING_CACHE_DIR。"
    )
    return True


def _maybe_offer_predownload(
    ui: _Prompter,
    existing_env: Mapping[str, str],
    hf_endpoint: str,
) -> None:
    model_name = existing_env.get("AGENT_MEMORY_EMBEDDING_MODEL", "").strip() or _DEFAULT_EMBEDDING_MODEL
    cache_dir_raw = existing_env.get("AGENT_MEMORY_EMBEDDING_CACHE_DIR", "").strip()
    cache_dir = Path(cache_dir_raw).expanduser() if cache_dir_raw else default_cache_dir()
    size_hint = "约 95 MB，" if model_name == _DEFAULT_EMBEDDING_MODEL else ""
    if ui.confirm(f"是否现在预下载嵌入模型 {model_name}（{size_hint}已缓存会自动跳过）", True):
        _predownload_embedding_model(
            model_name=model_name,
            cache_dir=cache_dir,
            endpoint=hf_endpoint,
            output_fn=ui.say,
        )


# --------------------------------------------------------------------------- #
# 按配置块拆分的可复用引导函数（初始化与分区模式共用）
# --------------------------------------------------------------------------- #


def _configure_env_acp(
    ui: _Prompter,
    project_dir: Path,
    existing_env: Mapping[str, str],
    *,
    guided: bool,
    current_strict: bool,
) -> tuple[dict[str, object], bool | None]:
    """配置 .env 的 ACP 后端与模型；仅 agy_stdio 时返回主人独占模式选择。"""
    if guided:
        ui.say("  提示：请选择你准备接入的 Agent 后端传输方式。")

    existing_backend = existing_env.get("AGENT_ACP_BACKEND", "").strip()
    backend = ui.select(
        "选择 ACP 后端类型",
        [
            ("standard", "standard       — ACP v2 WebSocket 服务（如 Hermes 网关、开启 websocket 的 DSH 插件）"),
            ("standard_stdio", "standard_stdio — 本地标准 ACP v2／v1 子进程（如 DSH 及通用 ACP CLI）"),
            ("agy_stdio", "agy_stdio      — 本地 Antigravity CLI（agy acp）独立适配器"),
        ],
        default_value=existing_backend if existing_backend in ("standard", "standard_stdio", "agy_stdio") else "standard",
    )

    env_updates: dict[str, object] = {"AGENT_ACP_BACKEND": backend}
    old_argv = _parse_existing_argv(existing_env)
    strict_choice: bool | None = None

    if backend == "standard":
        url_default = existing_env.get("AGENT_ACP_URL", "").strip()
        while True:
            url = ui.input(
                "ACP WebSocket URL（必填，例如 ws://127.0.0.1:8080/acp；远程请用 wss://）",
                url_default,
            )
            if url.lower().startswith(("ws://", "wss://")) and len(url) > 6:
                break
            ui.say("请输入有效的 ws:// 或 wss:// 地址。")
        bearer = ui.input("ACP WebSocket Bearer 凭据（本机回环可留空）", existing_env.get("AGENT_ACP_BEARER", ""))
        env_updates["AGENT_ACP_URL"] = url
        env_updates["AGENT_ACP_BEARER"] = bearer
        env_updates["AGENT_ACP_ARGV"] = []
    elif backend == "agy_stdio":
        old_bin = old_argv[0] if (existing_backend == "agy_stdio" and old_argv) else ""
        detected = old_bin or (shutil.which("agy") or "")
        while True:
            bin_path = ui.input("agy 可执行文件绝对路径（必填）", detected)
            if bin_path and Path(bin_path).expanduser().is_absolute():
                break
            ui.say("请填写绝对路径（以 / 开头）。")
        old_agent = ""
        if existing_backend == "agy_stdio" and "--agent" in old_argv:
            idx = old_argv.index("--agent")
            if idx + 1 < len(old_argv):
                old_agent = old_argv[idx + 1]
        agent_name = ui.input("自定义 --agent 名称（可留空，使用默认代理）", old_agent)
        argv = [str(Path(bin_path).expanduser()), "acp", "--process-per-session"]
        if agent_name:
            argv.extend(["--agent", agent_name])
        env_updates["AGENT_ACP_ARGV"] = argv
        env_updates["AGENT_ACP_URL"] = ""
        env_updates["AGENT_ACP_BEARER"] = ""
    else:
        old_cmd = shlex.join(old_argv) if (existing_backend == "standard_stdio" and old_argv) else ""
        while True:
            cmd_raw = ui.input(
                "ACP 子进程启动命令（必填，空格分隔，首项须为可执行文件绝对路径，例如 /path/to/agent-acp --flag）",
                old_cmd,
            )
            try:
                parts = shlex.split(cmd_raw)
            except ValueError as exc:
                ui.say(f"命令格式无效：{exc}")
                continue
            if parts and Path(parts[0]).expanduser().is_absolute():
                break
            ui.say("请输入非空命令，且首项须为绝对路径。")
        env_updates["AGENT_ACP_ARGV"] = parts
        env_updates["AGENT_ACP_URL"] = ""
        env_updates["AGENT_ACP_BEARER"] = ""

    default_cwd = existing_env.get("AGENT_ACP_CWD", "").strip() or str(project_dir.resolve())
    while True:
        cwd_input = ui.input("Agent 工作目录绝对路径（AGENT_ACP_CWD）", default_cwd)
        cwd_path = Path(cwd_input).expanduser()
        if cwd_input and cwd_path.is_absolute():
            env_updates["AGENT_ACP_CWD"] = str(cwd_path)
            break
        ui.say("请填写绝对路径（以 / 开头）。")

    model_val = ui.input(
        "指定对话模型名称 AGENT_ACP_MODEL（可选，例如 模型名 或 提供商/模型，根据不同后端传入要求会有变化；直接回车留空则使用后端默认模型）",
        existing_env.get("AGENT_ACP_MODEL", ""),
    )
    env_updates["AGENT_ACP_MODEL"] = model_val

    if backend == "agy_stdio":
        ui.say(
            "  提示：个人订阅制 AGY 账号条款要求仅限本人独占使用，且建议保持定时巡查与缓存保活为 0。"
        )
        strict_choice = ui.confirm(
            "是否开启主人独占模式 gemini_strict_mode（仅响应主人私聊，静默跳过全部群聊与他人）",
            current_strict,
        )

    return env_updates, strict_choice


def _configure_scope(
    ui: _Prompter,
    existing_env: Mapping[str, str],
    existing_users: Mapping[str, Any],
    existing_chat: Mapping[str, Any],
    *,
    guided: bool,
) -> tuple[str, bool]:
    """配置 .env 的 AGENT_SCOPE；切换作用域时执行三选一二次确认。返回 (scope, should_clear_ids)。"""
    from .adapter_norm import valid_scope

    cur_scope = valid_scope(existing_env.get("AGENT_SCOPE", "")) or DEFAULT_SCOPE
    if guided:
        ui.say("  提示：单实例仅绑定一个平台作用域；qqtpc 覆盖 OneBot v11／v12、Milky、icqq 互通。")
    while True:
        default_opt = cur_scope if any(v == cur_scope for v, _ in _SCOPE_CHOICES) else "custom"
        pick = ui.select("选择平台作用域（AGENT_SCOPE）", _SCOPE_CHOICES, default_value=default_opt)
        if pick == "custom":
            raw = ui.input("输入自定义作用域名（仅字母、数字、下划线或横线）", cur_scope if default_opt == "custom" else "")
            parsed = valid_scope(raw)
            if parsed is None:
                ui.say("作用域仅支持字母、数字、下划线或横线。")
                continue
            new_scope = parsed
        else:
            new_scope = pick

        if new_scope == cur_scope or not has_any_scoped_ids(existing_users, existing_chat):
            return new_scope, False

        ui.say(f"\n警告：平台作用域将从 {cur_scope} 切换为 {new_scope}。")
        ui.say("现有所有名单、豁免与巡查群中的账号 ID 将按新作用域解析，容易造成串号。")
        action = ui.select(
            "确认切换平台作用域",
            [
                ("clear", "切换并清空现有账号 ID（推荐）"),
                ("keep", "仅切换并保留现有 ID"),
                ("cancel", "取消，保持原作用域"),
            ],
            default_value="clear",
        )
        if action == "clear":
            return new_scope, True
        if action == "keep":
            return new_scope, False


def _configure_user_lists(
    ui: _Prompter,
    existing_users: Mapping[str, Any],
    *,
    guided: bool,
    strict: bool,
) -> tuple[dict[str, Any], str | None]:
    """配置 user_lists.yaml 的主人（仅限 1 人）与管理员名单（纯裸 ID）。"""
    if guided:
        ui.say("  提示：所有名单均直接填写账号 ID（无需域前缀），作用域由 AGENT_SCOPE 统一指定。")

    existing_master_list = existing_users.get("master_users") if isinstance(existing_users.get("master_users"), list) else []
    existing_master_id = str(existing_master_list[0]).strip() if existing_master_list else ""
    if ":" in existing_master_id:
        existing_master_id = ""

    master_hint = "必填，仅限单个账号，例如 10001" if strict else "仅限单个账号，例如 10001；可留空"
    while True:
        raw_master = ui.input(f"主人账号 ID（{master_hint}）", existing_master_id)
        try:
            master_id = _normalize_single_bare_id(raw_master)
        except ValueError as exc:
            ui.say(str(exc))
            continue
        if strict and not master_id:
            ui.say("已开启主人独占模式 gemini_strict_mode，必须填写 1 个主人账号，否则所有消息都会被拒绝。")
            continue
        break

    existing_admins = existing_users.get("admin_users") if isinstance(existing_users.get("admin_users"), list) else []
    other_admins = [
        str(a).strip()
        for a in existing_admins
        if str(a).strip() and ":" not in str(a) and str(a).strip() != existing_master_id
    ]
    while True:
        admin_raw = ui.input(
            "管理员账号 ID（可留空，多个用逗号分隔；主人默认拥有管理员权限）",
            ",".join(other_admins),
        )
        try:
            admin_items = _normalize_bare_id_list([p.strip() for p in re.split(r"[,，\s]+", admin_raw) if p.strip()])
            break
        except ValueError as exc:
            ui.say(str(exc))
    if master_id:
        admin_items = [master_id, *[a for a in admin_items if a != master_id]]

    updates: dict[str, Any] = {
        "admin_users": admin_items,
        "master_users": [master_id] if master_id else None,
    }
    return updates, (master_id or None)


def _configure_chat_trigger(
    ui: _Prompter,
    existing_chat: Mapping[str, Any],
    *,
    strict: bool,
) -> dict[str, Any]:
    if strict:
        ui.say("  已开启主人独占模式，跳过私聊／群聊触发策略设置。")
        return {"private_trigger": "allowlist", "group_trigger": "at"}

    cur_private = str(existing_chat.get("private_trigger") or "all") == "allowlist"
    private_only_allow = ui.confirm("私聊是否仅响应白名单用户（allowlist）", cur_private)
    private_trigger = "allowlist" if private_only_allow else "all"

    cur_group_at = str(existing_chat.get("group_trigger") or "at") == "at"
    at_only = ui.confirm("群聊是否仅在 @ 或引用回复时激活（关闭关键词激活）", cur_group_at)
    group_trigger = "at" if at_only else "keyword"

    updates: dict[str, Any] = {
        "private_trigger": private_trigger,
        "group_trigger": group_trigger,
    }
    if group_trigger == "keyword":
        cur_kw = existing_chat.get("keywords")
        kw_default = ",".join(str(k) for k in cur_kw) if isinstance(cur_kw, list) and cur_kw else ""
        kw_raw = ui.input("群聊激活关键词（多个用逗号分隔，可留空）", kw_default)
        parsed_kw = [k.strip() for k in re.split(r"[,，]+", kw_raw) if k.strip()]
        updates["keywords"] = parsed_kw
    return updates


def _configure_chat_idle(
    ui: _Prompter,
    existing_chat: Mapping[str, Any],
    *,
    guided: bool,
    master_cid: str | None,
) -> dict[str, Any]:
    if guided:
        ui.say("  提示：定时巡查与缓存保活在初始化中默认保持 0（关闭）。")
    cur_compress = int(existing_chat.get("session_auto_compress_sec", 900) or 0)
    cur_reset = int(existing_chat.get("session_idle_reset_sec", 7200) or 0)
    compress_sec = ui.ask_int("闲置自动单次压缩间隔（秒，0 = 关闭）", cur_compress, min_value=0)
    reset_sec = ui.ask_int("闲置自动清理换代间隔（秒，0 = 关闭）", cur_reset, min_value=0)

    updates: dict[str, Any] = {
        "session_auto_compress_sec": compress_sec,
        "session_idle_reset_sec": reset_sec,
    }
    raw_exempt = existing_chat.get("session_idle_reset_exempt")
    exempt_private = list(raw_exempt.get("private", [])) if isinstance(raw_exempt, Mapping) and isinstance(raw_exempt.get("private"), list) else []
    exempt_group = list(raw_exempt.get("group", [])) if isinstance(raw_exempt, Mapping) and isinstance(raw_exempt.get("group"), list) else []

    if master_cid:
        cur_exempt = master_cid in exempt_private
        exempt_master = ui.confirm("是否将主人私聊加入清理豁免名单（避免长期私聊上下文被自动清空）", cur_exempt)
        if exempt_master and master_cid not in exempt_private:
            exempt_private.insert(0, master_cid)
        elif not exempt_master and master_cid in exempt_private:
            exempt_private = [x for x in exempt_private if x != master_cid]
        updates["session_idle_reset_exempt"] = {"private": exempt_private, "group": exempt_group}
    return updates


def _configure_env_mcp_memory(
    ui: _Prompter,
    existing_env: Mapping[str, str],
    *,
    guided: bool,
) -> tuple[dict[str, object], bool, str]:
    cur_mcp = existing_env.get("AGENT_MCP_ENABLED", "").strip().lower()
    mcp_default = cur_mcp in ("true", "1", "yes") if cur_mcp else True
    mcp_enabled = ui.confirm("是否启用插件内嵌 MCP Server（供 Agent 反向拉消息／取图／发表情）", mcp_default)
    env_updates: dict[str, object] = {"AGENT_MCP_ENABLED": mcp_enabled}
    if mcp_enabled:
        cur_port = existing_env.get("AGENT_MCP_PORT", "").strip()
        port_default = int(cur_port) if cur_port.isdigit() else 8643
        mcp_port = ui.ask_int("内嵌 MCP Server 本地监听端口", port_default, min_value=1024)
        env_updates["AGENT_MCP_HOST"] = existing_env.get("AGENT_MCP_HOST", "").strip() or "127.0.0.1"
        env_updates["AGENT_MCP_PORT"] = mcp_port

    cur_mem = existing_env.get("AGENT_MEMORY_ENABLED", "").strip().lower() in ("true", "1", "yes")
    if guided:
        ui.say("  提示：长期向量记忆需安装 [memory] 可选依赖；启用后会引导选择嵌入模型下载源。")
    mem_enabled = ui.confirm("是否启用可选长期向量记忆", cur_mem)
    env_updates["AGENT_MEMORY_ENABLED"] = mem_enabled
    hf_endpoint = ""
    if mem_enabled:
        hf_endpoint = _ask_memory_hf_endpoint(existing_env, ui)
        env_updates["AGENT_MEMORY_HF_ENDPOINT"] = hf_endpoint
    return env_updates, mem_enabled, hf_endpoint


def _configure_mcp_bundles(ui: _Prompter, existing_mcp: Mapping[str, Any]) -> dict[str, Any]:
    cur_enabled = existing_mcp.get("enabled")
    defaults = [str(x) for x in cur_enabled] if isinstance(cur_enabled, list) else ["vision_utils"]
    picked = ui.multiselect(
        "选择启用的可选扩展 MCP 工具合集",
        [
            ("vision_utils", "看图放大与二维码识别（vision_utils）"),
            ("web_read", "网页正文抓取（web_read）"),
            ("anime_media", "图站与以图搜图（anime_media）"),
        ],
        default_values=defaults,
    )
    return {"enabled": picked}


# --------------------------------------------------------------------------- #
# 初始化流程 / 分区设置流程 / 主菜单
# --------------------------------------------------------------------------- #


def _check_and_prepare_pyproject(
    ui: _Prompter,
    project_dir: Path,
) -> tuple[bool, str]:
    pyproj_path = project_dir / "pyproject.toml"
    if not pyproj_path.is_file():
        ui.say(f"\n[提示] 当前目录未发现 {pyproj_path}；请记得在 NoneBot 项目的 pyproject.toml 中登记 {PLUGIN_MODULE_NAME}。")
        return False, ""
    old_pyproj = pyproj_path.read_text(encoding="utf-8")
    reg_status = check_pyproject_registration(old_pyproj)
    if reg_status == "registered":
        ui.say(f"\n[pyproject.toml] 已正确登记 {PLUGIN_MODULE_NAME}，无需修改。")
        return False, ""
    hint = "检测到旧插件名登记，建议迁移" if reg_status == "legacy" else f"未登记 {PLUGIN_MODULE_NAME}，nb run 不会自动加载"
    ui.say(f"\n[pyproject.toml] {hint}：{pyproj_path}")
    if ui.confirm(f"是否自动更新 {pyproj_path} 登记 {PLUGIN_MODULE_NAME}", True):
        new_text, changed = patch_pyproject_toml(old_pyproj)
        return changed, new_text
    return False, ""


def _write_batch(
    ui: _Prompter,
    files: list[tuple[Path, str, bool]],
    *,
    summary_lines: list[str],
    dry_run: bool,
) -> bool:
    ui.say("\n=== 即将写入的配置摘要 ===")
    for i, line in enumerate(summary_lines, start=1):
        ui.say(f"  {i}) {line}")
    if dry_run:
        ui.say("\n[DRY-RUN] 仅预览，未修改任何文件。")
        return False
    if not ui.confirm("确认写入上述配置文件", True):
        ui.say("已取消写入，未修改任何文件。")
        return False

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    written: list[tuple[Path, Path | None]] = [
        (path, backup_and_write_atomic(path, content, timestamp=ts, restrict_mode=restrict))
        for path, content, restrict in files
    ]
    ui.say("\n写入完成：")
    for target, bak in written:
        bak_note = f"（已备份原档至 {bak.name}）" if bak else ""
        ui.say(f"  - {target}{bak_note}")
    return True


def _run_init_flow(
    ui: _Prompter,
    project_dir: Path,
    custom_dir: Path | None,
    *,
    dry_run: bool,
) -> int:
    env_path = project_dir / ".env"
    existing_env = parse_env_file(env_path)
    cfg_dir = resolve_config_dir(project_dir, custom_dir)
    existing_chat = _load_yaml_dict(cfg_dir / "chat_config.yaml")
    existing_users = _load_yaml_dict(cfg_dir / "user_lists.yaml")
    existing_mcp = _load_yaml_dict(cfg_dir / "mcp_tools.yaml")

    ui.say("\n【步骤 1/4】ACP 后端与模型")
    cur_strict = bool(existing_chat.get("gemini_strict_mode", False))
    env_acp, strict_choice = _configure_env_acp(ui, project_dir, existing_env, guided=True, current_strict=cur_strict)
    strict = bool(strict_choice) if strict_choice is not None else False

    ui.say("\n【步骤 2/4】平台作用域、身份名单与消息触发")
    scope_val, clear_ids = _configure_scope(ui, existing_env, existing_users, existing_chat, guided=True)
    if clear_ids:
        clear_all_scoped_ids(existing_users, existing_chat)
    user_updates, master_id = _configure_user_lists(ui, existing_users, guided=True, strict=strict)
    if clear_ids:
        user_updates = {**existing_users, **user_updates}
    trigger_updates = _configure_chat_trigger(ui, existing_chat, strict=strict)
    if trigger_updates.get("private_trigger") == "allowlist" and not existing_users.get("allow_users"):
        user_updates["allow_users"] = list(user_updates["admin_users"])

    ui.say("\n【步骤 3/4】闲置压缩与清理节奏")
    idle_updates = _configure_chat_idle(ui, existing_chat, guided=True, master_cid=master_id)

    ui.say("\n【步骤 4/4】反向 MCP、扩展工具与长期记忆")
    env_mcp_mem, mem_enabled, hf_endpoint = _configure_env_mcp_memory(ui, existing_env, guided=True)
    mcp_updates = _configure_mcp_bundles(ui, existing_mcp)

    env_updates: dict[str, object] = {"AGENT_SCOPE": scope_val, **env_acp, **env_mcp_mem}
    if custom_dir is not None:
        env_updates["AGENT_PLUGIN_CUSTOM_DIR"] = str(cfg_dir)

    chat_updates: dict[str, Any] = {
        **({"session_idle_reset_exempt": {"private": [], "group": []}, "proactive_groups": []} if clear_ids else {}),
        "gemini_strict_mode": strict,
        **trigger_updates,
        **idle_updates,
        "session_cache_keepalive_sec": 0,
        "proactive_interval_sec": 0,
        "greet_on_join": False,
    }

    existing_env_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    new_env_text = merge_env_text(existing_env_text, env_updates)
    new_chat_yaml = _merge_yaml_with_overrides(cfg_dir / "chat_config.yaml", "chat_config.yaml", chat_updates)
    new_users_yaml = _merge_yaml_with_overrides(cfg_dir / "user_lists.yaml", "user_lists.yaml", user_updates)
    new_mcp_yaml = _merge_yaml_with_overrides(cfg_dir / "mcp_tools.yaml", "mcp_tools.yaml", mcp_updates)

    update_pyproj, new_pyproj_text = _check_and_prepare_pyproject(ui, project_dir)

    files: list[tuple[Path, str, bool]] = [
        (env_path, new_env_text, True),
        (cfg_dir / "chat_config.yaml", new_chat_yaml, False),
        (cfg_dir / "user_lists.yaml", new_users_yaml, False),
        (cfg_dir / "mcp_tools.yaml", new_mcp_yaml, False),
    ]
    summary = [
        f"{env_path}（按键合并更新 {len(env_updates)} 个 AGENT_* 键）",
        f"{cfg_dir / 'chat_config.yaml'}（compress={chat_updates['session_auto_compress_sec']}s, reset={chat_updates['session_idle_reset_sec']}s, strict={strict}, proactive=0）",
        f"{cfg_dir / 'user_lists.yaml'}（admins={len(user_updates['admin_users'])}, master={'1' if master_id else '0'}）",
        f"{cfg_dir / 'mcp_tools.yaml'}（enabled={mcp_updates['enabled']}）",
    ]
    if update_pyproj:
        pyproj_path = project_dir / "pyproject.toml"
        files.append((pyproj_path, new_pyproj_text, False))
        summary.append(f"{pyproj_path}（登记插件 {PLUGIN_MODULE_NAME}）")

    if _write_batch(ui, files, summary_lines=summary, dry_run=dry_run):
        if mem_enabled:
            merged_env = {**existing_env, **{k: str(v) for k, v in env_updates.items()}}
            _maybe_offer_predownload(ui, merged_env, hf_endpoint)
        ui.say("\n下一步：运行 `nb-acp check` 复核配置，确认无误后重启 NoneBot 生效。")
    return 0


def _run_section_flow(
    ui: _Prompter,
    project_dir: Path,
    custom_dir: Path | None,
    *,
    dry_run: bool,
) -> int:
    env_path = project_dir / ".env"
    cfg_dir = resolve_config_dir(project_dir, custom_dir)

    while True:
        ui.say("")
        section = ui.select(
            "选择要修改的配置分区（其余配置保持原样）",
            [
                ("env_acp", ".env — ACP 后端与模型"),
                ("env_mcp_mem", ".env — 反向 MCP 与长期记忆（含下载源与预下载）"),
                ("user_lists", "user_lists.yaml — 身份名单（主人／管理员）"),
                ("chat_config", "chat_config.yaml — 触发策略与闲置清理"),
                ("mcp_tools", "mcp_tools.yaml — 可选扩展工具合集"),
                ("done", "完成并退出"),
            ],
            default_value="env_acp",
        )
        if section == "done":
            return 0

        existing_env = parse_env_file(env_path)
        existing_chat = _load_yaml_dict(cfg_dir / "chat_config.yaml")
        existing_users = _load_yaml_dict(cfg_dir / "user_lists.yaml")
        existing_mcp = _load_yaml_dict(cfg_dir / "mcp_tools.yaml")
        cur_strict = bool(existing_chat.get("gemini_strict_mode", False))

        files: list[tuple[Path, str, bool]] = []
        summary: list[str] = []
        offer_predownload = False
        hf_endpoint = ""

        if section == "env_acp":
            scope_val, clear_ids = _configure_scope(ui, existing_env, existing_users, existing_chat, guided=False)
            env_updates, strict_choice = _configure_env_acp(
                ui, project_dir, existing_env, guided=False, current_strict=cur_strict
            )
            env_updates = {"AGENT_SCOPE": scope_val, **env_updates}
            old_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
            files.append((env_path, merge_env_text(old_text, env_updates), True))
            summary.append(f"{env_path}（更新 {len(env_updates)} 个 ACP／作用域键）")
            chat_overrides: dict[str, Any] = {}
            if clear_ids:
                clear_all_scoped_ids(existing_users, existing_chat)
                users_path = cfg_dir / "user_lists.yaml"
                files.append((users_path, _merge_yaml_with_overrides(users_path, "user_lists.yaml", existing_users), False))
                summary.append(f"{users_path}（切换作用域，已清空现有账号 ID）")
                chat_overrides.update(
                    session_idle_reset_exempt={"private": [], "group": []},
                    proactive_groups=[],
                )
            if strict_choice is not None and strict_choice != cur_strict:
                chat_overrides["gemini_strict_mode"] = strict_choice
            if chat_overrides:
                chat_path = cfg_dir / "chat_config.yaml"
                files.append((chat_path, _merge_yaml_with_overrides(chat_path, "chat_config.yaml", chat_overrides), False))
                summary.append(f"{chat_path}（更新 {len(chat_overrides)} 项）")
        elif section == "env_mcp_mem":
            env_updates, mem_enabled, hf_endpoint = _configure_env_mcp_memory(ui, existing_env, guided=False)
            old_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
            files.append((env_path, merge_env_text(old_text, env_updates), True))
            summary.append(f"{env_path}（更新 {len(env_updates)} 个 MCP／记忆键）")
            offer_predownload = mem_enabled
        elif section == "user_lists":
            user_updates, master_id = _configure_user_lists(ui, existing_users, guided=False, strict=cur_strict)
            users_path = cfg_dir / "user_lists.yaml"
            files.append((users_path, _merge_yaml_with_overrides(users_path, "user_lists.yaml", user_updates), False))
            summary.append(f"{users_path}（admins={len(user_updates['admin_users'])}, master={'1' if master_id else '0'}）")
        elif section == "chat_config":
            masters = existing_users.get("master_users") if isinstance(existing_users.get("master_users"), list) else []
            master_cid = str(masters[0]).strip() if masters else None
            trigger_updates = _configure_chat_trigger(ui, existing_chat, strict=cur_strict)
            idle_updates = _configure_chat_idle(ui, existing_chat, guided=False, master_cid=master_cid)
            chat_updates = {**trigger_updates, **idle_updates}
            chat_path = cfg_dir / "chat_config.yaml"
            files.append((chat_path, _merge_yaml_with_overrides(chat_path, "chat_config.yaml", chat_updates), False))
            summary.append(f"{chat_path}（更新触发与闲置清理设置）")
        elif section == "mcp_tools":
            mcp_updates = _configure_mcp_bundles(ui, existing_mcp)
            mcp_path = cfg_dir / "mcp_tools.yaml"
            files.append((mcp_path, _merge_yaml_with_overrides(mcp_path, "mcp_tools.yaml", mcp_updates), False))
            summary.append(f"{mcp_path}（enabled={mcp_updates['enabled']}）")

        if _write_batch(ui, files, summary_lines=summary, dry_run=dry_run) and offer_predownload:
            _maybe_offer_predownload(ui, parse_env_file(env_path), hf_endpoint)


def run_wizard(
    project_dir: Path,
    custom_dir: Path | None = None,
    *,
    dry_run: bool = False,
    mode: str | None = None,
    use_tui: bool | None = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> int:
    """运行交互式配置向导：支持主菜单（初始化／按块分区／体检）与直达模式。"""
    ui = _Prompter(input_fn=input_fn, output_fn=output_fn, use_tui=use_tui)
    ui.say("=== nonebot-plugin-acp 交互式配置工具 ===")
    if ui.is_tui:
        ui.say("使用方向键选择、空格勾选、回车确认；已有配置文件在修改前会自动备份。\n")
    else:
        ui.say("直接回车采用方括号中的默认值；已有配置文件在修改前会自动备份。\n")

    try:
        chosen = mode
        if chosen is None:
            existing_env = parse_env_file(project_dir / ".env")
            default_mode = "section" if existing_env.get("AGENT_ACP_BACKEND", "").strip() else "init"
            chosen = ui.select(
                "请选择操作模式",
                [
                    ("init", "初始化配置 — 带引导提示，按顺序完成全部核心配置（适合首次部署）"),
                    ("section", "分区设置   — 按配置文件的块单独修改，其余配置保持原样"),
                    ("check", "配置体检   — 只读检查当前配置一致性（等价 nb-acp check）"),
                    ("exit", "退出"),
                ],
                default_value=default_mode,
            )

        if chosen == "exit":
            return 0
        if chosen == "check":
            return run_check(project_dir, custom_dir, output_fn=ui.say)
        if chosen == "section":
            return _run_section_flow(ui, project_dir, custom_dir, dry_run=dry_run)
        return _run_init_flow(ui, project_dir, custom_dir, dry_run=dry_run)
    except KeyboardInterrupt:
        ui.say("\n已取消操作。")
        return 130


# --------------------------------------------------------------------------- #
# CLI 入口
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nb-acp",
        description="nonebot-plugin-acp 交互式配置工具与只读体检。",
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=("setup", "init", "memory", "check"),
        default=None,
        help="子命令：setup（默认，打开全屏配置工具）、init（直达初始化配置）、memory（直达记忆管理）或 check（只读体检）。",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="等价于 `nb-acp check`，仅只读检查配置不写盘。",
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=None,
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
        help="仅预览变更摘要，不写入任何文件。",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="强制使用纯文本交互模式（禁用全屏 TUI）。",
    )
    return parser


def _should_use_fullscreen_tui(*, plain: bool) -> bool:
    if plain:
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    import importlib.util

    return importlib.util.find_spec("textual") is not None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    explicit_project_dir = args.project_dir is not None
    project_dir = (args.project_dir or Path(".")).expanduser().resolve()
    if args.check or args.action == "check":
        return run_check(project_dir, args.custom_dir)
    if _should_use_fullscreen_tui(plain=bool(args.plain)):
        from .setup_tui import run_tui

        initial_tab = "quick" if args.action == "init" else ("memory" if args.action == "memory" else "main")
        return run_tui(
            project_dir,
            args.custom_dir,
            dry_run=args.dry_run,
            initial_tab=initial_tab,
            explicit_project_dir=explicit_project_dir,
        )
    mode = "init" if args.action == "init" else None
    use_tui = False if args.plain else None
    return run_wizard(project_dir, args.custom_dir, dry_run=args.dry_run, mode=mode, use_tui=use_tui)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
