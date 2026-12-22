---
translation:
  source: f30881f3fed2
  status: "draft, needs a native reader"
---
# 使用你的智能体

适合谁：智能体已经上线、希望让人或软件与它交流的人 · 10 分钟

一个已上线的智能体有四扇门。每一扇都由你来打开，每一扇背后运行的都是同一个受治理的智能体：同样的工具、审批、预算和限额。

| 入口 | 谁使用 | 你要分享什么 |
|---|---|---|
| [聊天页面](#1-聊天页面) | 客户、同事 | 一个链接 |
| [网站组件](#2-网站组件) | 你网站的访客 | 一行 HTML |
| [API](#3-apiopenai-格式) | 你自己的软件 | 一个基础 URL 和一个密钥 |
| [MCP](#4-mcp) | Claude、Cursor、VS Code 等 AI 应用 | 一个 MCP URL 和一个密钥 |

每个地址在哪里找，取决于智能体运行在哪里。请看文末的[地址：自己的服务器还是托管平台](#地址自己的服务器还是托管平台)。

## 开始之前

- 智能体已经**上线**。上线（Go live）是 Studio 中构建结束时的那张卡片。
- 它是**客户智能体**。内部智能体是给你自己的员工用的：它没有公开的聊天页面、没有网站组件，也没有开发者密钥。
- 服务器在公开地址上提供智能体服务。如果没有，Studio 会显示“Not switched on here”（此处未启用）。参见 [SELF-HOSTING.md](../../SELF-HOSTING.md)。

## 1. 聊天页面

聊天页面是智能体专属的网页。访客不需要账号。

1. 在 Studio 中打开该智能体，进入**设置（Settings）→ 用户触达入口（Where people reach it）**。
2. 打开**公开链接**。Studio 会请你确认，因为拿到链接的任何人都能使用这个智能体，他们的聊天会花掉你的预算。
3. 点击**复制链接（Copy link）**并分享出去。

链接以 `/chat` 结尾。例如，托管平台上是 `https://<your-host>/agents/<agent-slug>/chat`，智能体 appliance 上是 `http://<your-host>:8080/chat`。

智能体 appliance 上没有 Studio。如果智能体的部署文件声明了 `public_widget`，聊天页面就是开启的，地址是你在 `APPLIANCE_PUBLIC_URL` 中设置的那个。

访客按地址限流，所以一个访客用不光你的预算。Appliance 对同一个地址每分钟允许 10 个新会话、20 条消息和 30 次补全。托管平台每分钟允许 120 次组件调用。超过限额时，返回 `429`，并带 `Retry-After` 响应头。

## 2. 网站组件

网站组件是一个出现在你自己网站上的聊天按钮。它绘制在自己的 shadow root 里，所以你网站的样式和组件的样式互不影响。

1. 按上面的方法打开公开链接。组件要用到它。
2. 在**设置 → 用户触达入口**中，把你的网站加入**允许的网站**，例如 `https://www.example.com`。点击**允许并重启（Allow and restart）**。不在列表里的网站不会显示聊天，浏览器控制台会说明原因。在 appliance 上，把你的网站写进 `APPLIANCE_WIDGET_ORIGINS`，用逗号分隔。
3. 复制 Studio 显示的代码片段，粘贴到你的页面里。它的样子是：

```html
<script src="https://<your-host>/agents/<agent-slug>/widget.js" data-key="PUBLIC_KEY" data-host="https://<your-host>/agents/<agent-slug>" async></script>
```

请一定从 Studio 里复制真实的那一行：其中带着你的智能体自己的 `data-key`。`data-key` 是专为组件生成的公开密钥。它不是 API 密钥，放在页面里是安全的。当智能体挂在某个路径下提供服务时（托管平台上就是这样），会出现 `data-host` 属性。

如果你的网站有用户登录，网站的**服务器**还可以把用户是谁传过来，让组件认得他。它会发送 `data-user-id`、`data-user-ts` 和 `data-user-hmac`，用只保存在你服务器上的身份密钥签名。永远不要在浏览器里计算它们。签名函数是 [`agentogami/hosts/delivery_widget.py`](../../../agentogami/hosts/delivery_widget.py) 中的 `sign_identity`。

## 3. API（OpenAI 格式）

你的软件可以用任何 OpenAI 客户端与智能体对话。智能体在 `POST /v1/chat/completions` 上回答，并在 `GET /v1/models` 中列出自己。

### 获取密钥

1. 在 Studio 中打开**连接你的软件（Connect your software）**。它会列出你已上线的智能体。
2. 选择智能体，点击**创建密钥（Create key）**。给它起个名字，例如“订单系统”。
3. 复制密钥。它只显示**一次**。请把它放在你的服务器上，永远不要放进浏览器或应用里。

平台密钥以 `alk_` 开头。一个密钥只属于一个智能体。每个智能体最多可以有 50 个有效密钥，点击**吊销（Revoke）**会立即让某个密钥失效。

同一个面板还会显示准确的基础 URL、可直接复制的示例，以及一个**测试连接（Test connection）**按钮。

### curl

```bash
curl "https://<your-host>/agents/<agent-slug>/v1/chat/completions" \
  -H "Authorization: Bearer $AGENTOGAMI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "agent", "user": "customer-1042",
       "messages": [{"role": "user", "content": "Where is my order 4417?"}]}'
```

### Python

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="https://<your-host>/agents/<agent-slug>/v1",
    api_key=os.environ["AGENTOGAMI_API_KEY"],
)

answer = client.chat.completions.create(
    model="agent",
    user="customer-1042",  # one id per customer
    messages=[{"role": "user", "content": "Where is my order 4417?"}],
)
print(answer.choices[0].message.content)
```

### JavaScript

```javascript
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "https://<your-host>/agents/<agent-slug>/v1",
  apiKey: process.env.AGENTOGAMI_API_KEY,
});

const answer = await client.chat.completions.create({
  model: "agent",
  user: "customer-1042", // one id per customer
  messages: [{ role: "user", content: "Where is my order 4417?" }],
});
console.log(answer.choices[0].message.content);
```

### 智能体如何理解你的请求

- **智能体自己保存对话。** 只发送新的消息。智能体已经保存了之前的轮次，所以每个请求只会用到最后一条 `user` 消息。
- **为你的每一位客户发送 `user`。** 一个密钥代表你的整个系统。对话由密钥和 `user` 字段（或 `X-Agentogami-Session` 请求头）来确定。没有它的话，两位都以“你好”开头的客户会共用一场对话。
- **`model` 的名称会被忽略。** 智能体以它自己的身份回答。`GET /v1/models` 会列出它的名字。
- **`tools`、`functions` 以及不等于 1 的 `n` 会被拒绝**，返回 `400`。智能体的工具是智能体本身的一部分，不属于请求。
- **支持流式输出。** 设置 `stream: true`。
- **来源。** 每个回答都带有 `x_agentogami.citations`，是一个 `{title, url}` 列表。

### 回答较慢与审批

回答不会丢失，API 也绝不会仅仅因为慢就返回 5xx。

- **回答较慢**时，返回 `202`，带一句固定的“仍在处理”的话，以及 `x_agentogami: {run_id, status: "working"}`。运行会继续进行。之后用同一个密钥通过 `GET /agents/<agent-slug>/v1/runs/<run_id>` 读取结果。
- **需要审批的写操作**返回 `200`，带 `x_agentogami: {run_id, status: "waiting_approval"}`。由人在 Studio 中批准。调用方和模型都永远无法批准它。然后按它的 id 读取这次运行。

### 限额

以下是托管平台的限额。全部按密钥计算，并按滑动的一分钟统计。参见 [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md) 中的“Developer platform”。

| 限额 | 数值 |
|---|---|
| 启动一次运行的提问 | 每分钟 30 次 |
| 任何类型的请求 | 每分钟 120 次 |
| 同时在生成的回答 | 4 个 |
| 每个智能体的有效密钥 | 50 个 |
| 每个地址的错误密钥 | 每分钟 10 次，之后返回 `429` |

### 错误

错误使用 OpenAI 的错误格式：`{"error": {"message", "type", "code"}}`。

| 状态码 | 错误代码 | 该怎么办 |
|---|---|---|
| `401` | `invalid_api_key` | 密钥有误、已被吊销，或属于另一个智能体。返回内容绝不会说明是哪一种。 |
| `400` | `unsupported_parameter` | 去掉 `tools`、`functions` 或 `n`。 |
| `403` | `internal_agent` | 内部智能体不接受开发者密钥。 |
| `409` | `session_busy` | 智能体仍在写这场对话的回答。请等待 `x_agentogami.run_id` 所指的那次运行。 |
| `429` | `rate_limit_exceeded`、`too_many_concurrent_runs`、`agent_busy` | 等待 `Retry-After` 响应头里的秒数，然后重试。 |
| `503` | `agent_unavailable` | 智能体此刻没有在提供服务，例如正在重启。`Retry-After` 会告诉你何时重试。 |

托管平台返回的 `429` 还会带上 `X-RateLimit-Limit`、`X-RateLimit-Remaining` 和 `X-RateLimit-Reset`。

## 4. MCP

MCP 让 Claude、Cursor 或 VS Code 这样的 AI 应用向你的智能体提问。智能体提供一个无状态的 **Streamable HTTP** MCP 服务器。

- **地址：** 托管平台上是 `https://<your-host>/agents/<agent-slug>/mcp`，单个智能体上是 `/mcp`。
- **密钥：** 与 API 使用同一个密钥，以 `Authorization: Bearer <key>` 发送。
- **工具：** `ask(message, conversation_id?)` 发送一条消息，并返回带来源的回答。`get_run(run_id, wait_s?)` 查看一次仍在处理中的运行。
- **资源：** `agent://card` 描述这个智能体。
- **受治理：** MCP 客户端永远无法批准写操作。写操作要等 Studio 里的人来处理。

“连接”面板会显示 MCP 的 URL，以及每个应用的现成示例。如果某个智能体还没有启用 MCP，请把智能体停止后再启动一次。

### Claude Code

```bash
claude mcp add --transport http --scope project my-agent \
  'https://<your-host>/agents/<agent-slug>/mcp' \
  --header 'Authorization: Bearer ${AGENTOGAMI_API_KEY}'
```

单引号很重要：这样 Claude Code 在 `.mcp.json` 里保存的是变量名，而不是密钥本身。

### Cursor

保存为 `.cursor/mcp.json`：

```json
{
  "mcpServers": {
    "my-agent": {
      "url": "https://<your-host>/agents/<agent-slug>/mcp",
      "headers": { "Authorization": "Bearer ${env:AGENTOGAMI_API_KEY}" }
    }
  }
}
```

“连接”面板里还有 Claude Desktop、VS Code、Windsurf 和 Python 的示例。

### MCP 限额

- `ask` 会启动一次运行，所以计入该密钥每分钟 30 次运行的限额。
- `ask` 最多等待回答 50 秒。超过之后，它返回 `status: working` 和一个 `run_id`。用带 `wait_s`（0 到 60 秒）的 `get_run` 来等待结果。
- 来自其他网站的浏览器请求会被拒绝，返回 `403`。

## 地址：自己的服务器还是托管平台

| 智能体运行在哪里 | 聊天页面 | 网站组件 | API 和 MCP | 密钥 |
|---|---|---|---|---|
| **带 Studio 的平台**（托管的，或者你自己搭建、已配置好上线） | `https://<host>/agents/<slug>/chat` | `https://<host>/agents/<slug>/widget.js` | `https://<host>/agents/<slug>/v1` 和 `/mcp` | `alk_...`，在**连接你的软件**中创建 |
| **智能体 appliance**（一个智能体，一个容器） | `http://<host>:8080/chat` | `http://<host>:8080/widget.js` | `http://<host>:8080/v1` 和 `/mcp` | `ak_...`，由所有者在 `/console` 的控制台中创建 |

- **`<slug>` 是智能体的公开地址词。** 它是智能体的名字加六个随机字符。Studio 会显示它。它不是秘密，也不提供访问权限：每次调用 API 仍然需要密钥。
- **自己运行。** 默认的 Docker Compose 部署会运行 Studio 和设计助手。在运营者设置好 `AGENTOGAMI_SECRET_DEVELOPER_GATEWAY` 和 `AGENTOGAMI_PUBLIC_URL` 并运行上线部署器之前，Studio 在密钥一项上会显示“Not switched on here”。参见 [SELF-HOSTING.md](../../SELF-HOSTING.md)。如果只想提供一个智能体而不做这些，就把它打包成 appliance：[`deploy/appliance/README.md`](../../../deploy/appliance/README.md)。
- **使用托管平台。** Studio 会在智能体的“连接”面板里显示准确的地址。
- **在反向代理之后。** 只有当代理会覆盖 `X-Forwarded-For` 时，才设置 `AGENTOGAMI_TRUST_PROXY=1`。不设置的话，访客限流无法区分不同访客，平台的公开聊天入口会保持关闭。

## 关闭某一扇门

| 入口 | 如何关闭 |
|---|---|
| 聊天页面和网站组件 | **设置 → 用户触达入口 → 关闭公开链接。** 两者一起停止。在 appliance 上，聊天渠道来自智能体的部署文件（`public_widget`）：参见 [`deploy/appliance/README.md`](../../../deploy/appliance/README.md) 中的“The chat channel”。 |
| 某一个网站上的组件 | 把该网站从允许的网站中删除。 |
| API 和 MCP | 在**连接你的软件**中**吊销**密钥。吊销立即生效。在 appliance 上，由所有者在控制台中吊销。 |
| 全部 | 在 Studio 中**停止**智能体。它的数据会保留。 |

## 下一步

- [自托管](../../SELF-HOSTING.md)：生产环境设置、团队登录和 appliance。
- [编写受治理的工具与 MCP](../../MCP-AND-TOOLS.md)：人们接触到智能体之后，它能做什么。
- [参考参数](../../REFERENCE-PARAMETERS.md)：每个限额，以及它的来源。
