# DSH ACP v2 外挂

`dsh-acp-v2-nb` 是面向官方 DeepSeek Harness（`>= 0.2.2-rc.5`）的独立 Bundle，提供 ACP v2 Preview（`schema-v2.0.0-beta.4`）。不修改或替换内置 `@deepseek-ai/dsh-acp`。Bundle 安装后默认 `transport: off`，不会抢占 stdin，也不会开放端口。

## CLI：ACP stdio

需要官方 DSH、Node.js 24.9 或更高版本，以及安装 Bundle 时可用的 pnpm。校验候选随包提供的 `SHA256SUMS` 后，在隔离的 `DSH_HOME` 或目标用户自己的 DSH 配置目录执行：

```sh
npm install --global @deepseek-ai/dsh@0.2.2-rc.5
dsh plugin --profile acp add ./dsh-acp-v2-nb-0.1.0-rc.14.tgz
```

将以下两行配置合并到 `$DSH_HOME/profiles/acp/cordis.patch.yml` 的 YAML 列表中。保留内置 `acp-app-startup`：它提供参数解析、`--help` 和 stdin EOF 生命周期。

```yaml
- id: acp
  disabled: true
- id: dsh-acp-v2-nb
  config:
    transport: stdio
    # provider 与 model 留空时自动跟随 DSH 官方 agent-default-model 配置
```

`dsh --profile acp --dump-config` 应显示 `dsh-acp-v2-nb` 和被禁用的内置 `acp`。NoneBot 侧将 `AGENT_ACP_BACKEND` 设为 `standard_stdio`，将 `AGENT_ACP_ARGV` 设为官方 `dsh` 可执行文件加 `--profile acp`，其余会话、MCP 和模型设置沿用部署配置。不在 shell 终端手输 ACP 帧。

## Web／Desktop：本地 WebSocket

CLI 以 `dsh plugin --profile web add ./dsh-acp-v2-nb-0.1.0-rc.14.tgz` 安装。官方 Desktop 的 Plugins 页使用同一 `plugin-manager`，在安装输入框填写本地 tarball 的绝对路径；也可先正常启动一次 Desktop、完全退出，再执行 `dsh plugin --profile desktop add …`。实际桌面配置目录是 `$DSH_HOME/profiles/desktop`，不是 `$DSH_HOME/profiles/web`。本候选已在官方 Web profile 实跑，未在原生 Desktop 安装器中实跑。

在目标 profile 的 `cordis.patch.yml` 中添加：

```yaml
- id: dsh-acp-v2-nb
  config:
    transport: websocket
    provider: deepseek-official
    model: deepseek-v4-flash
    websocketPath: /acp
    websocketTokenEnv: DSH_ACP_V2_WS_TOKEN
```

启动 DSH／Desktop 的进程环境中安全注入 `DSH_ACP_V2_WS_TOKEN`（至少 32 个可打印非空白字符；密钥示例为 `[REDACTED]`）。不要把令牌写入 YAML、URL、启动参数或日志。CLI 使用 `dsh --profile web --host 127.0.0.1 --no-open`；Desktop 使用自己的环回监听端口。`webServer.registerUpgrade` 不自动继承 `/api` 的鉴权，本插件额外要求环回监听、环回 Host、无 `Origin` 且必须持有效 `Authorization: Bearer [REDACTED]`。不可通过反向代理对外转发，也不要在不可信用户共享的环境开放本入口：授权 ACP 对端可以要求启动本地 MCP stdio 进程。

WebSocket 每条文本消息承载一个标准 ACP JSON-RPC 对象，不需要换行，路径及鉴权是本 Bundle 的部署约定，不是对 ACP WebSocket RFD 的合规声明。Desktop UI 无须作为 ACP 客户端；ACP 由本地外部客户端接入。NoneBot 侧主推 stdio 接入。

## 会话行为与边界

- `systemPrompt` 只支持标准 `append` 和文本块。DSH 自己提供的默认头与部署人格继续保留。如果使用 `SOUL.md`，仍由部署通过原有 persona 配置加载其内容；官方 `0.2.2-rc.5` 不自动发现该文件。冷恢复时请按 ACP 规范重新提交 append 文本和完整 `mcpServers`，Bundle 不另存一份策略或凭据。
- `_meta["io.nonebot.acp/turnContext"]` 只允许 `memory`、`recentReferences`、`taskNotes`、`pinnedTasks` 字符串。DSH 原生日志会保留历史 `runtime-context` 快照；不复制进 ACP `user_message`。压缩在真实模型请求边界排除本 Bundle 的命名贡献，但不会删除助手在正常对话里主动复述的内容。
- 会话级 MCP 使用标准 MCP SDK，支持 stdio、Streamable HTTP 和表单问答，不支持 URL-mode elicitation 或未知 MCP transport。会话关闭、连接结束或用 `session/resume` 替换声明时释放连接与工具。NB 可用标准 `session/close` 后新建会话执行重置；此 Bundle 不新增私有重置帧，也不冒充不存在的原生 `/clear` 命令。
- Web／Desktop 使用随官方发布的 `standard` Agent preset；没有挂载 preset registry 的 ACP profile 沿用官方 ACP 主机层。模型的真实路由和附件服务都支持图片时，握手才广告图片能力。

## 源码构建

```sh
npm ci --ignore-scripts
npm run build
npm test
npm pack
```

`engines.dsh` 声明为 `>=0.2.2-rc.5`。DSH profile 由官方 package resolver 提供共享 host peers，不在 profile 重装核心包。npm 将这些 peers 标为可由宿主提供；开发目录使用同系列 dev dependencies 做独立编译。
