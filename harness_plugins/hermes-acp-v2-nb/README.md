# hermes-acp-v2-nb

面向 Hermes 网关的配套插件，用于在标准 `/acp` WebSocket 路由（ACP v2 Preview）上支持 `nonebot-plugin-acp` 的动态上下文扩展。

## 安装

在仓库根目录执行安装脚本（按需替换为实际的 Hermes 插件目录）：

```bash
python scripts/install_gateway_plugin.py hermes-acp-v2-nb --plugins-dir /path/to/hermes-home/plugins
```

使用 `--check` 可校验目标目录的文件是否与仓库一致。安装完成后重启对应的 Hermes 网关进程使其生效。

## 标准路由能力（`/acp`）

插件会在握手阶段声明 `io.nonebot.acp/turnContext`（版本 1），并通过 Hermes 官方 `pre_llm_call` 钩子把当前轮次的可选上下文（`memory`、`recentReferences`、`taskNotes`、`pinnedTasks`）注入到模型请求中，不改动原始用户消息正文或冷回放记录。

冷回放时，Hermes 会保留用户文本与消息 ID，并把相邻文本块合并为单段字符串；工具调用与结果直接从历史转录中读取，不会重复执行工具。

## 兼容旧客户端的私有监听（`/acp/hermes-dialect`）

为兼容早期版本客户端，插件保留了独立的 `/acp/hermes-dialect` 监听与既有绑定（现行 `nonebot-plugin-acp` 默认走标准 `/acp`，不使用该入口）。旧版客户端的握手与扩展约定摘要如下：

- 能力协商：在 `initialize.params._meta["nousresearch.com/hermesDialect"]` 中声明，服务端在 `result.capabilities._meta["nousresearch.com/hermesDialect"]` 中回显，支持 `systemPromptLayouts`、`hermesContext`、`pushReceiptRefs`、`pushReceiptHandoff` 与 `continuation`。
- 回合提交（`_hermes/submit`）：在标准 `PromptRequest` 基础上通过 `_meta["nousresearch.com/turn"]` 传入 `requestId` 与可选的 `hermes_context`（包含 `request_context`、`persisted_notices`、`notices`、`closing_reminder`，总计不超过 65,536 字节 UTF-8）。相同 `requestId` 与载荷重试会复用原回执，变更内容返回冲突。
- 续跑（`_hermes/continue`）：在服务端返回 `continuation: true` 时可用，不传 `prompt`，通过 `_meta["nousresearch.com/turn"]` 指定 `requestId`、`previousAdmissionId`、`previousExecutionGeneration` 与可选 `hermes_context`；父回合须为当前最新已完成回合且代数匹配。
- 控制回执与推送引用：配合 `mcp__nonebot_bridge__submit_control` 发出单次 `submit_control` 实时事件；在 `nb-runs-v1` 布局下支持通过 `PUSH_ACK:<push_ack_ref>` 关联群聊主动推送消息，避免重复展示。

## 验证

离线隔离测试的方法见 [docs/HARNESS_PLUGINS.md#隔离测试](../../docs/HARNESS_PLUGINS.md#隔离测试)。
