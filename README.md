# nonebot-plugin-acp

将支持 [ACP（Agent Client Protocol）](https://agentclientprotocol.com/) 的外部 AI Agent 接入 QQ 等聊天平台的 NoneBot2 插件，支持群聊与私聊。

## 主要功能

- **多种接入方式**：支持本地子进程（`standard_stdio`，兼容 ACP v2 Preview／ACP v1）、WebSocket 服务（`standard`，ACP v2 Preview）和官方 Antigravity CLI（`agy_stdio，带 AGY 专有扩展的 ACP v1`）。
- **两种接入选择**：使用标准 ACP 协议直接连接，或使用 Harness 专用 nbacp 插件，nbacp 插件在标准 ACP v2 Preview 基础上提供了自定义系统提示词拼装，杜绝污染用户消息。
- **全屏配置实用程序**：自带 `nb-acp` 终端 TUI 工具，覆盖全部 `.env` 与 YAML 配置项，支持当前账号多实例自动发现与自定义路径切换、退出时按净差异提示需重启生效的配置项，以及 `nb-acp init` 直达初始化、`--plain` 纯文本回退、`--dry-run` 预览与 `nb-acp check` 只读体检。
- **群聊与私聊交互**：支持 `@`、引用与关键词触发，模型自主参与对话，群内连续对话窗口，支持长回复分段。
- **分级工具审批**：支持白名单自动放行只读操作、可选外接辅助模型预审，或在聊天中用 `/allow`、`/deny` 手动审批。
- **内置 MCP 工具集**：提供回复输出与聊天控制工具（默认 `tool` 模式经 `send_reply` 统一出站，也可切换 `section` 分节符模式配合 `submit_control`），以及拉取上下文、读图文／文件、发文件、撤回、戳一戳、本地表情库等聊天桥工具；另可在 `mcp_tools.yaml` 按需启用局部看图、二维码识别、网页抓取、图站检索与以图搜图等扩展工具。
- **本地长期记忆（可选）**：基于 SQLite 与本地向量检索记录长期事实，按群聊与私聊分别隔离，附带 `agent-memory` 命令行工具。

## 快速上手

### 1. 安装

需要 Python `>= 3.10`、NoneBot2 `>= 2.3.0`，以及对应的 IM 适配器（如 `nonebot-adapter-milky` 或 `nonebot-adapter-onebot`）。

```bash
# 基础安装
pip install git+https://github.com/Gray-Hawk/nonebot-plugin-acp.git

# 需要本地 stdio 子进程（standard_stdio）和／或长期记忆（memory）时附加 extras
pip install "nonebot-plugin-acp[acp-stdio,memory] @ git+https://github.com/Gray-Hawk/nonebot-plugin-acp.git"
```

如果需要本地打包 wheel 后离线安装（输出目录需放在源码目录之外，脚本见 [scripts/pack_wheel.py](scripts/pack_wheel.py)）：

```bash
/path/to/build-venv/bin/python scripts/pack_wheel.py --dist /path/to/dist
/path/to/bot-venv/bin/pip install '/path/to/dist/nonebot_plugin_acp-0.1.0rc1-py3-none-any.whl[acp-stdio,memory]'
```

### 2. 初始化配置

在 NoneBot2 项目根目录下运行：

```bash
nb-acp
```

默认在真实终端启动全屏配置界面（支持 `nb-acp init` 直达初始化配置，加 `--plain` 可切回纯文本交互，加 `--dry-run` 仅预览不写盘）。若当前 Linux 账号下发现多个 NoneBot2 实例，启动时会先弹出实例选择列表（支持随时切换或手动输入自定义项目路径）。可在界面中设置后端、输出模式、平台作用域、主人与管理员、触发方式、会话清理周期、MCP 工具与 `pyproject.toml` 插件登记；修改已有配置文件前会自动备份，退出时若有需重启 NoneBot2 生效的变更项会弹窗列出明细并在终端留痕。配完后可以跑一次检查：

```bash
nb-acp check
```

如果更习惯手动登记插件，在项目 `pyproject.toml` 中加上：

```toml
[tool.nonebot.plugins]
nonebot-plugin-acp = ["nonebot_plugin_acp"]
```

### 3. 启动与常用命令

启动 NoneBot2 后，可以在私聊或群聊里发送以下命令验证和使用：

- `/ping`：检查后端连接是否正常。
- `/help`：按当前身份列出可用命令。
- `/clear`：开启新对话（保留历史消息与长期记忆）。
- `/stop`（管理员）：取消当前运行中的回复或任务。
- `/allow #<序号>`、`/allow all`、`/deny #<序号>`、`/deny all`（管理员）：批准或拒绝待审批的工具调用。
- `/reload-config`（管理员）：重载支持热更新的 YAML 配置。
- `/acp-status`（管理员）：查看当前后端、连接与会话状态。

> 同群有多个机器人时，在 `misc_config.yaml` 中设置 `bot_name` 后，命令形式会变为 `/<bot_name> <命令>`。

## 详细文档

| 文档 | 内容 |
| --- | --- |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | 配置与运维手册：三大后端 `.env` 示例、YAML 配置项说明、定时巡查与订阅风险、分级审批、MCP 扩展工具、长期记忆、迁移与排障 |
| [docs/HARNESS_PLUGINS.md](docs/HARNESS_PLUGINS.md) | 对端配套插件：`hermes-acp-v2-nb`（Hermes 网关）与 `dsh-acp-v2-nb`（DeepSeek Harness）的安装、构建与测试 |
| [docs/JUDGE_PLUGIN.md](docs/JUDGE_PLUGIN.md) | 附属插话与审查插件（`nonebot-plugin-acp-judge`，源码在 `nonebot-plugin-acp-judge/`）：接入独立小模型做群聊旁听插话、出站审查与主动退窗 |
| [docs/TESTING.md](docs/TESTING.md) | 离线测试说明 |

### 与 Harness 的连接方式

nonebot-plugin-acp 基于标准 ACP v2 Preview 协议设计，同时兼容无私有扩展的 ACP v1，并额外提供 Antigravity CLI 专用适配器（基于带 Antigravity 专有扩展的 ACP v1）。

如果使用支持配套插件的对端，建议安装 harness_plugins/ 下对应的专用 nbacp 插件。nbacp 插件实现了标准 ACP v2 Preview 服务端，并通过 _meta 字段动态注入系统提示词，让用户消息保持干净。

如果需要为 Hermes 网关安装 `hermes-acp-v2-nb`，可使用仓库自带的安装脚本：

```bash
python scripts/install_gateway_plugin.py <plugin-name> --plugins-dir /path/to/gateway/plugins
python scripts/install_gateway_plugin.py <plugin-name> --dest /path/to/gateway/plugins/<plugin-name>
```

加上 `--check` 可校验目标目录的文件是否一致。更多构建与配置细节见 [docs/HARNESS_PLUGINS.md](docs/HARNESS_PLUGINS.md)。

## 订阅与合规说明

- 个人订阅类 CLI 与按量 API、自托管模型的使用条款不同，部分订阅限制多人共用或无人值守的周期性轮询，部署前请自行核对所购服务的最新服务条款（ToS）。
- 针对要求仅限本人私聊使用的个人订阅场景，可在 `chat_config.yaml` 中开启 `gemini_strict_mode`（配合 `master_users`），开启后仅放行主人私聊，跳过其余群聊与其他私聊。
- 定时巡查（`proactive_interval_sec`）与缓存保活（`session_cache_keepalive_sec`）默认均为 `0`（关闭），避免无人触发时自动向对端发请求。详细说明见 [docs/CONFIGURATION.md#2-定时巡查缓存保活与个人订阅账号风险](docs/CONFIGURATION.md#2-定时巡查缓存保活与个人订阅账号风险)。

## 许可证

本项目采用 MIT 协议开源，详见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

部分早期代码源自 nonebot-plugin-hermes（MIT，Copyright (c) 2026 gsskk），特此致谢。
