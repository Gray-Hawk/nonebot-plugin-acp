# 附属审查与插话插件（`nonebot-plugin-acp-judge`）

源码目录：[plugins/nonebot-plugin-acp-judge/](../plugins/nonebot-plugin-acp-judge/)。

`nonebot-plugin-acp-judge` 是面向群聊的超轻量附属 NoneBot2 插件。它挂载一个独立的 OpenAI 兼容按量 API Key，通过主插件 `nonebot_plugin_acp.bridge_api` 公开桥接层承担三项轻量群聊决策：

1. **智能插话判定**：未开窗时旁听群聊，判断是否值得唤醒主插件插一句话。
2. **群聊出站外审**：主插件发送群聊回复前交由独立小模型快速外审，可放行、阻断和／或顺带退窗；超时或异常一律 fail-open 放行。
3. **活跃窗口主动退窗**：主插件处于活跃窗口时，群内话题偏离或冷场后主动调用主插件退窗原语结束监听。

> 若主插件连接的是个人订阅制 CLI 后端（不适合开启内置定时巡查），推荐把群聊旁听判断外置到本插件，用独立按量小模型接口承担高频筛选，仅在确认需要参与时再交棒主插件。详见 [CONFIGURATION.md](CONFIGURATION.md#2-定时巡查缓存保活与个人订阅账号风险)。

## 设计边界

- **零 JSON、零 tools 的纯文本契约**：回复固定为两行纯文本（第一行只写当前模式允许的英文动作词，第二行写一句简短理由），避免小模型拼坏 JSON 信封，也避免动态切换 `tools` 击穿前缀缓存。
- **三模式共享前缀缓存**：插话判定（`INTERJECT`／`SILENT`）、出站外审（`ALLOW`／`ALLOW_EXIT`／`BLOCK`／`BLOCK_EXIT`）、退窗判定（`KEEP`／`EXIT`）共享同一份固定系统提示词与每群独立追加滑窗，后端按当前模式做白名单校验。
- 只用 API Key 方式的 `chat/completions`，不碰订阅、OAuth 与 ACP。
- 不依赖外部 tokenizer：token 估算纯 Python 实现，非 ASCII 字符按 1.0、ASCII 字符按 0.3，叠加每条消息固定 6 token 的封装开销并向上取整。
- 未配置 `api_key`、`model` 或 `api_base_url` 时静默待机：不注册外审回调、零外网请求、零额外延迟。

## 安装

先安装主插件 `nonebot-plugin-acp`，再从本仓库子目录安装本插件：

```bash
# 直接从 GitHub 安装子目录包
pip install "git+https://github.com/Gray-Hawk/nonebot-plugin-acp.git#subdirectory=plugins/nonebot-plugin-acp-judge"

# 或在本地克隆仓库根目录安装
pip install ./plugins/nonebot-plugin-acp-judge
```

在 NoneBot2 项目中同时启用主插件与本插件（在 `pyproject.toml` 的 `[tool.nonebot.plugins]` 中登记 `nonebot_plugin_acp_judge`，或通过 `nonebot.load_plugin("nonebot_plugin_acp_judge")` 加载）。主插件必须先启用，本插件通过它的公开桥接层查询群态、交棒插话、执行出站外审与主动退窗。

## 配置

配置文件路径：

1. 环境变量 `ACP_JUDGE_CONFIG_PATH` 指向的路径；
2. 否则落在 `nonebot-plugin-localstore` 的插件配置目录下的 `judge_config.yaml`，首次加载自动写出带中文注释的默认模板（与示例文件 [judge_config.example.yaml](../plugins/nonebot-plugin-acp-judge/judge_config.example.yaml) 完全一致）。

API Key 优先级：环境变量 `ACP_JUDGE_API_KEY` 高于 YAML 里的 `api_key`，生产环境推荐用环境变量注入，避免明文写入配置文件：

```bash
export ACP_JUDGE_API_KEY="按量接口的 Key"
```

主要配置项（完整说明见 [judge_config.example.yaml](../plugins/nonebot-plugin-acp-judge/judge_config.example.yaml)）：

| 键 | 默认值 | 含义 |
| --- | --- | --- |
| `enabled` | `true` | 总开关；关闭后插件静默待机且注销外审回调 |
| `interject_enabled` | `true` | 智能插话判定开关 |
| `outbound_review_enabled` | `true` | 群聊出站外审开关 |
| `active_exit_enabled` | `true` | 活跃窗口主动退窗判定开关 |
| `api_base_url` | OpenAI 兼容根地址 | 判定接口根地址，末尾拼接 `/chat/completions` |
| `model` | 空 | 判定模型名；留空即待机 |
| `request_timeout_sec` | `12.0` | 插话／退窗判定请求超时（秒） |
| `outbound_review_timeout_sec` | `3.5` | 出站外审单次超时（秒，建议低于主插件 4.0s fail-open 上限） |
| `max_output_tokens` | `80` | 判定最大输出 token |
| `context_max_tokens` | `6000` | 每群滑窗总量上限，超过即从头部裁剪 |
| `context_keep_tokens` | `2000` | 截断后保留的最近预算，必须严格小于上限 |
| `context_idle_trim_sec` | `900` | 静默超过该秒数，下次判定前先裁到最近预算 |
| `batch_message_threshold` | `5` | 攒够多少条新消息立即判定 |
| `batch_debounce_sec` | `8.0` | 未攒够时静默多少秒后判定（每条新消息都会重置） |
| `min_judge_interval_sec` | `15.0` | 同一群两次判定的最小间隔 |
| `interject_cooldown_sec` | `180.0` | 交棒插话成功后的冷却 |
| `min_meaningful_chars` | `4` | 去掉媒体占位与空白后的最少有效字数 |
| `recent_fetch_limit` | `30` | 每次从主插件读取的近期消息上限 |
| `enabled_groups` | `[]` | 非空时只在这些群启用，支持裸群号或 `adapter:群号` |
| `disabled_groups` | `[]` | 始终排除，优先级高于 `enabled_groups` |
| `bot_persona_hint` | 空 | 可选一句话，说明机器人称呼与群内角色 |
| `evaluation_rubric` | 空 | 入场插话与退场退窗共用评估表；留空用内置默认表，非空完整覆盖 |
| `outbound_review_rubric` | 空 | 出站外审独立评估表；留空用内置默认表，非空完整覆盖 |
| `system_prompt_override` | 空 | 高级选项，非空时完整替换整段系统提示词 |

防呆规则：`context_max_tokens` 下限为 `512`，`context_keep_tokens` 下限为 `256` 且必须严格小于上限；非法组合自动钳位为 `min(keep, max // 2)` 并记 `WARNING`。

## 动作契约与防错机制

- **模式标签**：每轮用户输入首行自动附加 `[模式:插话判定]`、`[模式:出站外审]` 或 `[模式:退窗判定]`。
- **首行动作词白名单**：只接受当前模式允许的动作词（也兼容 `ACTION: 理由`／`ACTION：理由` 写法），跨模式越权词或夹带自然语言前缀的回复一律拒绝并走安全兜底：
  - 插话判定兜底：保持静默（不触发插话）；
  - 出站外审兜底：fail-open 放行（不阻断、不退窗）；
  - 退窗判定兜底：保持留窗（不误关窗）。
- **纯表情零开销放行**：外审收到无正文的纯表情出站时直接放行，不发起请求。
- **外审无锁等待**：若该群滑窗正被定时判定持锁，外审直接读取快照并发判定，避免拖慢出站响应。

## 测试

在主仓库根目录下执行（全离线，使用 `httpx.MockTransport` 与桥接替身，不发起任何外网请求）：

```bash
PYTHONPATH="plugins/nonebot-plugin-acp-judge:." python -B -m unittest discover -s plugins/nonebot-plugin-acp-judge/tests -t plugins/nonebot-plugin-acp-judge/tests -v
```

## 许可

与主仓库一致，采用 MIT 许可证，见 [LICENSE](../LICENSE)。
