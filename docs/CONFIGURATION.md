# nonebot-plugin-acp 配置与运维手册

本文档提供 `nonebot-plugin-acp` 的全量配置说明、后端对接范本、定时巡查与订阅账号合规指南、三层审批、反向 MCP 扩展工具、长期记忆管理以及旧版迁移与排障指引。

首次配置推荐直接使用内置向导与只读体检工具：

```bash
nb-acp           # 交互式配置向导（支持 --dry-run 仅预览）
nb-acp check     # 只读检查 .env、pyproject.toml 与 YAML 一致性
```

---

## 目录

1. [ACP 后端配置（.env）](#1-acp-后端配置env)
2. [定时巡查、缓存保活与个人订阅账号风险](#2-定时巡查缓存保活与个人订阅账号风险)
3. [全量配置文件地图与热重载边界](#3-全量配置文件地图与热重载边界)
4. [闲置自动压缩、清理换代与私聊豁免](#4-闲置自动压缩清理换代与私聊豁免)
5. [群聊触发、活跃窗口、身份标签与结构化 @](#5-群聊触发活跃窗口身份标签与结构化-)
6. [三层工具审批（L1／L2／L3）](#6-三层工具审批l1l2l3)
7. [反向 MCP Server 与可选扩展工具集](#7-反向-mcp-server-与可选扩展工具集)
8. [长期向量记忆与 agent-memory CLI](#8-长期向量记忆与-agent-memory-cli)
9. [本地媒体白名单与可选后台任务源](#9-本地媒体白名单与可选后台任务源)
10. [从旧包名冷迁移与常见问题排查](#10-从旧包名冷迁移与常见问题排查)

---

## 1. ACP 后端配置（`.env`）

所有启动期配置项均使用 `AGENT_` 前缀环境变量（完整范本见 [.env.example](../.env.example)，校验规则见 [config.py](../nonebot_plugin_acp/config.py)），修改后须重启 NoneBot2 生效。`AGENT_ACP_BACKEND` 为必填项，不支持缺省值，三选一：

### 1.1 `standard_stdio`（推荐用于标准 ACP v2／v1 本地子进程）

需安装 `[acp-stdio]` extra。通过无 shell 方式直接拉起本地子进程：

- `AGENT_ACP_ARGV`：JSON 字符串数组，首项须为可执行文件绝对路径。
- `AGENT_ACP_CWD`：绝对路径，同时作为子进程工作目录与 ACP 会话 `cwd`。
- `AGENT_ACP_ENV`：可选 JSON 键值映射；子进程不继承 NoneBot 进程完整环境（仅提供最小 `PATH`/`LANG` 及本项覆盖），建议为 Agent 分配独立的 `HOME` 与工作区。
- `AGENT_ACP_URL` 与 `AGENT_ACP_BEARER` 必须留空。

握手优先协商 ACP v2 Preview；仅在对端显式选择 v1 时另起新进程按 v1 握手，不会在执行中途报错后降级重放。最小示例（以搭配 `harness_plugins/dsh-acp-v2-nb` 的 DSH 为例）：

```dotenv
AGENT_ACP_BACKEND=standard_stdio
AGENT_ACP_ARGV='["/path/to/dsh", "--profile", "acp"]'
AGENT_ACP_CWD=/path/to/agent-workspace
AGENT_ACP_ENV='{"HOME":"/path/to/agent-home"}'
AGENT_ACP_MODEL=
```

### 1.2 `agy_stdio`（官方 Antigravity CLI 独立适配器）

通过独立可拆卸适配器直接调用官方 `agy acp` 进程，无需任何对端外挂插件：

- 基础对话、多模态图片、取消与斜杠命令走官方 ACP v1；系统提示词走官方 `_meta.antigravity.systemPrompt.append` 并在进程重启后自动重挂；逐轮动态上下文按能力协商自动走轻量化附加文本块降级。
- `AGENT_ACP_ARGV` 形如 `["/path/to/agy", "acp", "--process-per-session"]`，如需指定自定义人格代理可追加 `"--agent", "<name>"`（后台辅助任务如记忆抽取与 L2 审批会自动剥离 `--agent`）。
- 终端沙箱未传参时遵循 AGY 自身 settings，可显式传入 `"--sandbox"` 或 `"--sandbox=false"` 覆盖；`"--dangerously-skip-permissions"` 为高风险免审批参数，请慎用。
- 禁止同时设置 `AGENT_ACP_URL`、`AGENT_ACP_BEARER` 或 `AGENT_ACP_ELICITATION_FORM=true`。

```dotenv
AGENT_ACP_BACKEND=agy_stdio
AGENT_ACP_ARGV='["/path/to/agy", "acp", "--process-per-session"]'
AGENT_ACP_CWD=/path/to/agy-workspace
AGENT_ACP_MODEL=
```

### 1.3 `standard`（ACP v2 WebSocket 服务）

连接提供标准 ACP v2 Preview 的 WebSocket `/acp` 端点（例如已安装 `harness_plugins/hermes-acp-v2-nb` 的 Hermes 网关）：

- 本机回环（`127.0.0.1` / `localhost` / `::1`）允许 `ws://` 且 `AGENT_ACP_BEARER` 可留空；
- 远程主机强制要求 `wss://` 且必须填写 `AGENT_ACP_BEARER`。

```dotenv
AGENT_ACP_BACKEND=standard
AGENT_ACP_URL=ws://127.0.0.1:8080/acp
AGENT_ACP_BEARER=
AGENT_ACP_CWD=/path/to/agent-workspace
```

### 1.4 通用模型与兼容开关

- `AGENT_ACP_MODEL`：可选主会话模型标识，留空跟随对端默认；单列表后端填模型名，分组后端填 `提供商/模型`。
- `AGENT_AUX_MODEL`：可选内部辅助轻量模型标识，供长期记忆后台抽取与 L2 智能审批共用；留空跟随对端默认。
- `AGENT_ACP_COMPAT_MODE` / `AGENT_ACP_COMPAT_INCLUDE`：当对端未广告 `io.nonebot.acp/turnContext` v1 扩展时，动态上下文自动降级为独立文本块；设为 `true` 可强制走文本模式，并按需裁剪附加段落（`memory`、`recentReferences`、`taskNotes`、`pinnedTasks`）。

---

## 2. 定时巡查、缓存保活与个人订阅账号风险

> 本节为部署前必读项，尤其适用于通过**个人订阅制 CLI 账号**接入的用户。

### 2.1 为什么巡查与保活全部默认关闭

插件在 `chat_config.yaml` 中保留了三类“无用户直接触发也会唤醒模型”的功能，**三项缺省值全部为关闭**：

- `proactive_interval_sec: 0`（T2 群聊定时隐性巡查）
- `session_cache_keepalive_sec: 0`（闲置定时发送静默保活以维持上游前缀缓存）
- `greet_on_join: false`（新成员入群时自动唤醒模型生成欢迎语）

这些机制本身面向按量付费 API 或自托管模型设计，但与**个人订阅制 CLI 账号**存在两项核心冲突：

1. **自动化轮询风控风险**：多数个人订阅制 CLI 产品面向“真人在场交互”定位，其服务条款通常限制或禁止无人值守的周期性自动轮询（automated polling / cron sweep）。开启 T2 定时巡查或定时保活后，即使没有任何人 `@` 机器人，定时器也会每隔固定分钟数向后端发送合成请求，呈现明显的机器定时特征。
2. **滚动配额隐形消耗**：个人订阅往往采用滚动时间窗口限额（例如按数小时或每周计频），开启定时巡查扫群会在主人不知情的情况下持续消耗宝贵的交互配额，导致真正需要处理任务时提前撞上限流。

### 2.2 按后端类型的推荐实践

| 后端计费与账号形态 | T2 定时巡查与保活 | 群聊旁听插话建议 | 开放范围建议 |
| --- | --- | --- | --- |
| **按量付费 API／自托管模型** | 可按需在指定群启用（建议在 `proactive_groups` 显式列出目标群号，避免空列表覆盖全部允许群） | 可使用内置 T2，或挂载独立小模型附属插件 [nonebot-plugin-acp-judge](JUDGE_PLUGIN.md) 控本 | 按需通过 `allow_groups` 与 `allow_users` 控制 |
| **常规个人订阅制 CLI** | **强烈建议保持 `0`（关闭）**，全部交由人类显式 `@`／引用／私聊触发 | 如确需群聊旁听判断，建议把旁听环节外置到独立按量 API 的 [nonebot-plugin-acp-judge](JUDGE_PLUGIN.md)，避免定时轮询主订阅账号 | 请严格核对对应服务商最新服务条款后自行设定范围 |
| **明确要求“单人独占”的特定个人订阅**（如部分面向个人订阅的 Gemini／Antigravity 条款限制） | **必须保持 `0`（关闭）** | 不应向多人群聊开放 | **开启 `gemini_strict_mode: true`** 并在 `user_lists.yaml` 显式填写 `master_users` |

### 2.3 关于 `gemini_strict_mode` 的专项澄清

部分特定个人订阅体系明确要求服务仅限订阅者本人独占使用、不得向多人共享或用于群聊机器人。为此，本插件专门保留了 `chat_config.yaml` 中的 `gemini_strict_mode` 开关（默认 `false`，修改后需重启 NoneBot2 生效）：

- 开启 `gemini_strict_mode: true` 后，入站消息、命令、通知、主动巡查与统一闲置扫描采用同一严格口径：**仅放行 `user_lists.yaml` 中显式列出的 `master_users` 本人私聊**。
- 所有群聊、管理员私聊（未列在 `master_users` 中）以及其他私聊一律静默丢弃，不会进入模型，也不发送任何回执。
- **重要防呆**：`gemini_strict_mode` 只认显式 `master_users`，不会回退读取 `admin_users`；若开启该开关却未填 `master_users`，机器人会拒绝所有消息（`nb-acp check` 会主动拦检此配置错误）。
- 本插件不对账号类型做强制猜判，也绝不内置任何绕过官方客户端或第三方逆向 OAuth 的方式；是否开启 `gemini_strict_mode` 及实际开放范围由部署者依据所购服务的最新条款自行配置与负责。

---

## 3. 全量配置文件地图与热重载边界

运行时配置文件默认存放在 `nonebot-plugin-localstore` 提供的插件数据目录（Linux 通常为 `~/.local/share/nonebot2/nonebot_plugin_acp/`）；若在 `.env` 设置了 `AGENT_PLUGIN_CUSTOM_DIR`，则统一落在该自定义目录下。

首次启动时会自动补齐核心 YAML 模板；管理员在聊天中执行 `/reload-config` 可热重载非启动期键（校验失败时自动保留上一次有效快照，不会中断服务）。

| 文件 | 职责 | 自动补齐 | 生效方式 |
| --- | --- | --- | --- |
| `.env`（范本 [.env.example](../.env.example)） | 后端类型、启动命令／URL、工作区、模型、MCP 监听、记忆开关与外部 Key | 否（用 `nb-acp` 生成） | 重启生效 |
| `chat_config.yaml`（范本 [chat_config.example.yaml](../chat_config.example.yaml)） | 触发模式、防抖节流、闲置压缩／清理、主动巡查、`gemini_strict_mode` | 是 | 热重载（`gemini_strict_mode`、`active_session_ttl_sec` 需重启） |
| `user_lists.yaml`（范本 [user_lists.example.yaml](../user_lists.example.yaml)） | 白名单、群黑名单、已知 bot、`admin_users` 与 `master_users` | 是 | 热重载 |
| `misc_config.yaml`（范本 [misc_config.example.yaml](../misc_config.example.yaml)） | 文本截断、单条长度、群档案开关、表情库开关、`bot_name` 指令前缀 | 是 | 热重载（`sticker_enabled` 等启动期项需重启） |
| `media_config.yaml`（范本 [media_config.example.yaml](../media_config.example.yaml)） | 图片内联／拉取压缩阶梯、动图抽帧上限、本地媒体白名单目录 | 是 | 热重载（缓存目录等需重启） |
| `approval_policy.yaml`（范本 [approval_policy.example.yaml](../approval_policy.example.yaml)） | L1／L2／L3 三层审批开关、只读白名单目录、L2 自定义自然语言规则 | 是 | 热重载 |
| `mcp_tools.yaml`（范本 [mcp_tools.example.yaml](../mcp_tools.example.yaml)） | 可选扩展 MCP 工具合集／单项选择列表 | 是 | 重启生效 |
| `wake_limits.yaml`（范本 [wake_limits.example.yaml](../wake_limits.example.yaml)） | 可选唤醒频率与额度限制 | 否（缺档用内置默认） | 热重载 |
| `feedback_rules.yaml`（范本 [feedback_rules.example.yaml](../feedback_rules.example.yaml)） | 可选反馈提示规则（须声明 `version: 2`） | 否（缺档用内置默认） | 热重载 |

---

## 4. 闲置自动压缩、清理换代与私聊豁免

插件内置统一的 60 秒闲置扫描器，会话最后活动时间与动作资格持久化在 `session_keys.db` 中，重启后原样恢复。三个内置闲置动作按固定优先级仲裁：**清理（`clear`）> 压缩（`compress`）> 保活（`keepalive`）**，每拍对单个会话最多执行一项。

### 4.1 推荐默认节奏（v0.1.0 起生效）

- **`session_auto_compress_sec: 900`（默认 15 分钟）**：会话闲置满 15 分钟后，若对端广告支持原生压缩命令，则触发一次单次压缩；压完自动解除本轮压缩资格，待下一次真实对话后再重新武装。紧凑默认可避免长上下文闲置冷掉后再冷启动冲爆全量前缀缓存，同时在压缩后自动触发一次长期记忆抽取。
- **`session_idle_reset_sec: 7200`（默认 2 小时）**：会话连续无活动满 2 小时后静默关闭并换代会话（本地不消耗主模型推理额度）。若启用了长期记忆且间隔大于 300 秒，会在清理前 5 分钟自动预刷一次长期记忆。
- **`session_cache_keepalive_sec: 0`（默认关闭）**：不发送定时保活。

### 4.2 保护长期私聊不被清理

`session_idle_reset_sec` 同时作用于群聊与私聊。如果你希望长期保留与机器人的主人私聊会话上下文，请将其加入 `chat_config.yaml` 的豁免名单（或在 `nb-acp` 向导第 4 步直接勾选）：

```yaml
session_idle_reset_exempt: ["private:10001"]
```

- 豁免名单精确区分 `private:<用户ID>` 与 `group:<群号>`，互不混用。
- 豁免名单以及管理命令 `/delay`、`/resume` 仅控制定时清理（`clear`），不影响定时压缩。

---

## 5. 群聊触发、活跃窗口、身份标签与结构化 `@`

### 5.1 触发与活跃窗口

- **私聊**：默认 `private_trigger: all`；改为 `allowlist` 时仅响应 `user_lists.yaml` 中 `allow_users` 的复合 ID（如 `milky:10001`）。
- **群聊**：默认 `group_trigger: keyword`，支持 `@`/引用机器人，或在消息本体中包含 `keywords` 子串（默认 `["/ai"]`，不要求句首，不扫引用与转发文本）；改为 `at` 时仅认 `@`/引用。
- **忽略前缀**：以 `ignore_prefix`（默认 `["."]`）开头的消息不触发对话。
- **滑动活跃窗口**：群内被唤起并回复后自动进入活跃窗口（默认滑动 TTL 300 秒，可通过 `active_session_ttl_sec` 调整，重启生效）。窗口内有新交互自动刷新倒计时；也可设置 `active_session_timeout_sec` 限制仅靠隐式发言续期的最长总时长。

### 5.2 动态身份栏与结构化 `@`

渲染聊天行时，插件严格依据运行时账号与名单动态标注身份，不采信用户昵称文本：

- 群聊五类身份标签：`[我]`（当前 `bot.self_id`）> `[其他BOT]`（`known_bots` 或其他 bot）> `[主人]` / `[管理员]` / `[普通用户]`。
- `[主人]` 是从 `admin_users` 子集内按可选 `master_users` 划分的展示标签（未设 `master_users` 时管理员均标 `[主人]`，显式设 `[]` 则均标 `[管理员]`）；权限判定始终以 `admin_users` 为准（但 `gemini_strict_mode` 例外，仅认显式 `master_users`）。
- `[有人@我]` 仅在群聊消息包含指向当前 `bot.self_id` 的结构化 `At` 段时出现；`@全体`、`@他人`、手打 `@` 文本或引用块内的历史 `@` 均不触发。
- 账号与群号复合键 `{adapter}:{id}` 按业务会话域互通（`onebotv11` / `onebotv12` / `milky` / `icqq` / `qqtpc` 互认；官方 QQ 与其他平台各自隔离）。

---

## 6. 三层工具审批（L1／L2／L3）

当 ACP 对端请求执行文件修改、命令运行或第三方工具调用时，插件按 `approval_policy.yaml` 逐层裁决：

1. **L1 机械规则**：自动放行明确的只读与安全沙箱目录访问（默认放行插件 `scratch/`、`media_allow_dirs` 以及 `read_allow_dirs`），并自动放行来自插件自身反向 MCP server 的已登记工具；对极窄高危毁灭性命令可强制保留人工确认。
2. **L2 智能审单（可选）**：当 `l2_enabled: true` 且可用独立辅助模型（复用 `AGENT_AUX_MODEL`）时，用独立上下文评估灰区操作并注入 `custom_rules` 自定义自然语言规则；超时、出错或输出非合法 JSON 一律 fail-closed 退回人工。
3. **L3 人工审批**：向同业务会话域私聊推送带真实操作详情（脱敏）的审批卡片（显式配置 `master_users` 时优先通知主人，否则通知 `admin_users`）。管理员回复：
   - `/allow #<序号>`、`/allow all`
   - `/deny #<序号>`、`/deny all`
   - 在 `standard_stdio` 协商到 ACP v1 且开启 `AGENT_ACP_ELICITATION_FORM=true` 时，管理员可在私聊中以 `/allow #<序号> <JSON 对象>` 应答非敏感交互表单。

---

## 7. 反向 MCP Server 与可选扩展工具集

在 `.env` 中设置 `AGENT_MCP_ENABLED=true` 后，插件在 `AGENT_MCP_HOST:AGENT_MCP_PORT`（默认 `127.0.0.1:8643`）启动内嵌 MCP Server，自动通过会话级 `mcpServers` 注入给对端 Agent。

- **13 个常驻核心聊天桥工具**：消息拉取、图文／文件／群文件读取、主动推送、独立发文件、撤回、戳一戳、活跃会话列表、本地表情库检索、回复控制与后台任务查询。
- **可选扩展工具集（`mcp_tools.yaml`，重启生效）**：
  - `vision_utils`（默认启用）：`inspect_image_region`（局部裁切、1～3 倍放大、脱敏 EXIF 与图片头摘要）与 `decode_qr_code`（二维码解码）。
  - `web_read`：`web_fetch`（安全网页正文抓取）。
  - `anime_media`：`booru_search`（Danbooru／Gelbooru 检索）与 `reverse_image_search`（SauceNAO／Google Vision 以图搜图）。
- 扩展工具所需的第三方外部凭据**禁止写入 YAML**，一律通过 `.env` 环境变量提供：`AGENT_MCP_GELBOORU_API_KEY`、`AGENT_MCP_GELBOORU_USER_ID`、`AGENT_MCP_SAUCENAO_API_KEY`、`AGENT_MCP_GOOGLE_VISION_API_KEY`。

---

## 8. 长期向量记忆与 `agent-memory` CLI

长期记忆默认关闭，需同时安装 `[memory]` extra 并在 `.env` 设置 `AGENT_MEMORY_ENABLED=true`（仅填写目录路径不会启用）。

- **存储与隔离**：权威事实存放在 SQLite，向量检索结合本地嵌入模型（默认 `BAAI/bge-small-zh-v1.5`，缓存落在 `<localstore 缓存目录>/fastembed`，按运行账号隔离）。默认各会话域严格隔离；设置 `AGENT_MEMORY_CROSS_SCOPE_ENABLED=true` 后，仅允许召回当前发言者本人名下标记为 `shareable` 的非隐私事实（`private` 零例外）。
- **召回与抽取**：每轮现场召回；协商到 `io.nonebot.acp/turnContext` v1 时走 `_meta`，否则走兼容文本块。抽取在独立 ACP 会话中进行（不继承聊天工具），且在累计消息达阈值、压缩后以及 T1 清理前 5 分钟自动触发：

| 协商结果 | 未指定 `AGENT_AUX_MODEL` | 已设置 `AGENT_AUX_MODEL` |
| --- | --- | --- |
| stdio v1，未广告 `session/close` | 跳过抽取 | 跳过抽取 |
| stdio v1，广告 `session/close` | 使用对端默认模型 | 当前 v1 适配器不支持 `set_config_option`，跳过抽取 |
| v2 Preview，广告 `session` | 使用对端默认模型 | 对端模型列表包含所配置模型时抽取 |
| `agy_stdio`（含模型选择扩展） | 使用对端默认模型 | 自动切至 `AGENT_AUX_MODEL` 抽取并剥离 `--agent` |

- **本机管理命令 `agent-memory`**：经同机 Unix socket（目录 `0700`、socket `0600`，默认 `<localstore 数据目录>/memory/long_term/admin.sock`，非默认目录用 `--socket` 或 `AGENT_MEMORY_SOCKET`）操作运行中的 NoneBot2 进程：

```bash
agent-memory status
agent-memory search "关键词" --limit 5
agent-memory show "<fact_id>"
agent-memory maintain --op inspect
```

还支持 `correct`、`retract`（立即提交），以及需交互确认或 `--yes` 的 `delete`、`reindex`、`backfill --apply`、`maintain --op backup|rebuild`。

---

## 9. 本地媒体白名单与可选后台任务源

- **本地媒体发送白名单**：默认仅放行插件定制目录下的 `scratch/`。如需允许 Agent 发送跨进程共享目录中的本地文件，请在 `media_config.yaml` 的 `media_allow_dirs` 中显式声明；跨主机请使用 Bot 可达的 HTTPS URL。
- **可选后台任务只读查询**：默认不探测外部数据库。如需 MCP 工具 `get_background_tasks` 查询外部登记库，可在 `.env` 显式设置 `AGENT_RUNNING_KANBAN_DB` 或 `AGENT_RUNNING_DELEGATION_DB` 指向对应 SQLite 文件（只读、不建库，重启生效）。

---

## 10. 从旧包名冷迁移与常见问题排查

### 10.1 从旧包名（`nonebot_plugin_harness_acp` 等）冷迁移

由于 Python 导入名变更会同步改变 `nonebot-plugin-localstore` 的默认数据与缓存目录路径，升级时请**停服冷迁移**，严禁在运行期带着 SQLite `-wal`/`-shm` 热文件直接搬目录：

1. 完整冷备份现有 `~/.local/share/nonebot2/<旧模块名>`、`~/.cache/nonebot2/<旧模块名>` 与 `pyproject.toml`。
2. 停止 NoneBot2 服务，确认所有 `*.db-wal` / `*.db-shm` 文件已落盘消失。
3. 使用仓库内置的校验迁移脚本先预览再执行（同盘原子 rename + 逐文件 SHA-256 + 全库 `PRAGMA integrity_check` 对账，异常自动逆序回滚）：

```bash
# 先 dry-run 核对清单与数据库完整性
python scripts/migrate_module_rename.py \
  --old-data ~/.local/share/nonebot2/nonebot_plugin_harness_acp \
  --new-data ~/.local/share/nonebot2/nonebot_plugin_acp \
  --old-cache ~/.cache/nonebot2/nonebot_plugin_harness_acp \
  --new-cache ~/.cache/nonebot2/nonebot_plugin_acp

# 确认无误后加 --apply 执行迁移
python scripts/migrate_module_rename.py \
  --old-data ~/.local/share/nonebot2/nonebot_plugin_harness_acp \
  --new-data ~/.local/share/nonebot2/nonebot_plugin_acp \
  --old-cache ~/.cache/nonebot2/nonebot_plugin_harness_acp \
  --new-cache ~/.cache/nonebot2/nonebot_plugin_acp \
  --apply
```

4. 在项目 venv 中卸载旧包并安装新包 `nonebot-plugin-acp`，运行 `nb-acp check` 核实 `pyproject.toml` 已切换为 `nonebot_plugin_acp` 后重启服务。
5. 若搭配 Hermes 或 DSH 对端插件，请同步升级为 `hermes-acp-v2-nb` 或 `dsh-acp-v2-nb` 以对齐新的 `io.nonebot.acp/turnContext` 扩展命名空间。

### 10.2 常见问题排查

- **装完插件启动毫无反应**：运行 `nb-acp check`，十有八九是项目 `pyproject.toml` 未登记 `nonebot_plugin_acp` 或仍留着旧模块名。
- **启动校验失败**：核对 `AGENT_ACP_BACKEND` 与对应必填项（非回环用 `ws://`、`standard_stdio`/`agy_stdio` 混填 URL 或 bearer、`AGENT_ACP_CWD` 填了相对路径都会在启动期明确拒绝）。
- **消息或管理命令无响应**：排查是否开启了 `gemini_strict_mode: true` 但未填 `master_users`、消息是否命中 `ignore_prefix`、`admin_users` 复合键是否与当前协议同域，或 `misc_config.yaml` 中是否配置了 `bot_name` 前缀。
- **`/ping` 超时或失败**：检查 NoneBot 日志中的 `[ACP]` 片段；确认 `standard_stdio` 已安装 `[acp-stdio]` 且可执行文件具备运行权限。
- **`agent-memory` 提示连不上**：确认 NoneBot 正在运行且 `AGENT_MEMORY_ENABLED=true`；非默认目录须显式传 `--socket` 或设置 `AGENT_MEMORY_SOCKET`。
