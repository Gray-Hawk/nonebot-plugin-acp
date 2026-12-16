# nonebot-plugin-acp

面向 IM（QQ 等聊天平台）的 NoneBot2 插件，通过标准 [ACP（Agent Client Protocol）](https://agentclientprotocol.com/) 将外部 AI Agent / Harness 可靠接入群聊与私聊。聊天链路严格只走 ACP，通信失败不静默切换其他协议。

## 核心特性

- **多 ACP 后端支持**：支持 `standard_stdio`（标准 ACP v2／v1 本地子进程）、`agy_stdio`（官方 Antigravity CLI 独立适配器）与 `standard`（ACP v2 WebSocket 服务），所有后端共用同一套 IM 业务与交付账本。
- **开箱即用的配置向导**：随包附带零 NoneBot 依赖的交互式实用程序 `nb-acp`（支持交互引导、`--dry-run` 预览、`nb-acp check` 只读体检、`.env` 按键安全合并以及 `pyproject.toml` 插件登记检查）。
- **自然的群聊与私聊交互**：支持 `@`/引用/关键词激活、滑动活跃窗口、多段流式拆分发送、防抖聚合、任务锚点与身份标签动态标注。
- **三层工具审批（L1／L2／L3）**：机械白名单自动放行安全只读与沙箱操作 → 可选独立辅助模型智能审单 → 人工 `/allow` 与 `/deny` 兜底。
- **反向 MCP 与可选扩展工具集**：内嵌回环 MCP Server（13 个常驻聊天桥工具），并支持通过 `mcp_tools.yaml` 按需勾选内置视觉放大／二维码、网页抓取、图站与以图搜图等扩展工具。
- **可选本地长期向量记忆**：基于 SQLite 事实库 + 本地嵌入检索 + `agent-memory` 本机管理 CLI，默认按会话域硬隔离。

## 快速上手（5 分钟）

### 1. 环境要求与安装

需要 Python `>= 3.10`、NoneBot2 `>= 2.3.0`，以及对应的 IM 适配器（如 `nonebot-adapter-milky`、`nonebot-adapter-onebot`）。

```bash
# 基础安装（从源码仓或 GitHub）
pip install git+https://github.com/Gray-Hawk/nonebot-plugin-acp.git

# 需要本地 stdio 子进程（standard_stdio）和／或长期记忆（memory）时附加 extras
pip install "nonebot-plugin-acp[acp-stdio,memory] @ git+https://github.com/Gray-Hawk/nonebot-plugin-acp.git"
```

如需离线构建并安装经逐文件审计的 wheel（输出目录须在源码树之外，见 [scripts/pack_wheel.py](scripts/pack_wheel.py)）：

```bash
/path/to/build-venv/bin/python scripts/pack_wheel.py --dist /path/to/dist
/path/to/bot-venv/bin/pip install '/path/to/dist/nonebot_plugin_acp-0.1.0rc1-py3-none-any.whl[acp-stdio,memory]'
```

### 2. 运行 `nb-acp` 交互式配置向导

在你的 NoneBot2 项目根目录下运行：

```bash
nb-acp
```

向导会分 5 步完成后端选型、订阅合规提醒、主人／管理员身份、闲置压缩与清理节奏、反向 MCP 与扩展工具配置，并自动检查 `pyproject.toml` 是否登记了 `nonebot_plugin_acp`（已有文件修改前会自动生成带时间戳备份）。配置完成后可运行只读体检：

```bash
nb-acp check
```

如需手工登记插件，请在项目 `pyproject.toml` 中添加：

```toml
[tool.nonebot.plugins]
nonebot-plugin-acp = ["nonebot_plugin_acp"]
```

### 3. 启动与验证

启动 NoneBot2 后，在私聊或群聊中发送：

- `/ping`：探测当前 ACP 接入点是否可达。
- `/help`：按当前身份列出可用命令。
- `/clear`：轮换当前业务会话映射（不删除历史消息与长期记忆）。
- `/stop`（管理员）：取消当前正在运行的远端回合。
- `/allow #<序号>`、`/allow all`、`/deny #<序号>`、`/deny all`（管理员）：应答待审工具权限请求。
- `/reload-config`（管理员）：热重载支持热更新的 YAML 配置。
- `/acp-status`（管理员）：查看当前后端、连接与会话状态。

> 若在 `misc_config.yaml` 中设置了 `bot_name`（多机器人同群防撞），命令形态变为 `/<bot_name> <命令>`。

## 套件全景与详细文档

本项目的完整配置细节、运维与排障已独立拆分，按需查阅：

| 文档／组件 | 说明 |
| --- | --- |
| **[docs/CONFIGURATION.md](docs/CONFIGURATION.md)** | **完整配置与运维手册**：三大后端 `.env` 范本、全量 YAML 键地图、**定时巡查与订阅风险详解**、三层审批、扩展 MCP 工具集、长期记忆与 `agent-memory`、冷迁移与排障 |
| **[docs/HARNESS_PLUGINS.md](docs/HARNESS_PLUGINS.md)** | **对端 Harness 配套插件**：`hermes-acp-v2-nb`（Hermes 网关）与 `dsh-acp-v2-nb`（DeepSeek Harness）安装、构建与隔离测试 |
| **[docs/TESTING.md](docs/TESTING.md)** | **离线测试指南**：全部使用合成数据与本机回环，不接触生产账号 |
| **[docs/JUDGE_PLUGIN.md](docs/JUDGE_PLUGIN.md)** | **附属审查与插话插件（`nonebot-plugin-acp-judge`）**：源码位于 `plugins/nonebot-plugin-acp-judge/`，使用外部按量小模型 API 进行群聊智能旁听插话、出站外审与主动退窗 |

### 对端网关插件安装脚本

`harness_plugins/` 独立于 NoneBot wheel，仅对接原生标准 ACP 后端时无需安装。需要为 Hermes 安装 `hermes-acp-v2-nb` 时，使用显式路径脚本（脚本不探测本机路径、不重启服务）：

```bash
python scripts/install_gateway_plugin.py <plugin-name> --plugins-dir /path/to/gateway/plugins
python scripts/install_gateway_plugin.py <plugin-name> --dest /path/to/gateway/plugins/<plugin-name>
```

附加 `--check` 可只做只读校验；各对端插件的详细构建、配置与隔离测试见 [docs/HARNESS_PLUGINS.md](docs/HARNESS_PLUGINS.md)。

## 特定订阅服务条款与合规使用声明

- **官方桥接边界**：本插件仅作为本地 IM 桥接层，经由用户自行安装的官方 ACP 客户端或标准服务端通信，不绕过官方客户端，不集成或推荐第三方 OAuth 逆向接入方案。
- **个人订阅与按量 API 差异**：部分个人订阅制 CLI 服务条款对“单人独占使用”和“无人值守的周期性自动轮询”有严格限制，与按量付费 API／自托管模型存在明显边界差异。
- **内置合规保护选项**：
  - 针对明确要求仅限订阅者本人私聊独享的特定个人订阅（如部分面向个人订阅的 Gemini／Antigravity 使用场景），插件在 `chat_config.yaml` 提供 `gemini_strict_mode` 开关（配合显式 `master_users`），开启后仅放行主人本人私聊，全部群聊与其他私聊静默跳过且不进入模型。
  - 全部主动巡查（`proactive_interval_sec`）与定时保活（`session_cache_keepalive_sec`）默认保持 `0`（关闭），避免在无人触发时周期性自动请求对端。
- **使用责任**：具体开放范围与功能开关由部署者自行决定与配置，请在启用前核对所购服务的最新服务条款（ToS）。详细风险拆解与推荐配置见 [docs/CONFIGURATION.md#2-定时巡查缓存保活与个人订阅账号风险](docs/CONFIGURATION.md#2-定时巡查缓存保活与个人订阅账号风险)。

## 许可证与归因

本项目采用 MIT 许可证，见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

- 当前独立演进分支：Gray-Hawk
- 上游原作者：gsskk
