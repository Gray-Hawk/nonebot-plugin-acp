# 离线测试

在独立的 Python 虚拟环境中装好运行依赖即可跑完主测试集，全程不需要真实机器人账号或 Agent 凭据。

如需跑全量协议与配置测试，需额外安装 `agent-client-protocol>=1.1.0,<2`、`jsonschema>=4.18,<5`、`python-dotenv`、`nonebot-plugin-alconna`、`nonebot-adapter-onebot` 和 `nonebot-adapter-milky`。向量记忆测试需安装 `[memory]` 依赖（缺少本地模型夹具的用例会自动跳过）；打包边界测试需要带 `pip`、`setuptools>=61`、`wheel` 的构建环境。

## 准备公开 Schema 夹具

协议帧校验用例会核对 [ACP v2 Preview 发布页](https://github.com/agentclientprotocol/agent-client-protocol/releases/tag/schema-v2.0.0-beta.4) 对应提交的两份公开 schema 文件（带 SHA-256 校验）：

```sh
scratch=$(mktemp -d)
mkdir -p "$scratch"/{home,data,cache,config,custom,schema,frames}
base=https://raw.githubusercontent.com/agentclientprotocol/agent-client-protocol/840484ff59b3deb1314d1a74e351cd16ef052b30/schema/v2
curl -fLSs "$base/schema.json" -o "$scratch/schema/schema.json"
curl -fLSs "$base/meta.json" -o "$scratch/schema/meta.json"
```

## 运行全量测试

在仓库根目录执行（请确保当前 shell 没有真实部署环境变量或 `.env` 文件）：

```sh
HOME="$scratch/home" XDG_DATA_HOME="$scratch/data" XDG_CACHE_HOME="$scratch/cache" \
XDG_CONFIG_HOME="$scratch/config" AGENT_PLUGIN_CUSTOM_DIR="$scratch/custom" \
ACP_WIRE_SCHEMA_DIR="$scratch/schema" ACP_WIRE_CAPTURE_DIR="$scratch/frames" \
RELEASE_BUILD_PYTHON=/path/to/build-venv/bin/python \
/path/to/test-venv/bin/python -B -m unittest discover -s tests -t . -v
```

测试目录中的所有号码、昵称、消息与凭据均为合成数据，请勿替换为真实聊天样本。

## 专项与配套插件测试

- **文件、视频与双协议重投**：在同一隔离环境下运行：

```sh
/path/to/test-venv/bin/python -B -m unittest -v tests.test_milky_file_transfer tests.test_video_file_ref
```

- **对端配套插件**：见 [对端配套插件测试](HARNESS_PLUGINS.md#隔离测试)。
- **附属审查与插话插件**：见 [附属审查与插话插件测试](JUDGE_PLUGIN.md#测试)。
