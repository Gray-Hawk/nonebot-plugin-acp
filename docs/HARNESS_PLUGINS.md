# 对端 Harness 配套插件（`harness_plugins/`）

仓库根目录的 `harness_plugins/` 放的是装在**对端 Agent 进程里**的配套插件，与 NoneBot 主插件分开安装。如果你的后端本身已经支持标准 ACP，不需要装这里任何插件。

## hermes-acp-v2-nb（Hermes 网关配套插件）

给 Hermes 网关补齐标准 `/acp` 路由与动态上下文注入能力，不改动 Hermes 核心源码。详细说明见 [`harness_plugins/hermes-acp-v2-nb/README.md`](../harness_plugins/hermes-acp-v2-nb/README.md)。

安装与检查（需显式指定目标插件目录，脚本不会自动重启服务）：

```bash
python scripts/install_gateway_plugin.py hermes-acp-v2-nb --plugins-dir /path/to/hermes-home/plugins
python scripts/install_gateway_plugin.py hermes-acp-v2-nb --plugins-dir /path/to/hermes-home/plugins --check
```

安装完成后重启对应的 Hermes 网关进程即可生效。

## dsh-acp-v2-nb（DeepSeek Harness 配套插件）

给 DeepSeek Harness（DSH）提供标准 ACP v2（stdio 与本地 WebSocket 双入口）和动态上下文扩展，同样不改 DSH 核心代码。安装与配置说明见 [`harness_plugins/dsh-acp-v2-nb/README.md`](../harness_plugins/dsh-acp-v2-nb/README.md)。

构建与打包：

```bash
cd harness_plugins/dsh-acp-v2-nb
npm ci --ignore-scripts
npm run build
npm test
npm pack
```

## 隔离测试

运行 Hermes 配套插件的测试需要备好对应版本的 [Hermes 源码与依赖](https://github.com/NousResearch/hermes-agent) 及 NoneBot 测试依赖。请在空目录中隔离 `HOME`、`HERMES_HOME`、`XDG_DATA_HOME`、`XDG_CACHE_HOME` 与 `AGENT_PLUGIN_CUSTOM_DIR` 后执行：

```sh
/path/to/mixed-test-venv/bin/python -B -m unittest discover \
  -s /path/to/repo/harness_plugins/hermes-acp-v2-nb/tests -v
```

测试全部使用本地合成数据，不连真实 Agent 服务或 QQ。
