---
translation:
  source: a5dc832f660e
  status: "draft, needs a native reader"
---
# 添加预置连接

适合谁：为设计助手添加可连接系统的贡献者 · 阅读约 13 分钟，测试需要更久

有人在构建智能体时说“它要能在我的 Calendly 上预约”。如果 Agentogami 已经认识这个系统，设计助手会去查一下，打开一张带**登录（Sign in）**按钮的卡片（或一个填写密钥的输入框），用户既不用输入任何地址，也不用读任何 API 文档。这份知识就是**预置连接（ready connection）**：`agentogami/data/connections/` 里每个系统一个小小的 YAML 文件。你添加一个系统的方式，是提交一个只包含这个文件的拉取请求。每个系统不需要引擎代码，每个条目的写法也完全一致。

本指南按字段讲解格式、每个条目都要遵守的规则、离线检查、在线检查，以及拉取请求里该写什么。

## 预置连接现在能做什么

- 设计助手的 `find_connection` 工具会按名称或别名找到对应条目，并告诉设计助手它提供什么、用户如何连接它，以及哪些工具只读、哪些会改动数据。
- 带 `catalog: <slug>` 的 `record_connection_need` 会打开卡片。平台从你的条目里取地址、登录方式和权限范围，绝不取自模型。
- 列出工具时，你的条目中标为只读的工具无需询问就会运行，前提是服务器提供的这些工具与你审核时完全一致（见“已审核摘要”）。其他每个工具都算写操作，每次写入都会先询问用户。

在这个版本中，只有 `kind: mcp` 的条目（供应商自己的远程 MCP 服务器，带登录或密钥）会从目录中打开并做在线检查。其他种类会被格式接受，并由查询显示出来，这样设计助手能告诉用户该怎么做，但它们的连接方式和没有目录时一样。

## 格式，逐字段说明

JSON Schema 是 `agentogami/schemas/connection-entry.schema.json`。一个完整的条目如下：

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
# Its reviewed_digest is what the stand-in server in test_reviewed_digest.py serves; docs/ADDING-A-CONNECTION.md walks
# through it.
catalog_version: 1
slug: example_bookings
name: Example Bookings
also_called: [examplebookings.com, "booking page", scheduling]
what_it_gives: Event types, free slots and bookings.
kind: mcp
reach:
  url: https://mcp.bookings.example.com/mcp
auth:
  type: oauth
scopes:
  read: [bookings.read]
  write: [bookings.write]
tools:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
  read: [list_event_types, get_availability]
  write: [create_booking]
  personal_data: [create_booking]
steps: []
probe: list_event_types
note: >-
  A booking page. list_event_types names the kinds of meeting; get_availability gives the free slots of one kind;
  create_booking books one slot for a named person and asks the client first.
source: https://docs.bookings.example.com/mcp
reviewed: 2026-12-11
```

| 字段 | 含义 |
|---|---|
| `catalog_version` | 始终为 `1`。 |
| `slug` | 文件名去掉 `.yaml`：小写字母、数字和 `_`，以字母开头，最多 32 个字符。它也会成为所连接服务器的名字。 |
| `name` | 人们书写时用的系统名称。 |
| `also_called` | 用户可能使用的其他名称：供应商的域名、产品名、日常用语（“booking page”）。最多 12 个。 |
| `what_it_gives` | 一行话：智能体用它可以读取或做什么。 |
| `kind` | `mcp`（供应商自己的远程 MCP 服务器）、`http`（Web API）、`database` 或 `email`。 |
| `reach.url` | 供应商自己的服务器地址。对 `mcp` 来说，是远程 MCP 端点。必须是 https、公开的主机名，不带查询字符串。 |
| `auth.type` | `oauth`：用户在卡片上登录；服务器必须允许客户端自行注册。`key`：用户在卡片上粘贴一个密钥。`oauth_registered`：服务器需要手动注册的应用；暂不可用。 |
| `auth.header` | 仅用于 `key`：密钥放入的请求头（例如 `X-Api-Key`）。省略时，密钥以 bearer 令牌的形式发送。 |
| `scopes.read`、`scopes.write` | 登录的权限范围。目前卡片只请求读取范围；请只请求能用的最小范围。 |
| `tools.reviewed_digest` | 在线检查打印出来的摘要。`mcp` 必填。 |
| `tools.read` | 只读取的工具。每一个都必须确实只读取：你要为它担保。 |
| `tools.write` | 会改动东西的工具。 |
| `tools.personal_data` | 会显示或接触他人数据的工具（每一个也要列在 `read` 或 `write` 中）。 |
| `steps` | 用于 `key`：最多五个简单的步骤，告诉用户到哪里找到密钥。 |
| `probe` | 一个不需要参数、无害的读取，用来证明连接可用。它必须在 `tools.read` 中。 |
| `note` | 给智能体看的约五行说明：这个系统是做什么的，它的工具如何配合。最多 600 个字符。 |
| `source` | 供应商关于该服务器或 API 的文档页面。 |
| `reviewed` | 你做在线检查的日期。 |

## 每个条目都要遵守的规则

1. **用供应商自己的服务器或 API。** 不用第三方中转，也不用“所有应用合一”的服务。
2. **不含密钥。** 文件里任何地方都不能有密钥、令牌、密码或客户端密文。测试会拒绝看起来像密钥的值。
3. **没有只读标记的工具就是写操作，写操作总会询问用户。** 只有在你确认某个工具只读取之后，并且只有在服务器的工具仍与你的审核结果一致时（见下一节），才可以把它列在 `read` 下。
4. **最小的权限范围。** 先用读取范围；只有智能体需要改动东西时才加写入范围。
5. **要点明他人的数据。** 显示或改动他人记录的工具要列在 `personal_data` 下。
6. **来自服务器的文字不可信。** 平台会把每个工具的描述截断到 1,200 个字符，并在模型读到之前删掉像指令一样的短语。不要把服务器的描述抄进 `note`，请用你自己的话写。

`tools` 中的每个工具恰好属于 `read` 和 `write` 之一。每个地址都必须是 https 和公开地址：不能是 IP 地址、`localhost`，也不能是私有或内部的主机名。

## 已审核摘要

服务器可能在你审核之后修改某个工具：新增参数、改了描述，或者同一个名字背后换了行为。所以你的 `read` 列表只对你当时看到的那些工具成立。在线检查会对每个只读工具的名称、描述和输入 schema（与服务器提供的完全一致）求哈希，并为全部工具打印出一个摘要。你把它粘贴到 `tools.reviewed_digest` 中。

每次用户的智能体列出服务器的工具时，平台都会再对只读工具求一次哈希。如果摘要仍然是你的，那你的只读标记就仍然成立。如果有只读工具变了或者消失了，这个条目的所有工具又都算作写操作（除非服务器自己把它标为只读），于是每次调用都会询问用户，并且会告知设计助手：自审核以来服务器已经变了。你的条目里没有的新工具，总是算写操作。在服务器上增加写工具，不会推翻你的审核。

遇到这种情况，请再运行一次在线检查，看看变了什么，然后提交一个带新摘要的拉取请求。

## 运行离线检查

每个条目都会在测试套件里运行这些检查，不需要网络：

```bash
.venv/bin/python -m pytest tests/connections -q
```

它们检查：每个条目都符合格式、不含看起来像密钥的值、只使用 https 的公开地址、每个工具恰好属于一个类别，并且探测工具在只读工具之中。测试套件的搭建方法见 `CONTRIBUTING.md`。

如果你修改了格式本身（`agentogami/connections.py`），请重新生成 schema 并提交：

```bash
.venv/bin/python -c "from pathlib import Path; from agentogami.connections import schema_text; Path('agentogami/schemas/connection-entry.schema.json').write_text(schema_text())"
```

## 运行在线检查

在线检查会用你自己的测试账号与供应商的服务器通信。它是脚本而不是测试，因为测试套件保持离线。

```bash
# a key entry: the key comes from the environment, never from an argument, and is never printed
CONNECTION_KEY='<your test account key>' .venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml

# a sign-in entry: your browser opens the vendor's sign-in page
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

它会运行离线检查，用平台自己的登录代码（或你的密钥）登录，列出服务器的工具，调用探测工具，并打印：

- 服务器列出的每个工具、你的条目给它的类别，以及服务器是否把它标为只读；
- 探测工具是否有回应；
- 你的只读工具的 `reviewed_digest`。第一次运行时，请确认每个只读工具确实只读取，把摘要粘贴进条目，再运行一次检查。当列出的每个工具都由服务器提供、探测工具有回应、并且摘要一致时，检查就通过了。

登录时，浏览器会回到你本机上的一个一次性地址（127.0.0.1，端口由系统选择）。令牌只留在脚本的内存里，不会被写入或打印。请使用没有真实客户数据的测试账号。

## 拉取请求里该写什么

- 只包含条目文件 `agentogami/data/connections/<slug>.yaml`。
- 在线检查的输出（其中没有密钥或令牌），以及你运行它的日期。
- 每个只读工具一行，说明为什么它只读取；每个 `personal_data` 工具一行，说明它接触的是谁的数据。
- 供应商关于该服务器的文档页面（与 `source` 相同）。

维护者在合并之前会再运行一次在线检查。

下面的完整示例会以填好的这段文字结尾。

## 完整示例

下面把一个条目从头到尾走一遍。“Example Bookings”是虚构的：它并不存在，它的地址都在 `example.com`（保留给示例使用）之下，它的文件放在测试目录里，路径是 `tests/connections/example_bookings.yaml`，绝不会放进 `agentogami/data/connections/`。测试套件用你本机上的一个小型替身服务器来提供它的三个工具，所以下面的输出就是这些检查对它真实打印的内容。你自己的条目要放在 `agentogami/data/connections/<slug>.yaml`，并对照供应商的真实服务器来检查。

### 目前可以添加什么

目前，一个条目可以描述一个用户需要登录的远程 MCP 服务器（`auth.type: oauth`），或是一个接受用户粘贴密钥的远程 MCP 服务器（`auth.type: key`）。设计助手能找到这些条目并打开它们的连接卡片，在线检查也会对它们运行。其他种类的连接（普通的 Web API、需要先向供应商注册客户端的服务器，等等）记录在项目的公开 issue 里。其他种类的条目会被格式接受，也会由设计助手的查询显示出来，但它的卡片不会从目录中打开，在线检查也不会对它运行。

### 1. 写条目

阅读供应商关于其 MCP 服务器的文档页面：它的地址、用户如何登录，以及它请求的权限范围。然后写文件。暂时先不填 `reviewed_digest`（第 4 步里在线检查会把它给你）；第 4 步之后的完整文件是：

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
catalog_version: 1
slug: example_bookings
name: Example Bookings
also_called: [examplebookings.com, "booking page", scheduling]
what_it_gives: Event types, free slots and bookings.
kind: mcp
reach:
  url: https://mcp.bookings.example.com/mcp
auth:
  type: oauth
scopes:
  read: [bookings.read]
  write: [bookings.write]
tools:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
  read: [list_event_types, get_availability]
  write: [create_booking]
  personal_data: [create_booking]
steps: []
probe: list_event_types
note: >-
  A booking page. list_event_types names the kinds of meeting; get_availability gives the free slots of one kind;
  create_booking books one slot for a named person and asks the client first.
source: https://docs.bookings.example.com/mcp
reviewed: 2026-12-11
```

### 2. 判断每个工具是读还是写

按服务器提供的内容，阅读每个工具的描述和参数（在线检查会把它们列出来）。只有当调用一个工具不会在任何地方改变任何东西时，它才是只读的：它不创建、不修改、不发送、不预约、不付款、不删除，也不会去启动会做这些事的东西。如果你不确定，就把它当作写操作；写操作只是在每次调用之前询问用户，所以判断错了只是多点一下，而误判为只读，则会造成一次没人批准的改动。

对于 Example Bookings：

- `list_event_types` 是只读：它返回可以预约的会议类型，不带任何参数。
- `get_availability` 是只读：它返回某一类会议的空闲时段；它唯一的参数只是用来选择类型。
- `create_booking` 是写操作：它预约一个时段，会改动日历并通知被预约的人。它接受姓名和电子邮件地址，所以它也列在 `personal_data` 中。

探测工具是一个不需要参数的只读工具，这样检查就可以什么都不传直接调用它：这里是 `list_event_types`。

### 3. 运行离线检查

```bash
.venv/bin/python -m pytest tests/connections -q
```

当每个条目（包括你的）都符合格式和规则时，它们就会通过：

```text
............................................                            [100%]
44 passed in 4.71s
```

（条目和检查增加之后，这个数字会随之增长。）失败时，会指出条目和问题，例如 `reach.url is not an https address`。

### 4. 运行在线检查并粘贴摘要

```bash
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

第一次运行时，还没有匹配的摘要，所以检查会打印出要粘贴的那一个，并且不会通过：

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
The read tools as served now hash to the digest below. If you reviewed them (each one only reads), paste it into the entry as tools.reviewed_digest and run the check again:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
NOT PASSED: see above.
```

确认这份列表与你的条目一致，并且每个标为 `read` 的工具确实只读取（第 2 步）。然后把 `reviewed_digest:` 那一行的值（连同 `sha256:`）复制到 `tools.reviewed_digest`，再运行一次检查：

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
PASSED: paste this output into your pull request.
```

对于相同的工具，摘要在每台机器上都是一样的，所以维护者运行检查会得到同一行。如果供应商之后改动了某个只读工具，摘要就不再匹配，这些工具会再次询问用户，直到有人重新审核它们并提交新的摘要。

### 5. 提交拉取请求

拉取请求只包含条目文件。针对 Example Bookings 填好的正文如下：

```markdown
Adds the ready connection `example_bookings` (Example Bookings).

Vendor documentation: https://docs.bookings.example.com/mcp

Live check, run on 2026-12-11 with a test account:

    The server lists 3 tool(s):
      create_booking                           write                        no read-only mark
      get_availability                         read                         no read-only mark
      list_event_types                         read                         no read-only mark
    OK: the probe list_event_types answered.
    OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
    PASSED: paste this output into your pull request.

Read tools, and why each only reads:
- list_event_types: returns the kinds of meeting; no parameters, changes nothing.
- get_availability: returns free slots of one kind of meeting; its parameter only picks the kind.

Personal data:
- create_booking: takes the booked person's name and email address.
```

## 下一步

- 准备好提交了吗？拉取请求的步骤见 [CONTRIBUTING.md](../../../CONTRIBUTING.md)。
- 看看智能体如何使用它的工具：[受治理的工具与 MCP](../../MCP-AND-TOOLS.md)。
