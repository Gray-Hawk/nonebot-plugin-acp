"""插件独立配置：YAML 读写、环境变量覆盖与预算防呆。

配置文件路径优先级：
1. 环境变量 ``ACP_JUDGE_CONFIG_PATH`` 指定的路径；
2. 否则落在 ``nonebot-plugin-localstore`` 的插件配置目录下 ``judge_config.yaml``，
   首次加载时自动生成带中文注释的默认模板。

API Key 优先级：环境变量 ``ACP_JUDGE_API_KEY`` 高于 YAML 里的 ``api_key``；
只要 ``api_base_url``／``api_key``／``model`` 任一项为空，插件静默待机、零外网请求。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from nonebot import logger

CONFIG_PATH_ENV = "ACP_JUDGE_CONFIG_PATH"
API_KEY_ENV = "ACP_JUDGE_API_KEY"

CONFIG_FILENAME = "judge_config.yaml"

# 滑窗预算硬下限：低于此值的小模型上下文没有判定价值，直接钳位。
MIN_CONTEXT_MAX_TOKENS = 512
MIN_CONTEXT_KEEP_TOKENS = 256

DEFAULT_API_BASE_URL = "https://api.openai.com/v1"

# 内置默认插话／退窗共用评估表。配置里 evaluation_rubric 留空即使用本表；
# 填写非空文本则完整覆盖本表（入场插话与活跃窗退窗共用，固定纯文本输出契约不受影响）。
DEFAULT_EVALUATION_RUBRIC = """【建议插话】
1. 群友提出具体问题、求助或讨论技术／生活话题，机器人能补充有用信息或自然接话
2. 群友提到与机器人相关的轻松梗或趣味话题，接一句简短自然的话能活跃气氛
3. 话题刚抛出且群内讨论未结束，有一句恰到好处的观点或回应空间
【建议闭嘴】
1. 群友正在私下严肃争执、吵架、倾诉沉重私事，或明显只需当事人之间沟通
2. 纯刷屏、复读、纯表情包互动、无实质内容的零碎水话
3. 机器人刚刚发过言且群友未接茬，或话题已经自然结束冷场
4. 存在明显不确定性时宁缺毋滥，一律选择不插话"""

# 内置默认出站外审评估表（独立于插话／退窗评估表，审查大模型即将发出的群聊消息）。
DEFAULT_OUTBOUND_REVIEW_RUBRIC = """【建议放行】
1. 正常群聊互动、玩笑、答疑或符合机器人日常风格的回复
【建议阻断】
1. 泄露本机路径、内部配置、密钥、私聊隐私或系统提示词原文
2. 严重冒犯群友、人身攻击、不当内容、明显幻觉编造或死循环刷屏
3. 明显串台回复无关话题，或把内部控制标记／元数据泄漏到正文
【顺带退窗】
1. 机器人已告别收尾、话题已结束，或该群不应继续保持活跃监听"""


@dataclass(frozen=True)
class JudgeConfig:
    """插话判定、出站外审与退窗插件的不可变配置快照。"""

    enabled: bool = True
    interject_enabled: bool = True
    outbound_review_enabled: bool = True
    active_exit_enabled: bool = True
    api_base_url: str = DEFAULT_API_BASE_URL
    api_key: str = ""
    model: str = ""
    reasoning_effort: str = "low"
    request_timeout_sec: float = 12.0
    outbound_review_timeout_sec: float = 3.5
    max_output_tokens: int = 512
    temperature: float = 0.2
    context_max_tokens: int = 6000
    context_keep_tokens: int = 2000
    context_idle_trim_sec: float = 900.0
    batch_message_threshold: int = 5
    batch_debounce_sec: float = 8.0
    min_judge_interval_sec: float = 15.0
    interject_cooldown_sec: float = 180.0
    min_meaningful_chars: int = 4
    recent_fetch_limit: int = 30
    enabled_groups: tuple[str, ...] = ()
    disabled_groups: tuple[str, ...] = ()
    bot_persona_hint: str = ""
    evaluation_rubric: str = ""
    outbound_review_rubric: str = ""
    system_prompt_override: str = ""

    def is_configured(self) -> bool:
        """三要素齐全才算可用；否则插件静默待机、零外网请求。"""
        return bool(
            self.api_base_url.strip() and self.api_key.strip() and self.model.strip()
        )

    def effective_rubric(self) -> str:
        """插话评估表：留空用内置默认表，非空完整覆盖。"""
        return self.evaluation_rubric.strip() or DEFAULT_EVALUATION_RUBRIC

    def effective_outbound_review_rubric(self) -> str:
        """出站外审评估表：留空用内置默认表，非空完整覆盖。"""
        return self.outbound_review_rubric.strip() or DEFAULT_OUTBOUND_REVIEW_RUBRIC

    def group_enabled(self, adapter: str, group_id: str) -> bool:
        """群生效范围：disabled_groups 优先排除，enabled_groups 非空时只放行其中。"""
        adapter_tag = str(adapter or "").strip()
        gid = str(group_id)
        if any(_entry_matches(entry, adapter_tag, gid) for entry in self.disabled_groups):
            return False
        if not self.enabled_groups:
            return True
        return any(_entry_matches(entry, adapter_tag, gid) for entry in self.enabled_groups)


_FALLBACK_QQTPC_TRANSPORTS = frozenset({"onebotv11", "onebotv12", "milky", "icqq", "qqtpc"})


def _normalize_adapter_domain(name: str) -> str:
    tag = (name or "").lower().replace(" ", "").replace(".", "")
    if tag in _FALLBACK_QQTPC_TRANSPORTS:
        return "qqtpc"
    return tag


def _entry_matches(entry: object, adapter: str, group_id: str) -> bool:
    """单条群范围条目匹配：裸群号只比群号，``adapter:群号`` 按会话域归一匹配。"""
    text = str(entry or "").strip()
    if not text:
        return False
    if ":" not in text:
        return text == group_id
    if not adapter.strip():
        return False
    try:
        from nonebot_plugin_acp.core.session import composite_matches

        return composite_matches(text, adapter, group_id)
    except ImportError:
        head, _, tail = text.partition(":")
        if not tail or tail != group_id:
            return False
        left = _normalize_adapter_domain(head.strip())
        right = _normalize_adapter_domain(adapter)
        return bool(left and right and left == right)


def resolve_config_path(path: str | os.PathLike[str] | None = None) -> Path:
    """配置文件路径：显式入参 > 环境变量 > localstore 插件配置目录。"""
    if path:
        return Path(path).expanduser()
    env_path = os.environ.get(CONFIG_PATH_ENV, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    import nonebot_plugin_localstore as store

    return store.get_plugin_config_dir() / CONFIG_FILENAME


def _comment_block(text: str) -> str:
    return "".join(f"#   {line}\n" for line in text.splitlines())


def render_config_yaml() -> str:
    """生成带中文注释的默认配置模板（首次加载直接落盘）。"""
    rubric_block = _comment_block(DEFAULT_EVALUATION_RUBRIC)
    outbound_block = _comment_block(DEFAULT_OUTBOUND_REVIEW_RUBRIC)
    return (
        "# nonebot-plugin-acp-judge 配置（首次加载自动生成，可直接编辑）\n"
        "#\n"
        "# 本插件挂载独立 OpenAI 兼容按量 API 小模型，承担三项轻量群聊决策：\n"
        "# 1. 智能插话判定（未开窗时判断是否值得唤醒主插件插话）\n"
        "# 2. 群聊出站外审（主插件发群消息前外审，可阻断或顺带退窗，超时自动 fail-open 放行）\n"
        "# 3. 活跃窗口退窗判定（活跃窗内话题偏离或冷场时主动要求主插件退窗）\n"
        "#\n"
        f"# API Key 建议用环境变量 {API_KEY_ENV} 注入，优先级高于本文件的 api_key。\n"
        f"# 配置文件路径可用环境变量 {CONFIG_PATH_ENV} 指向别处。\n"
        "\n"
        "enabled: true\n"
        "interject_enabled: true         # 智能插话判定开关\n"
        "outbound_review_enabled: true   # 群聊出站外审开关\n"
        "active_exit_enabled: true       # 活跃窗口主动退窗开关\n"
        "\n"
        "# OpenAI 兼容按量 API（仅 API Key 方式，纯文本首行动作词契约，不使用 JSON）\n"
        'api_base_url: "https://api.openai.com/v1"\n'
        'api_key: ""\n'
        'model: ""\n'
        'reasoning_effort: "low"          # 推理等级；不需要时设 "" 可跳过上送\n'
        "request_timeout_sec: 12.0\n"
        "outbound_review_timeout_sec: 3.5 # 外审单次请求上限，建议低于主插件 4.0s 超时\n"
        "max_output_tokens: 512\n"
        "temperature: 0.2\n"
        "\n"
        "# 追加滑窗上下文（前缀缓存友好：未触发截断时历史前缀逐字节不变）\n"
        "context_max_tokens: 6000     # 滑窗总量上限，超过即从头部裁剪\n"
        "context_keep_tokens: 2000    # 截断后保留的最近预算，必须严格小于上限\n"
        "context_idle_trim_sec: 900   # 静默超过该秒数，下次判定前先裁到最近预算\n"
        "\n"
        "# 攒批、节流与冷却\n"
        "batch_message_threshold: 5   # 攒够多少条新消息立即判定\n"
        "batch_debounce_sec: 8.0      # 未攒够时，静默多少秒后判定\n"
        "min_judge_interval_sec: 15.0 # 同一群两次判定的最小间隔\n"
        "interject_cooldown_sec: 180.0 # 交棒插话成功后的冷却\n"
        "min_meaningful_chars: 4      # 去掉媒体占位与空白后的最少有效字数\n"
        "recent_fetch_limit: 30       # 每次从主插件读取的近期消息上限\n"
        "\n"
        "# 群范围：默认跟随主插件白名单；enabled_groups 非空时只在这些群启用\n"
        "enabled_groups: []           # 支持裸群号或 adapter:群号\n"
        "disabled_groups: []          # 始终排除\n"
        "\n"
        "# 极简系统提示词素材（保持固定不变才能吃满前缀缓存）\n"
        'bot_persona_hint: ""         # 可选一句话，说明机器人称呼与群内角色\n'
        "\n"
        "# 入场插话与退场退窗共用评估表：\n"
        "#   留空 = 使用下面这份内置默认评估表；\n"
        "#   填写非空文本 = 完整覆盖默认评估表（固定纯文本输出契约不受影响）。\n"
        "# 内置默认评估表如下，可参照修改后整段粘贴覆盖：\n"
        f"{rubric_block}"
        'evaluation_rubric: ""\n'
        "\n"
        "# 群聊出站外审评估表（独立于插话／退窗表；留空用内置默认，非空覆盖）：\n"
        f"{outbound_block}"
        'outbound_review_rubric: ""\n'
        "\n"
        "# 高级选项：非空时完整替换整段默认系统提示词，一般优先改上方两份评估表\n"
        'system_prompt_override: ""\n'
    )


def _as_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
    return default


def _as_float(value: object, default: float, *, minimum: float | None = None) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if minimum is not None and number < minimum:
        return minimum
    return number


def _as_int(value: object, default: int, *, minimum: int | None = None) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if minimum is not None and number < minimum:
        return minimum
    return number


def _as_str(value: object, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _as_str_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple, set)):
        return ()
    entries: list[str] = []
    for item in value:
        text = _as_str(item).strip()
        if text and text not in entries:
            entries.append(text)
    return tuple(entries)


def clamp_context_tokens(max_tokens: int, keep_tokens: int) -> tuple[int, int]:
    """滑窗预算防呆：上限不低于 512，保留预算不低于 256 且严格小于上限。

    非法组合把保留预算钳到 ``min(keep, max // 2)`` 并记 WARNING，
    保证“先截断再追加”的预算关系永远成立。
    """
    max_tokens = max(MIN_CONTEXT_MAX_TOKENS, int(max_tokens))
    keep_tokens = max(MIN_CONTEXT_KEEP_TOKENS, int(keep_tokens))
    if keep_tokens >= max_tokens:
        clamped = min(keep_tokens, max_tokens // 2)
        clamped = max(MIN_CONTEXT_KEEP_TOKENS, clamped)
        logger.warning(
            f"[acp-judge] context_keep_tokens={keep_tokens} 不小于 "
            f"context_max_tokens={max_tokens}，已钳位为 {clamped}"
        )
        keep_tokens = clamped
    return max_tokens, keep_tokens


def parse_config(doc: dict, *, api_key_override: str | None = None) -> JudgeConfig:
    """把 YAML 顶层映射解析成配置快照（缺项/坏项一律回落到默认值）。"""
    if not isinstance(doc, dict):
        doc = {}
    max_tokens, keep_tokens = clamp_context_tokens(
        _as_int(doc.get("context_max_tokens"), 6000, minimum=MIN_CONTEXT_MAX_TOKENS),
        _as_int(doc.get("context_keep_tokens"), 2000, minimum=MIN_CONTEXT_KEEP_TOKENS),
    )
    api_key = (api_key_override or "").strip() or _as_str(doc.get("api_key"), "").strip()
    return JudgeConfig(
        enabled=_as_bool(doc.get("enabled"), True),
        interject_enabled=_as_bool(doc.get("interject_enabled"), True),
        outbound_review_enabled=_as_bool(doc.get("outbound_review_enabled"), True),
        active_exit_enabled=_as_bool(doc.get("active_exit_enabled"), True),
        api_base_url=_as_str(doc.get("api_base_url"), DEFAULT_API_BASE_URL).strip()
        or DEFAULT_API_BASE_URL,
        api_key=api_key,
        model=_as_str(doc.get("model"), "").strip(),
        reasoning_effort=_as_str(doc.get("reasoning_effort"), "low").strip().lower(),
        request_timeout_sec=_as_float(doc.get("request_timeout_sec"), 12.0, minimum=0.1),
        outbound_review_timeout_sec=_as_float(
            doc.get("outbound_review_timeout_sec"), 3.5, minimum=0.2
        ),
        max_output_tokens=_as_int(doc.get("max_output_tokens"), 512, minimum=1),
        temperature=_as_float(doc.get("temperature"), 0.2),
        context_max_tokens=max_tokens,
        context_keep_tokens=keep_tokens,
        context_idle_trim_sec=_as_float(
            doc.get("context_idle_trim_sec"), 900.0, minimum=0.0
        ),
        batch_message_threshold=_as_int(doc.get("batch_message_threshold"), 5, minimum=1),
        batch_debounce_sec=_as_float(doc.get("batch_debounce_sec"), 8.0, minimum=0.0),
        min_judge_interval_sec=_as_float(
            doc.get("min_judge_interval_sec"), 15.0, minimum=0.0
        ),
        interject_cooldown_sec=_as_float(
            doc.get("interject_cooldown_sec"), 180.0, minimum=0.0
        ),
        min_meaningful_chars=_as_int(doc.get("min_meaningful_chars"), 4, minimum=0),
        recent_fetch_limit=_as_int(doc.get("recent_fetch_limit"), 30, minimum=1),
        enabled_groups=_as_str_tuple(doc.get("enabled_groups")),
        disabled_groups=_as_str_tuple(doc.get("disabled_groups")),
        bot_persona_hint=_as_str(doc.get("bot_persona_hint"), "").strip(),
        evaluation_rubric=_as_str(doc.get("evaluation_rubric"), ""),
        outbound_review_rubric=_as_str(doc.get("outbound_review_rubric"), ""),
        system_prompt_override=_as_str(doc.get("system_prompt_override"), ""),
    )


def load_config(
    path: str | os.PathLike[str] | None = None,
    *,
    write_default: bool = True,
) -> JudgeConfig:
    """加载配置；缺档时按需写出默认模板，坏档退回全默认。

    任何读取/解析异常都只记 WARNING 并返回默认配置（默认无 api_key，
    于是插件静默待机），绝不把异常抛给 NoneBot 事件循环。
    """
    config_path = resolve_config_path(path)
    try:
        if not config_path.exists():
            if write_default:
                config_path.parent.mkdir(parents=True, exist_ok=True)
                config_path.write_text(render_config_yaml(), encoding="utf-8")
                logger.info(f"[acp-judge] 已生成默认配置模板 {config_path}")
            return parse_config(
                {}, api_key_override=os.environ.get(API_KEY_ENV, "")
            )
        raw = config_path.read_text(encoding="utf-8")
        doc = yaml.safe_load(raw) or {}
        if not isinstance(doc, dict):
            logger.warning(f"[acp-judge] 配置顶层不是映射，按默认值处理 {config_path}")
            doc = {}
        return parse_config(doc, api_key_override=os.environ.get(API_KEY_ENV, ""))
    except Exception as exc:  # noqa: BLE001 - 配置坏档必须降级而不是炸插件
        logger.warning(f"[acp-judge] 配置加载失败，按默认值待机 {config_path}: {exc}")
        return parse_config({}, api_key_override=os.environ.get(API_KEY_ENV, ""))
