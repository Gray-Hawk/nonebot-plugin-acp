# 附属审查与插话插件（`nonebot-plugin-acp-judge`）

源码目录：[nonebot-plugin-acp-judge/](../nonebot-plugin-acp-judge/)。

`nonebot-plugin-acp-judge` 是一个面向群聊的轻量附属 NoneBot2 插件。它接入一个独立的 OpenAI 兼容按量 API，替主插件分担三项群聊快速判断：

1. **智能插话**：没开窗时旁听群聊，觉得值得搭话再唤醒主插件。
2. **出站外审**：主插件往群里发消息前快速过一遍，可放行、拦截或顺手关窗；超时或出错默认放行，不卡正常聊天。
3. **主动退窗**：活跃窗口内如果话题转开或冷场，主动帮主插件结束本轮监听。

> 主插件如果接的是个人订阅制 CLI 账号，建议把群聊旁听交给本插件，用便宜的按量小模型做筛选，确认要回复再交给主模型，避免主账号高频轮询。详见 [CONFIGURATION.md](CONFIGURATION.md#2-定时巡查缓存保活与个人订阅账号风险)。

## 特点

- 独立走 API Key 的 `chat/completions` 接口，与主插件的 ACP 后端解耦。
- 未配置 `api_key`、`model` 或 `api_base_url` 时自动待机，零外网请求、零额外延迟。
- 纯表情回复直接放行，不烧外审请求；外审并发读取群上下文快照，不阻塞出站发送。

## 安装

先装好主插件 `nonebot-plugin-acp`，再安装本插件：

```bash
# 直接从 GitHub 安装子目录包
pip install "git+https://github.com/Gray-Hawk/nonebot-plugin-acp.git#subdirectory=nonebot-plugin-acp-judge"

# 或在本地克隆仓库根目录安装
pip install ./nonebot-plugin-acp-judge
```

在 NoneBot2 项目的 `pyproject.toml` 的 `[tool.nonebot.plugins]` 中同时登记 `nonebot_plugin_acp` 和 `nonebot_plugin_acp_judge`（或用 `nonebot.load_plugin` 依次加载，主插件需先启用）。

## 配置

配置文件按以下顺序查找：

1. 环境变量 `ACP_JUDGE_CONFIG_PATH` 指定的路径。
2. 默认落在 `nonebot-plugin-localstore` 插件配置目录下的 `judge_config.yaml`，首次启动会自动生成带中文注释的模板（范本见 [judge_config.example.yaml](../nonebot-plugin-acp-judge/judge_config.example.yaml)）。

API Key 支持通过环境变量 `ACP_JUDGE_API_KEY` 注入（优先级高于 YAML 中的 `api_key`），推荐这样避免把密钥写进配置文件：

```bash
export ACP_JUDGE_API_KEY="按量接口的 Key"
```

常用配置项：

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 总开关；关闭后静默待机并撤下外审回调 |
| `interject_enabled` | `true` | 智能插话开关 |
| `outbound_review_enabled` | `true` | 群聊出站外审开关 |
| `active_exit_enabled` | `true` | 活跃窗口主动退窗开关 |
| `api_base_url` | OpenAI 兼容根地址 | 接口根地址，会自动拼接 `/chat/completions` |
| `model` | 空 | 判定用的模型名；留空即待机 |
| `reasoning_effort` | `low` | 推理等级（解析时去空格转小写）；设 `""` 可跳过上送 |
| `request_timeout_sec` | `12.0` | 插话与退窗请求超时（秒） |
| `outbound_review_timeout_sec` | `3.5` | 出站外审超时（秒，建议低于主插件 4.0 秒放行上限） |
| `max_output_tokens` | `256` | 判定回复最大输出 token（部分接口会将推理 token 计入该上限） |
| `context_max_tokens` | `6000` | 单群滑窗上限，超出后从头部裁剪 |
| `context_keep_tokens` | `2000` | 裁剪后保留的预算，须小于上限 |
| `context_idle_trim_sec` | `900` | 群内静默超过该秒数后，下次判定前先裁到保留预算 |
| `batch_message_threshold` | `5` | 攒够多少条新消息立即触发判定 |
| `batch_debounce_sec` | `8.0` | 未攒够时静默多少秒后判定（有新消息重置） |
| `min_judge_interval_sec` | `15.0` | 同群两次判定的最小间隔 |
| `interject_cooldown_sec` | `180.0` | 成功交棒插话后的冷却时间 |
| `min_meaningful_chars` | `4` | 去掉媒体占位与空白后的最少有效字数 |
| `recent_fetch_limit` | `30` | 每次从主插件拉取的近期消息上限 |
| `enabled_groups` | `[]` | 非空时只在列表内群启用，支持裸群号或 `adapter:群号` |
| `disabled_groups` | `[]` | 强制排除的群，优先级高于 `enabled_groups` |
| `bot_persona_hint` | 空 | 可选一句话，告诉小模型机器人的称呼与群内定位 |
| `evaluation_rubric` | 空 | 自定义插话与退窗判断标准；留空用内置默认 |
| `outbound_review_rubric` | 空 | 自定义出站外审标准；留空用内置默认 |
| `system_prompt_override` | 空 | 高级项，非空时整段替换系统提示词 |

防呆限制：`context_max_tokens` 下限为 `512`，`context_keep_tokens` 下限为 `256` 且必须小于上限；配错时会自动修正为 `min(keep, max // 2)` 并打 `WARNING` 日志。

## 测试

在主仓库根目录执行（全离线，不发外网请求）：

```bash
PYTHONPATH="nonebot-plugin-acp-judge:." python -B -m unittest discover -s nonebot-plugin-acp-judge/tests -t nonebot-plugin-acp-judge/tests -v
```

## 许可

与主仓库一致，采用 MIT 许可证，见 [LICENSE](../LICENSE)。
