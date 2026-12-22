"""nonebot-plugin-acp-judge：群聊智能插话、出站外审与主动退窗附属插件。

挂载独立 OpenAI 兼容按量 API 小模型，通过主插件公开桥接层
``nonebot_plugin_acp.bridge_api`` 承担三项轻量群聊决策：
1. 智能插话判定（未开窗时判断 ``INTERJECT``／``SILENT``）；
2. 群聊出站外审（主插件群发消息前外审 ``ALLOW``／``ALLOW_EXIT``／``BLOCK``／``BLOCK_EXIT``）；
3. 活跃窗口退窗判定（活跃窗内判断 ``KEEP``／``EXIT``，必要时主动退窗）。

全程采用纯文本首行动作词契约（零 JSON、零 tools），三类决策共享同一份固定系统提示词
与每群独立追加滑窗以最大化上游前缀缓存命中率。未配置 api_key／model／api_base_url 时
静默待机、不注册外审回调、零外网请求、零开销。
"""

from __future__ import annotations

from nonebot import get_driver, on_message, require
from nonebot.adapters import Bot, Event
from nonebot.plugin import PluginMetadata

if "__plugin__" in globals():
    require("nonebot_plugin_alconna")
    require("nonebot_plugin_localstore")
    require("nonebot_plugin_acp")

from .config import load_config
from .scheduler import JudgeScheduler, resolve_adapter_name

__plugin_meta__ = PluginMetadata(
    name="nonebot-plugin-acp-judge",
    description="群聊小模型旁听与外审：智能插话判定、出站外审阻断与活跃窗口主动退窗",
    usage=(
        "安装本插件并在配置中填好 api_base_url／model／API Key 即生效；"
        "未配置时静默待机。详见 README。"
    ),
    type="application",
    homepage="",
    config=None,
    supported_adapters=None,
)

judge_scheduler = JudgeScheduler(config_loader=load_config)


def extract_group_id(bot: Bot, event: Event) -> str | None:
    """跨适配器提取群号：优先 alconna Target（兼容 Milky／OneBot），次选 event.group_id。"""
    try:
        import nonebot_plugin_alconna as alconna

        target = alconna.get_target(event=event, bot=bot)
        if target is not None:
            return None if target.private else (str(target.id) if target.id else None)
    except Exception:  # noqa: BLE001 - 无 alconna 上下文时退回属性探测
        pass
    gid = getattr(event, "group_id", None)
    if gid is not None:
        return str(gid)
    # 兜底支持 Milky 群消息事件（message_scene == "group" 且 data.peer_id 为群号）
    data = getattr(event, "data", None)
    if data is not None and getattr(data, "message_scene", None) == "group":
        peer_id = getattr(data, "peer_id", None)
        if peer_id is not None:
            return str(peer_id)
    return None


_driver = get_driver()


@_driver.on_startup
async def _startup_interject() -> None:
    from nonebot import logger

    judge_scheduler.sync_outbound_reviewer()
    logger.info(f"[acp-judge] {judge_scheduler.status_line()}")


@_driver.on_shutdown
async def _shutdown_scheduler() -> None:
    await judge_scheduler.aclose()


matcher = on_message(priority=95, block=False)


@matcher.handle()
async def _record_group_message(bot: Bot, event: Event) -> None:
    """只记账与排定时器；任何异常都吞掉，绝不阻塞主插件的事件处理。"""
    try:
        group_id = extract_group_id(bot, event)
        if not group_id:
            return
        user_id = str(getattr(event, "user_id", "") or event.get_user_id())
        is_bot = user_id == str(getattr(bot, "self_id", ""))
        adapter = resolve_adapter_name(bot)
        await judge_scheduler.observe(
            adapter=adapter, group_id=group_id, is_bot=is_bot, user_id=user_id
        )
    except Exception as exc:  # noqa: BLE001 - 附属插件不得干扰主插件聊天
        from nonebot import logger

        logger.warning(
            f"[acp-judge] 群消息记账跳过: {type(exc).__name__}: {exc}"
        )
