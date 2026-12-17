# dsh-acp-v2-nb

面向官方 DeepSeek Harness（`>= 0.2.2-rc.5`）的独立插件包，提供 ACP v2 Preview（`schema-v2.0.0-beta.4`）接入能力。安装后默认关闭传输（`transport: off`），按需在配置中启用 `stdio` 或 `websocket`。

## 通过 stdio 接入（推荐）

需要官方 DSH、Node.js 24.9 及以上版本，以及安装插件时可用的 pnpm。在目标用户的 DSH 环境中执行：

```sh
npm install --global @deepseek-ai/dsh@0.2.2-rc.5
dsh plugin --profile acp add ./dsh-acp-v2-nb-0.1.0-rc.14.tgz
```

将以下配置合并到 `$DSH_HOME/profiles/acp/cordis.patch.yml` 的 YAML 列表中（保留内置的 `acp-app-startup`）：

```yaml
- id: acp
  disabled: true
- id: dsh-acp-v2-nb
  config:
    transport: stdio
    # provider 与 model 留空时自动跟随 DSH 的 agent-default-model 配置
```

执行 `dsh --profile acp --dump-config` 确认 `dsh-acp-v2-nb` 已启用且内置 `acp` 已禁用。在 NoneBot 侧将 `AGENT_ACP_BACKEND` 设为 `standard_stdio`，将 `AGENT_ACP_ARGV` 设为 `dsh` 可执行路径加 `--profile acp` 即可。

## 通过本地 WebSocket 接入（Web／Desktop）

CLI 用户可执行 `dsh plugin --profile web add ./dsh-acp-v2-nb-0.1.0-rc.14.tgz` 安装。使用官方 Desktop 时，可在 Plugins 页填入本地 tarball 的绝对路径，或先启动并退出一次 Desktop 后执行 `dsh plugin --profile desktop add <绝对路径>`（Desktop 配置目录位于 `$DSH_HOME/profiles/desktop`；Web profile 已验证可用，原生 Desktop 图形化安装入口未做实测）。

在对应 profile 的 `cordis.patch.yml` 中加入：

```yaml
- id: dsh-acp-v2-nb
  config:
    transport: websocket
    provider: deepseek-official
    model: deepseek-v4-flash
    websocketPath: /acp
    websocketTokenEnv: DSH_ACP_V2_WS_TOKEN
```

启动进程前通过环境变量注入 `DSH_ACP_V2_WS_TOKEN`（至少 32 位可打印非空白字符，不要把令牌写进 YAML、URL、启动参数或日志）。CLI 启动示例为 `dsh --profile web --host 127.0.0.1 --no-open`。

鉴权与安全限制：

- 仅限本机回环监听与回环 Host，要求请求不带 `Origin` 头并携带 `Authorization: Bearer <token>`。
- 不要通过反向代理对外暴露，也不要在多人共享的不可信主机上开启，因为授权客户端可以拉起本地 MCP 进程。
- 每条 WebSocket 文本帧承载一个 JSON-RPC 对象；路径与鉴权为本插件自定义约定，NoneBot 侧优先推荐上面的 `stdio` 方式。

## 行为说明

- `systemPrompt` 支持 `append` 文本块。使用 `SOUL.md` 时沿用 DSH 原有的 persona 配置加载（`0.2.2-rc.5` 不会自动发现该文件）；冷恢复会话时客户端需重新传入 `append` 与完整 `mcpServers`。
- `_meta["io.nonebot.acp/turnContext"]` 接收 `memory`、`recentReferences`、`taskNotes`、`pinnedTasks` 四个可选字符串字段，用于单轮上下文注入，不写入用户消息正文。
- 会话级 MCP 支持 `stdio` 与 Streamable HTTP（含表单问答），不支持 URL-mode elicitation；会话关闭、断开或 `session/resume` 替换声明时自动释放连接。
- 仅在模型路由与附件服务都支持图片时，握手阶段才声明图片能力。

## 从源码构建

```sh
npm ci --ignore-scripts
npm run build
npm test
npm pack
```

要求 `engines.dsh >= 0.2.2-rc.5`。
