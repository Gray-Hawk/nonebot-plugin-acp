# 对端 Harness 配套插件（`harness_plugins/`）

仓库根目录的 `harness_plugins/` 存放跑在**对端 Agent Harness 进程内**的配套插件，与 NoneBot 主插件包（`nonebot-plugin-acp`）分开安装。仅对接原生支持标准 ACP 的后端时无需安装本目录中的任何插件；不修改任何对端上游核心文件。

## hermes-acp-v2-nb（Hermes 网关配套插件）

面向 Hermes 网关的 ACP v2 Preview 适配插件，通过标准 `/acp` 路由和官方 `pre_llm_call` 钩子承接 `io.nonebot.acp/turnContext` 动态上下文扩展与冷回放，同时保留旧私有方言端点以兼容历史客户端。包内技术细节见 [`harness_plugins/hermes-acp-v2-nb/README.md`](../harness_plugins/hermes-acp-v2-nb/README.md)。

安装与校验（目标路径需显式指定，脚本不重启服务）：

```bash
python scripts/install_gateway_plugin.py hermes-acp-v2-nb --plugins-dir /path/to/hermes-home/plugins
python scripts/install_gateway_plugin.py hermes-acp-v2-nb --plugins-dir /path/to/hermes-home/plugins --check
```

装完后需重启对应实例的 Hermes 网关进程使其生效。

## dsh-acp-v2-nb（DeepSeek Harness 配套插件）

面向 DeepSeek Harness（DSH）的独立 Bundle 插件，在不修改 DSH 核心代码的前提下提供标准 ACP v2 Preview（stdio 与本地 WebSocket 双入口）以及 `io.nonebot.acp/turnContext` 上下文扩展。包内安装与配置细节见 [`harness_plugins/dsh-acp-v2-nb/README.md`](../harness_plugins/dsh-acp-v2-nb/README.md)。

构建与打包：

```bash
cd harness_plugins/dsh-acp-v2-nb
npm ci --ignore-scripts
npm run build
npm test
npm pack
```

## 隔离测试

Hermes 配套插件的隔离测试需使用匹配接口的 [Hermes 源码与依赖](https://github.com/NousResearch/hermes-agent)；混合夹具还需安装 NoneBot 测试依赖。在中立目录运行，为测试新建独立 `HOME`、`HERMES_HOME`、`XDG_DATA_HOME`、`XDG_CACHE_HOME`、`AGENT_PLUGIN_CUSTOM_DIR`，并仅开放 loopback：

```sh
/path/to/mixed-test-venv/bin/python -B -m unittest discover \
  -s /path/to/repo/harness_plugins/hermes-acp-v2-nb/tests -v
```

上述套件使用合成数据，不验证对接真实 Agent 服务或 QQ。
