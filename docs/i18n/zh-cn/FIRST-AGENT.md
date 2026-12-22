---
translation:
  source: c387251f5905
  status: "draft, needs a native reader"
---
# 你的第一个智能体：从克隆仓库到得到回答

适合谁：想看引擎运行自己所写工具的 Python 开发者 · 阅读约 5 分钟，跟着操作约 10 分钟

一共五步：安装、创建项目、写一个工具、启动服务、与智能体对话。你需要 Python 3.12、一个 Anthropic API 密钥，以及 Docker（或者你自己的、带 pgvector 的 Postgres 16 数据库）。

## 1. 安装

在本仓库的克隆目录中执行：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[kernel,service]"
```

## 2. 创建项目

```bash
agentogami new my-agent --dir ../my-agent
cd ../my-agent
```

项目里有一个智能体（`agent.yaml`）、它的提示词（`prompts/system.md`）、一个工具（`text.word_count`，位于 `src/my_agent/tools/words.py`）以及部署文件。项目自带的 `README.md` 会说明每个文件的作用。

## 3. 写一个工具

创建 `src/my_agent/tools/units.py`：

```python
from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class Distance(BaseModel):
    km: float


@tool(ToolSpec(name="units.km_to_miles", version="1", input_model=Distance, effect=EffectClass.READ,
               scopes=frozenset({"units.read"}), approval=NEVER))
async def km_to_miles(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Convert a distance in kilometres to miles."""
    args = Distance.model_validate(action.prepared.args)
    return ToolOutcome.success(receipt=None, model_result=f"{args.km * 0.621371:.2f} miles")
```

在 `src/my_agent/tools/__init__.py` 中加一行，让智能体的工具模块包含它：

```python
from my_agent.tools.units import km_to_miles
```

再在 `prompts/system.md` 中加一行，让智能体知道何时使用它：

```text
When you are asked to convert kilometres to miles, call the units.km_to_miles tool and report its result.
```

工具收到的是 `AuthorizedAction`：这是已经校验并授权的参数，而不是模型输出的原始文本。会改动外部系统的工具（写操作）要声明自己如何获得批准，参见 [MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md) 和项目里的 `write_tools.py` 示例。

## 4. 启动服务

把模型密钥设置到环境变量中（绝不要写进文件），然后启动开发主机：

```bash
export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=sk-ant-...
agentogami dev
```

`agentogami dev` 会做这些事：

- 在 `http://127.0.0.1:8000` 上提供智能体服务，仅限本机访问（公网地址会被拒绝），API 参考文档在 `http://127.0.0.1:8000/api/docs`；
- 如果设置了 `AGENTOGAMI_SECRET_POSTGRES_DSN`，就使用它所指的数据库；否则在 `127.0.0.1` 上启动一个一次性的 Postgres 容器（`pgvector/pgvector:pg16`），数据只放在内存里，停止 dev 时容器会被删除；
- 运行数据库迁移；
- 把一个新的本地令牌写入 `.agentogami/dev-token`，只有你本人可读。这个令牌只对当前的 dev 进程有效：以其他方式启动的主机会拒绝它，下一次启动 dev 时会写入新的令牌。`.gitignore` 已经列出了该文件夹。

其他选项：用 `agentogami dev --port 8010` 换一个端口。按 Ctrl+C 停止。它不会在文件改动后自动重载：请先停止再重新启动。

## 5. 与智能体对话

在第二个终端里，进入项目文件夹（并激活同一个虚拟环境）：

```bash
agentogami run
```

```text
you> How far is 42 km in miles?
agent> 42 km is 26.10 miles.
```

`agentogami run` 使用主机自己的 HTTP 路由，并带上 `.agentogami/dev-token` 中的令牌。当某个操作在等待批准时，它会把该操作显示出来并询问你；你的回答会发到主机的审批路由，和审批人的操作一样。输入 `exit` 退出。要用其他端口：`agentogami run --url http://127.0.0.1:8010`。

## 可选：带类型的（JSON）回答

当另一个程序要读取智能体的回答时，可以在 `agent.yaml` 中用 JSON Schema（Draft 2020-12，根节点为对象）说明回答的结构：

```yaml
output:
  always: true
  schema:
    type: object
    properties:
      km: { type: number }
      miles: { type: number }
    required: [km, miles]
    additionalProperties: false
```

在 `prompts/system.md` 中告诉智能体用这个对象来回答。停止 dev，再重新启动，然后提问：

```text
you> How far is 10 km in miles?
agent> {"km":10,"miles":6.21}
```

- 如果回答是 JSON 对象，会在保存之前按 schema 校验。不合格的回答会连同问题清单一起退回给模型，一次运行最多重试三次输出。
- 设为 `always: true` 时，不是 JSON 对象的回答也会被要求重答。省略它（即 `false`）则适用于有时用普通文字回答的智能体。
- 重试用完后，这次运行会失败，也不会保存任何回答。`agentogami run` 会打印 `the run ended failed (output_invalid)`。
- 回答本身仍然是字符串，也就是 JSON 文本。请在你的程序里自行解析。

## 下一步

- 把它交到用户面前：[USE-YOUR-AGENT.md](../../USE-YOUR-AGENT.md)。
- 像 CI 那样检查项目：`agentogami check --env dev`。
- 换一个模型或提供方：[PROVIDERS.md](../../PROVIDERS.md)。
- 工具、审批和 MCP 服务器：[MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md)。
- 引擎如何工作、它保证什么：[ARCHITECTURE.md](../../ARCHITECTURE.md)。
