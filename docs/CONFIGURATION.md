# nonebot-plugin-acp 配置

此处汇总了 `nonebot-plugin-acp` 的环境变量、YAML 配置、个人订阅账号使用建议、三层审批、反向 MCP 工具、长期记忆以及旧版迁移方法。

初次配置建议直接运行内置向导和只读检查命令：

```bash
nb-acp           # 全屏 TUI 配置实用程序（--plain 退回纯文本，--dry-run 仅预览）
nb-acp init      # 直达“初始化配置”标签页（首次部署推荐）
nb-acp check     # 只读检查 .env、pyproject.toml 与各 YAML 配置是否一致
```

当未显式指定 `--project-dir` 且当前账号下检测到 2 个及以上 NoneBot2 实例时，`nb-acp` 启动时会先弹出实例选择列表（支持手动输入自定义路径，主界面也可随时切换实例）；退出时若本次会话保存了需要重启 NoneBot2 才生效的净变更项，会弹窗列出具体中文项名与键名并在终端留痕。

---

## 目录

1. [ACP 后端配置（.env）](#1-acp-后端配置env)
2. [配置文件地图与热重载范围](#2-配置文件地图与热重载范围)
3. [群聊触发、活跃窗口与身份标签](#3-群聊触发活跃窗口与身份标签)
4. [闲置自动压缩、清理换代与私聊豁免](#4-闲置自动压缩清理换代与私聊豁免)
5. [定时巡查、缓存保活与个人订阅账号风险](#5-定时巡查缓存保活与个人订阅账号风险)
6. [三层工具审批（L1／L2／L3）](#6-三层工具审批l1l2l3)
7. [反向 MCP Server 与扩展工具](#7-反向-mcp-server-与扩展工具)
8. [长期向量记忆与 agent-memory CLI](#8-长期向量记忆与-agent-memory-cli)
9. [本地媒体白名单与后台任务查询](#9-本地媒体白名单与后台任务查询)
10. [从旧包名冷迁移与常见问题排查](#10-从旧包名冷迁移与常见问题排查)

---

## 1. ACP 后端配置（`.env`）

启动期配置统一使用 `AGENT_` 前缀环境变量（范本见 [.env.example](../.env.example)，完整校验见 [config.py](../nonebot_plugin_acp/config.py)），修改后需要重启 NoneBot2 生效。`AGENT_ACP_BACKEND` 为必填项，按你接入的后端三选一：

### 1.1 `standard`（ACP v2 WebSocket 服务）

连接提供标准 ACP v2 `/acp` 接口的 WebSocket 服务（例如已装 `harness_plugins/hermes-acp-v2-nb` 的 Hermes 网关）：

- 本机回环（`127.0.0.1`、`localhost`、`::1`）可用 `ws://`，`AGENT_ACP_BEARER` 可留空。
- 远程主机必须使用 `wss://` 并填写 `AGENT_ACP_BEARER`。

```dotenv
AGENT_ACP_BACKEND=standard
AGENT_ACP_URL=ws://127.0.0.1:8080/acp
AGENT_ACP_BEARER=
AGENT_ACP_CWD=/path/to/agent-workspace
```

### 1.2 `standard_stdio`（标准 ACP 本地子进程）

需先安装 `[acp-stdio]` 依赖，直接拉起本地 Agent 子进程：

- `AGENT_ACP_ARGV`：JSON 字符串数组，第一项填可执行文件的绝对路径。
- `AGENT_ACP_CWD`：绝对路径，作为子进程与 ACP 会话的工作目录。
- `AGENT_ACP_ENV`：可选 JSON 键值映射，用来覆盖子进程环境变量。子进程默认只带最小环境，建议给 Agent 单独指定 `HOME` 和工作区。
- `AGENT_ACP_URL` 和 `AGENT_ACP_BEARER` 保持留空。

优先协商 ACP v2，对端返回 v1 时自动按 v1 连接。以搭配 `harness_plugins/dsh-acp-v2-nb` 的 DSH 为例：

```dotenv
AGENT_ACP_BACKEND=standard_stdio
AGENT_ACP_ARGV='["/path/to/dsh", "--profile", "acp"]'
AGENT_ACP_CWD=/path/to/agent-workspace
AGENT_ACP_ENV='{"HOME":"/path/to/agent-home"}'
AGENT_ACP_MODEL=
```

### 1.3 `agy_stdio`（官方 Antigravity CLI）

直接拉起官方 `agy acp` 进程，无需安装额外对端插件：

- `AGENT_ACP_ARGV` 通常写 `["/path/to/agy", "acp", "--process-per-session"]`；如需指定自定义人格代理，可追加 `"--agent", "<name>"`（后台记忆抽取和 L2 审批会自动忽略 `--agent`）。
- 终端沙箱默认沿用 AGY 自身配置，需要覆盖时可追加 `"--sandbox"` 或 `"--sandbox=false"`；`"--dangerously-skip-permissions"` 会跳过审批，慎用。
- `AGENT_ACP_URL`、`AGENT_ACP_BEARER` 保持留空，且不要开启 `AGENT_ACP_ELICITATION_FORM`。
- 针对 `agy_stdio` 会话，插件会在系统提示词中自动追加长耗时后台任务纪律：预计耗时超过数分钟或本轮不打算等待结果的长任务调用 `run_command` 时须设 `IsDaemon=true`（或以独立进程脱离当前会话），避免非 daemon 后台任务长期挂起 `session/prompt` 导致超时。

```dotenv
AGENT_ACP_BACKEND=agy_stdio
AGENT_ACP_ARGV='["/path/to/agy", "acp", "--process-per-session"]'
AGENT_ACP_CWD=/path/to/agy-workspace
AGENT_ACP_MODEL=
```

### 1.4 模型与上下文开关

- `AGENT_SCOPE`：本实例绑定的唯一业务平台作用域（默认 `qqtpc`，覆盖 `onebotv11`／`onebotv12`／`milky`／`icqq`；官方 QQ 填 `qq`，其他平台填对应适配器名），重启生效。其他作用域的入站事件会被忽略。
- `AGENT_ACP_MODEL`：可选主会话模型名称，留空跟随对端默认；根据不同后端传入要求填写模型名或 `提供商/模型`。
- `AGENT_AUX_MODEL`：可选辅助轻量模型，供长期记忆后台抽取和 L2 智能审批共用；留空跟随对端默认。
- `AGENT_ACP_COMPAT_MODE` / `AGENT_ACP_COMPAT_INCLUDE`：当对端不支持自定义动态上下文扩展时，会自动以独立文本块附带动态信息；设为 `true` 可强制文本模式，并按需挑选段落（`memory`、`recentReferences`、`taskNotes`、`pinnedTasks`）。

---

## 2. 配置文件地图与热重载范围

运行时配置默认存放在 `nonebot-plugin-localstore` 提供的插件数据目录（Linux 通常为 `~/.local/share/nonebot2/nonebot_plugin_acp/`）；若在 `.env` 指定了 `AGENT_PLUGIN_CUSTOM_DIR`，则统一落在该目录下。

首次启动会自动补齐核心 YAML 模板，每项配置的首行注释均以 `【中文名】` 标注，与 `nb-acp` 界面保持同一套中文名称。管理员发送 `/reload-config` 可热重载运行期配置，若文件校验出错会保留上一份有效配置，不会把服务打挂。

| 文件 | 作用 | 自动生成 | 生效方式 |
| --- | --- | --- | --- |
| `.env`（范本 [.env.example](../.env.example)） | 后端类型、启动命令／URL、工作区、模型、MCP 监听、记忆开关与外部 Key | 否（可用 `nb-acp` 生成） | 重启生效 |
| `chat_config.yaml`（范本 [chat_config.example.yaml](../chat_config.example.yaml)） | 触发方式、输出模式、防抖节流、闲置压缩／清理、主动巡查、`gemini_strict_mode` | 是 | 热重载（`output_mode`、`gemini_strict_mode`、`active_session_ttl_sec` 需重启） |
| `user_lists.yaml`（范本 [user_lists.example.yaml](../user_lists.example.yaml)） | 白名单、黑名单、已知 bot、`admin_users` 与 `master_users` | 是 | 热重载 |
| `misc_config.yaml`（范本 [misc_config.example.yaml](../misc_config.example.yaml)） | 文本截断、单条长度、群档案开关、表情库开关、`bot_name` 指令前缀 | 是 | 热重载（`sticker_enabled` 等启动期项需重启） |
| `media_config.yaml`（范本 [media_config.example.yaml](../media_config.example.yaml)） | 图片压缩阶梯、动图抽帧上限、本地媒体白名单目录 | 是 | 热重载（缓存目录等需重启） |
| `approval_policy.yaml`（范本 [approval_policy.example.yaml](../approval_policy.example.yaml)） | L1／L2／L3 三层审批开关、只读白名单目录、L2 自定义自然语言规则 | 是 | 热重载 |
| `mcp_tools.yaml`（范本 [mcp_tools.example.yaml](../mcp_tools.example.yaml)） | 可选扩展 MCP 工具集开关 | 是 | 重启生效 |
| `wake_limits.yaml`（范本 [wake_limits.example.yaml](../wake_limits.example.yaml)） | 主动唤醒频率与额度限制 | 否（缺省用内置默认） | 现读现用（保存即生效） |
| `feedback_rules.yaml`（范本 [feedback_rules.example.yaml](../feedback_rules.example.yaml)） | 可选反馈提示规则（需带 `version: 2`） | 否（缺省用内置默认） | 现读现用（保存即生效） |
| `file_config.yaml`（范本 [file_config.example.yaml](../file_config.example.yaml)） | 入站聊天文件登记上限、下载大小／并发／超时重试与本地缓存配额 | 否（缺省用内置默认） | 现读现用（保存即生效） |

---

## 3. 群聊触发、活跃窗口与身份标签

### 3.1 触发方式与活跃窗口

以下配置项均位于 `chat_config.yaml`（标 \* 为默认值）：

| 配置项 | 类型 | 配置 | 说明 |
| --- | --- | --- | --- |
| `output_mode` | `str`（枚举） | `tool`\*／`section` | Agent 回复出站方式：`tool`（默认，经内嵌 MCP 工具 `send_reply` 输出与控制，普通正文丢弃，需启用 `AGENT_MCP_ENABLED=true`）或 `section`（`§` 分节符信封流式输出，配合 `submit_control`）；重启生效 |
| `private_trigger` | `str`（枚举） | `all`\*／`allowlist` | 私聊触发模式：`all`（全部）或 `allowlist`（仅响应 `user_lists.yaml` 中的 `allow_users`，见 3.3） |
| `group_trigger` | `str`（枚举） | `at`\*／`keyword` | 群聊触发模式：`at`（仅 `@` 与引用）或 `keyword`（`@`、引用或正文含 `keywords`，不扫引用与合并转发） |
| `keywords` | `list[str]` | `[]`\* | 群聊触发关键词列表，仅在 `group_trigger: keyword` 时生效 |
| `ignore_prefix` | `list[str]` | `[]`\* | 以这些前缀开头的公私聊消息直接忽略 |
| `active_session_ttl_sec` | `int`（≥ 1） | `300`\* | 群聊被唤起并回复后的滑动活跃窗口时长（秒），窗口内新对话刷新倒计时（重启生效） |
| `active_session_timeout_sec` | `int`（≥ 0） | `0`\* | 活跃窗口隐式续期的最长总时长（秒），`0` 表示不限 |

### 3.2 身份标签与结构化 `@`

发给模型的聊天记录会按运行时账号和名单自动贴标签，避免改昵称冒充（身份标签按优先级由高到低命中）：

| 标签 | 优先级 | 判定来源与说明 |
| --- | --- | --- |
| `[我]` | 1（最高） | 机器人自身账号 |
| `[其他BOT]` | 2 | 命中 `known_bots` 或平台标记为 bot 的账号 |
| `[主人]` | 3 | 命中 `admin_users` 且为可选键 `master_users` 指定的唯一主人（仅第一条有效条目生效，未设时管理员统一标 `[主人]`） |
| `[管理员]` | 4 | 命中 `admin_users` 且不在显式 `master_users` 中（显式设 `[]` 时全部标 `[管理员]`） |
| `[普通用户]` | 5 | 其余账号 |
| `[有人@我]` | 独立标记 | 仅群聊消息包含指向机器人的结构化 `At` 段时出现；手打 `@`、`@全体` 或引用里的旧 `@` 不触发 |

> 权限口径：`[主人]` 与 `[管理员]` 仅影响提示词展示标签，`master_users` 仅支持单个主人账号（填写多项时按书写顺序仅第一条生效并输出告警）；管理命令权限统一看 `admin_users`（`gemini_strict_mode` 除外，只认显式 `master_users`）。

### 3.3 平台作用域与裸 ID

单实例通过 `.env` 的 `AGENT_SCOPE` 绑定唯一业务平台作用域（默认 `qqtpc`）。`user_lists.yaml` 与 `chat_config.yaml` 中的全部名单统一填写**不含域前缀的裸 ID**（如 `"10001"`），插件加载进内存时自动附加作用域前缀；带冒号或格式非法的条目会在启动加载与 `nb-acp check` 中输出告警并跳过：

| `AGENT_SCOPE` | 适用平台／协议 | 互通说明 |
| --- | --- | --- |
| `qqtpc`（默认） | QQ 第三方客户端（`onebotv11`、`onebotv12`、`milky`、`icqq`） | 同域内自动互通，切换协议端无需改名单或会话库 |
| `qq` | 官方 QQ 适配器 | 与 `qqtpc` 及其他平台严格隔离 |
| `<adapter>` | 其他 NoneBot 适配器 | 按适配器名各自隔离 |

| 名单键（`user_lists.yaml`） | 格式与示例 |
| --- | --- |
| `blacklist`、`known_bots`、`allow_users`、`allow_groups`、`admin_users`、`master_users` | 裸 ID 列表，如 `["10001"]`（访问控制层中 `blacklist` 最高优先级，压制 `allow_users` 与全部用户组；可访问用户的用户组等级为 `known_bots < 普通用户 < admin_users < master_users`，冲突按更低等级执行） |

---

## 4. 闲置自动压缩、清理换代与私聊豁免

插件每 60 秒扫描一次会话活跃状态，活跃时间持久化在 `session_keys.db` 中，重启后照常续算。三个闲置动作按 **清理（`clear`）> 压缩（`compress`）> 保活（`keepalive`）** 仲裁，单次扫描对同一会话最多触发一项。

### 4.1 默认节奏

- **`session_auto_compress_sec: 900`（默认 15 分钟）**：会话闲置满 15 分钟且对端支持原生压缩命令时，自动压缩一次；压完后等下次真实聊天再重新计时。这样能避免长上下文冷却后重启拉爆前缀缓存，同时顺手触发长期记忆抽取。
- **`session_idle_reset_sec: 7200`（默认 2 小时）**：连续 2 小时无活动后静默换代会话（本地执行，不烧主模型额度）。开启长期记忆且间隔大于 300 秒时，会在清理前 5 分钟先预刷一次记忆。
- **`session_cache_keepalive_sec: 0`（默认关闭）**：不发定时保活。

### 4.2 保护长期私聊不被自动清理

`session_idle_reset_sec` 同时覆盖群聊与私聊。如果想长期保留与主人的私聊上下文，在 `chat_config.yaml` 加入豁免名单即可（在 `nb-acp` 的“初始化配置”里也能直接开启）：

```yaml
session_idle_reset_exempt:
  private: ["10001"]
  group: []
```

- 豁免项按 `private`（私聊）与 `group`（群聊）两个子键分开填写不含前缀的裸 ID（如 `"10001"`，作用域由 `AGENT_SCOPE` 统一指定；私聊与群聊互不豁免）。带前缀或旧版扁平列表格式在启动加载与 `nb-acp check` 中会输出告警并忽略。
- 豁免名单和 `/delay`、`/resume` 命令都只控制定时清理，不影响定时压缩。

---

## 5. 定时巡查、缓存保活与个人订阅账号风险

> 如果你接入的是**个人订阅制 CLI 账号**，部署前务必先读完这一节。

### 5.1 为什么巡查与保活默认关闭

`chat_config.yaml` 中有三项会在“没人主动找机器人”时自动唤醒模型的功能，**默认全部关闭**：

- `proactive_interval_sec: 0`（群聊定时隐性巡查）
- `session_cache_keepalive_sec: 0`（闲置定时发送静默保活以维持前缀缓存）
- `greet_on_join: false`（新成员入群时自动生成欢迎语）

这些功能适合按量付费 API 或自托管模型，用在**个人订阅制 CLI 账号**上会带来两个现实风险：

1. **自动化轮询风控**：很多个人订阅 CLI 面向“真人在场交互”，服务条款通常限制无人值守的周期性自动轮询。开启定时巡查或保活后，哪怕群里没人 `@` 机器人，定时器也会按固定间隔向后端发请求，很容易触发风控。
2. **配额隐形消耗**：个人订阅大多按滚动时间窗限额，定时扫群会在你不注意时悄悄烧掉额度，等到真要干活时反而撞限流。

### 5.2 按账号类型的使用建议

| 账号与计费形态 | 定时巡查与保活 | 群聊旁听插话建议 | 开放范围建议 |
| --- | --- | --- | --- |
| **按量付费 API／自托管模型** | 可按需开启（建议在 `proactive_groups` 明确列出目标群，避免留空扫全部允许群） | 可用内置巡查，或配独立小模型插件 [nonebot-plugin-acp-judge](JUDGE_PLUGIN.md) 控成本 | 通过 `allow_groups` 和 `allow_users` 按需控制 |
| **常见个人订阅制 CLI** | **建议保持 `0`（关闭）**，全部由人类 `@`／引用／私聊触发 | 如需群聊旁听，建议外置给独立按量 API 的 [nonebot-plugin-acp-judge](JUDGE_PLUGIN.md)，不要让主订阅定时轮询 | 对照服务商最新条款自行设定开放范围 |
| **要求“单人独占”的个人订阅**（如部分个人订阅条款限制） | **必须保持 `0`（关闭）** | 不要向多人群聊开放 | **开启 `gemini_strict_mode: true`** 并在 `user_lists.yaml` 显式填写 `master_users` |

### 5.3 `gemini_strict_mode` 说明

部分个人订阅条款要求服务仅供订阅者本人使用，不得共享给群聊或多用户。为此插件在 `chat_config.yaml` 中提供了 `gemini_strict_mode`（默认 `false`，修改后需重启 NoneBot2 生效）：

- 设为 `true` 后，消息、命令、通知、主动巡查和闲置扫描统一收紧：**只放行 `user_lists.yaml` 中显式列出的 `master_users` 本人私聊**。
- 所有群聊、未列入 `master_users` 的管理员私聊以及其他私聊都会静默丢弃，不会进入模型。
- **防呆提醒**：该模式只认 `master_users`，不会回退读取 `admin_users`。开启开关却漏填 `master_users` 时，机器人会拒收所有消息，`nb-acp check` 也会给出告警。
- 本插件只通过官方客户端或标准接口接入，不提供任何第三方逆向 OAuth；是否开启严格模式与开放范围请按所购服务的最新条款自行配置。

---

## 6. 三层工具审批（L1／L2／L3）

当对端 Agent 请求修改文件、执行命令或调用第三方工具时，按 `approval_policy.yaml` 逐层审批：

1. **L1 规则放行**：自动放行安全只读与沙箱目录访问（默认包含插件 `scratch/`、`media_allow_dirs`、`read_allow_dirs`）以及本插件自身 MCP 工具；极窄毁灭性命令强制转人工。
2. **L2 智能审单（可选）**：开启 `l2_enabled: true` 且配置了辅助模型（复用 `AGENT_AUX_MODEL`）时，用独立上下文审理灰区操作，并支持在 `custom_rules` 里写自然语言放行／拦截规则；超时或异常一律退回人工。
3. **L3 人工审批**：私聊推送脱敏后的真实操作详情给主人（配置了 `master_users` 时优先发主人，否则发 `admin_users`）。管理员直接回复命令即可：
   - `/allow #<序号>`、`/allow all`
   - `/deny #<序号>`、`/deny all`
   - 在 `standard_stdio` 协商到 ACP v1 且开启 `AGENT_ACP_ELICITATION_FORM=true` 时，支持用 `/allow #<序号> <JSON 对象>` 回答交互表单。

审批挂起期间，当前会话新来的消息会自动排队聚合，等本轮结束后接力处理，不会半路撞车；审批超时后会自动拒绝并记入日志。

如果需要彻底关闭工具权限审批（例如纯个人白名单自用或隔离容器环境），可在 `approval_policy.yaml` 中将 `auto_approve_all` 设为 `true`（默认 `false`）：

- 优先级高于 `enabled` 与其余分层规则，所有工具和命令权限请求自动回 `allow_once`（不向对端写入永久 `allow_always`，改回 `false` 后执行 `/reload-config` 即可恢复管控）；
- 交互式表单提问（如选择题表单）不走权限审批策略，不受此开关影响；
- **安全警告**：公开群聊严禁开启 `auto_approve_all: true`，避免群内消息通过提示词注入直接触发高危命令或读取宿主机文件。
- 注意 `enabled: false` 表示关闭 L1／L2 自动预审、全部权限直通 L3 人工确认，而非自动放行。

---

## 7. 反向 MCP Server 与扩展工具

在 `.env` 中设置 `AGENT_MCP_ENABLED=true` 后，插件会在 `AGENT_MCP_HOST:AGENT_MCP_PORT`（默认 `127.0.0.1:8643`）启动内嵌 MCP Server，并自动注入给对端 Agent。

- **12 个内置聊天桥工具**：拉取近期消息、读取图文／文件／群文件、发本地文件、撤回、戳一戳、搜索表情库、后台任务查询，以及随 `output_mode` 互斥暴露的回复与控制工具（`tool` 模式暴露 `send_reply`，经活跃轮接收口直接校验入队、不依赖 ACP 工具回执镜像，支持空数组静默与纯空格保留；`section` 模式暴露 `submit_control`）。
- **可选扩展工具（`mcp_tools.yaml`，重启生效）**：
  - `vision_utils`（默认开启）：`inspect_image_region`（局部裁切、1～3 倍放大、脱敏图片头信息）和 `decode_qr_code`（二维码识别）。
  - `web_read`：`web_fetch`（网页正文与可选图片直链提取）、`web_fetch_image`（受控公网图片下载到插件 `scratch/web_images/` 并附预览图）。
  - `anime_media`：`booru_search`（Danbooru／Gelbooru 搜图）和 `reverse_image_search`（SauceNAO／Google Vision 以图搜图）。
- 扩展工具的第三方 API Key **不要写入 YAML**，统一放在 `.env` 中：`AGENT_MCP_GELBOORU_API_KEY`、`AGENT_MCP_GELBOORU_USER_ID`、`AGENT_MCP_SAUCENAO_API_KEY`、`AGENT_MCP_GOOGLE_VISION_API_KEY`。

---

## 8. 长期向量记忆与 `agent-memory` CLI

长期记忆默认关闭，需要安装 `[memory]` 依赖并在 `.env` 设置 `AGENT_MEMORY_ENABLED=true`。

- **存储与隔离**：事实存 SQLite，向量检索用本地嵌入模型（默认 `BAAI/bge-small-zh-v1.5`，缓存落在 `<localstore 缓存目录>/fastembed`）。如需更换模型下载源（如国内镜像），可在 `nb-acp` 配置向导中选择或在 `.env` 设置 `AGENT_MEMORY_HF_ENDPOINT`（留空走官方源 `https://huggingface.co`；向导在落盘后也会提示是否立即预下载默认模型）。若同进程有其它插件更早导入 `huggingface_hub`，请改在启动环境中直接设置 `HF_ENDPOINT`。默认按群聊／私聊严格隔离；设为 `AGENT_MEMORY_CROSS_SCOPE_ENABLED=true` 时，允许跨会话召回当前发言者本人标记为 `shareable` 的非隐私事实（`private` 事实永不跨会话）。
- **召回与抽取**：每轮现场召回相关事实。自动召回前会按入库边界精确剥离系统合成的引用前缀，同时去除媒体占位与纯数字 `@QQ` 提及，并按去标点空白后的有效字数过滤短句：通过 `.env` 的 `AGENT_MEMORY_RECALL_MIN_CHARS` 控制最短有效字数（默认 `5`，设为 `0` 关闭限制；重启生效），非零时低于门槛的短消息直接跳过召回，对 `5～7` 字短句同步收紧门控（禁用低向量分 FTS 单通道并将纯向量直通下限提高至 `0.75`）；命令行 `agent-memory search` 不受自动聊天短句门槛限制。后台抽取在独立会话中运行，累计消息达到阈值、会话压缩后以及闲置清理前 5 分钟自动触发。需要独立指定抽取模型时设置 `AGENT_AUX_MODEL`（`standard` v2、`agy_stdio` 支持切模型；未声明关闭或不支持切模型的 v1 后端会自动跳过或沿用默认模型）。
- **命令行管理 `agent-memory`**：通过本机 Unix socket（默认 `<localstore 数据目录>/memory/long_term/admin.sock`，自定义目录传 `--socket` 或 `AGENT_MEMORY_SOCKET`）操作运行中的机器人：

```bash
agent-memory status
agent-memory search "关键词" --limit 5
agent-memory show "<fact_id>"
agent-memory maintain --op inspect
```

另外还支持 `correct`、`retract`，以及需要确认或 `--yes` 的 `delete`、`reindex`、`backfill --apply`、`maintain --op backup|rebuild`。

---

## 9. 本地媒体白名单与后台任务查询

- **本地媒体发送白名单**：默认只允许发送插件数据目录下的 `scratch/` 文件。如需共享本机其他目录，请在 `media_config.yaml` 的 `media_allow_dirs` 中显式列出；跨主机场景直接传 Bot 可访问的 HTTPS URL。
- **入站文件下载与缓存（`file_config.yaml`）**：聊天消息附带文件的登记与按需下载受 `file_config.yaml` 控制（`max_file_size_mb`、`max_files_per_message`、`max_concurrent_downloads`、`cache_quota_mb`、`timeout_s`、`max_attempts`），每次使用时现读文件、保存即生效，缺省或非法字段自动回退内置默认值。
- **外部后台任务查询**：默认不读取外部数据库。如需 `get_background_tasks` 展示外部任务表，可在 `.env` 配置 `AGENT_RUNNING_KANBAN_DB` 或 `AGENT_RUNNING_DELEGATION_DB` 指向对应 SQLite 文件（只读打开，重启生效）。

---

## 10. 从旧包名冷迁移与常见问题排查

### 10.1 从旧包名（如 `nonebot_plugin_harness_acp`）冷迁移

包导入名变更后，`nonebot-plugin-localstore` 的默认数据与缓存目录名也会跟着变。升级时请**先停服再迁移**，不要在运行期直接搬动带 `-wal`/`-shm` 的 SQLite 文件：

1. 备份现有的 `~/.local/share/nonebot2/<旧模块名>`、`~/.cache/nonebot2/<旧模块名>` 和 `pyproject.toml`。
2. 停止 NoneBot2，确认目录下已无 `*.db-wal` / `*.db-shm` 文件。
3. 运行内置迁移脚本，先预览再执行（同盘原子重命名、逐文件校验 SHA-256 与 SQLite 完整性，失败自动回滚）：

```bash
# 先预览清单并检查数据库完整性
python scripts/migrate_module_rename.py \
  --old-data ~/.local/share/nonebot2/nonebot_plugin_harness_acp \
  --new-data ~/.local/share/nonebot2/nonebot_plugin_acp \
  --old-cache ~/.cache/nonebot2/nonebot_plugin_harness_acp \
  --new-cache ~/.cache/nonebot2/nonebot_plugin_acp

# 核对无误后加 --apply 执行
python scripts/migrate_module_rename.py \
  --old-data ~/.local/share/nonebot2/nonebot_plugin_harness_acp \
  --new-data ~/.local/share/nonebot2/nonebot_plugin_acp \
  --old-cache ~/.cache/nonebot2/nonebot_plugin_harness_acp \
  --new-cache ~/.cache/nonebot2/nonebot_plugin_acp \
  --apply
```

4. 在项目 venv 中卸载旧包、安装 `nonebot-plugin-acp`，用 `nb-acp check` 核实 `pyproject.toml` 已改为 `nonebot_plugin_acp` 后再启动。
5. 如果同时装了 Hermes 或 DSH 对端插件，一并升级到 `hermes-acp-v2-nb` 或 `dsh-acp-v2-nb`。

### 10.2 常见问题排查

- **装完启动没反应**：跑一次 `nb-acp check`，多半是 `pyproject.toml` 没登记 `nonebot_plugin_acp` 或还留着旧包名。
- **启动报错退出**：检查 `AGENT_ACP_BACKEND` 与对应必填项（远程地址用 `ws://`、stdio 后端多填了 URL 或 bearer、`AGENT_ACP_CWD` 写了相对路径都会直接报错）。
- **发消息或管理命令没响应**：检查 `.env` 的 `AGENT_SCOPE` 是否与当前接入的协议端匹配、是否开了 `gemini_strict_mode: true` 却漏填 `master_users`、消息开头命中 `ignore_prefix`、`user_lists.yaml` 是否误带域前缀或格式非法（可先跑 `nb-acp check` 排查），或者 `misc_config.yaml` 配了 `bot_name` 命令前缀。
- **`/ping` 超时或失败**：看 NoneBot 日志里的 `[ACP]` 输出；使用 `standard_stdio` 时确认已装 `[acp-stdio]` 且可执行文件有运行权限。
- **`agent-memory` 连不上**：确认 NoneBot 处于运行状态且开启了 `AGENT_MEMORY_ENABLED=true`；自定义数据目录需通过 `--socket` 或 `AGENT_MEMORY_SOCKET` 指定 socket 路径。
