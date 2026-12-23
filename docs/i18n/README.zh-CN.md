<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="56">
  </picture>
</p>

<!-- translation: source=535f325174c3, status="draft, needs a native reader" -->
<p align="center"><sub>本译文是草稿，尚未经母语者审校。以英文 README 为准。</sub></p>

<h3 align="center">描述你的工作，Agentogami 为你的业务构建、测试并运行 AI 智能体。</h3>

<p align="center">
  名为 Brain 的 AI 会向你提问，构建智能体，测试它，并把它上线为聊天页面、网站组件、API 和 MCP 服务器。<br>
  审批、支出上限和机密由引擎强制执行，而不是交给模型自行遵守。
</p>

<p align="center">
  <a href="https://app.agentogami.com"><b>试用 Agentogami Cloud</b></a> ·
  <a href="#快速开始"><b>用 Docker 自托管</b></a> ·
  <a href="https://agentogami.github.io/agentogami/zh-cn/"><b>文档</b></a>
</p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-4F46E5.svg" alt="License: Apache 2.0"></a>
  <a href="https://github.com/agentogami/agentogami/actions/workflows/ci.yml"><img src="https://github.com/agentogami/agentogami/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://github.com/agentogami/agentogami/discussions"><img src="https://img.shields.io/badge/GitHub-Discussions-4F46E5.svg?logo=github" alt="GitHub Discussions"></a>
  <!-- Discord badge, once the server's invite link exists:
  <a href="DISCORD_INVITE_URL"><img src="https://img.shields.io/badge/chat-Discord-5865F2.svg?logo=discord&logoColor=white" alt="Discord"></a> -->
</p>

<p align="center"><sub>
  <a href="../../README.md">English</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.ja.md">日本語</a> ·
  <b>简体中文</b> ·
  <a href="README.fr.md">Français</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.ar.md">العربية</a>&lrm; ·
  <a href="README.fa.md">فارسی</a>&lrm; ·
  <a href="README.de.md">Deutsch</a>
</sub></p>

<p align="center">
  <img src="../assets/screenshots/studio-designer.png" alt="Studio：Brain 为一家花店构建了帮助智能体，17 道测试题通过了 16 道，已准备好上线" width="100%">
  <br><sub>左边是你与 Brain 的对话。它构建智能体、运行自测，并在右边显示报告。何时上线由你决定。</sub>
</p>

## 快速开始

你需要 Docker 和一个模型密钥，例如来自 [OpenRouter](https://openrouter.ai) 的密钥。

**1. 获取代码**

```bash
git clone https://github.com/agentogami/agentogami.git && cd agentogami
```

**2. 启动**

```bash
docker compose up -d --wait
```

这会启动 Studio、Brain、PostgreSQL 和上线服务，并在 Studio 开始应答时返回。它使用现成的镜像；如果无法拉取，就从你的副本构建。改过代码？运行 `docker compose up --build -d --wait`。

**3. 打开 Studio，添加你的密钥**

打开 <http://127.0.0.1:8080>，用令牌 `agm-local-dev-token` 登录。打开 **运营者区域 → 模型与密钥（Operator → Models and keys）**，添加你的模型密钥：Brain 会立即使用它，无需重启。然后在输入框中描述你想要的智能体，之后的工作交给 Brain。智能体构建完成后，点击 **上线（Go live）**，Studio 会显示它的聊天页面，例如 <http://127.0.0.1:8100/chat>。

8080 端口被占用？在 `.env` 文件中设置 `STUDIO_PORT=8090`（可复制 [`.env.example`](../../.env.example)），然后打开 8090 端口。在把服务器分享给别人之前，也请在那里设置你自己的 `STUDIO_ACCESS_TOKEN`。密钥、第一天的支出上限和上线的说明见 [自托管](https://agentogami.github.io/agentogami/zh-cn/self-hosting/)；其他模型配置和开发者工作区见 [快速开始指南](https://agentogami.github.io/agentogami/zh-cn/quickstart/)。

## 你能得到什么

| | | |
|---|---|---|
| **Brain 为你构建**<br>它会询问你的业务，然后编写智能体、它的知识和它的测试题。改动请直接用平实的话告诉它。 | **上线前的自测**<br>Brain 用测试题运行智能体，并把报告展示给你。上线由你点击决定。 | **四种接入已上线智能体的方式**<br>可以分享的聊天页面、用于你网站的组件、OpenAI 风格的 API，以及供 Claude、Cursor 或 VS Code 使用的 MCP 服务器。 |
| **对动作的审批**<br>会改变某些东西的动作，要等人批准确切的参数之后才会执行。参数一改，就需要新的审批。 | **支出上限**<br>每一次模型调用在发送之前都会先对照预算检查。每个智能体都有每日上限和每次回答的上限。 | **来自你的网站和文件的知识**<br>网站页面和文档（PDF、Word、文本）会变成可搜索的知识，回答会注明来源。 |
| **开放格式的技能**<br>用 Agent Skills 格式的一个文字文件夹教会智能体一项工作。技能会按其哈希进行检查和固定，而且绝不授予工具。 | **任何模型提供方**<br>Anthropic、OpenAI、OpenRouter、Gemini，或通过 Ollama、vLLM、LM Studio 使用的本地模型。由一个网关负责重试和回退。 | **机密保持机密**<br>密钥以加密方式保存。提示词、日志和导出内容只保存对密钥的引用，绝不保存它的值。 |

## 实际效果

<table>
  <tr>
    <td width="50%"><img src="../assets/screenshots/studio-use-your-agent.png" alt="Studio：已上线智能体的聊天页面、网站组件、API 和 MCP，每一项都带有它的地址和限额"></td>
    <td width="50%"><img src="../assets/screenshots/public-chat.png" alt="已上线智能体的公开聊天页面，正在回答一位客户的问题"></td>
  </tr>
  <tr>
    <td><sub><b>使用你的智能体。</b> 在同一页面上看到接入已上线智能体的每一种方式，以及它的地址和限额。</sub></td>
    <td><sub><b>聊天页面。</b> 你的客户看到的就是这个，他们无需账户。</sub></td>
  </tr>
</table>

## 与其他方式的比较

每种方式都适合不同的工作。下面是 Agentogami 所在的位置。

| | 你要做什么 | 适合的情况 |
|---|---|---|
| **手工搭建**（一个智能体框架加上你自己的代码） | 自己编写智能体循环、工具、测试、托管和防护措施。 | 你想完全掌控，并且有工程师来做这件事。Agentogami 运行在 [PydanticAI](https://ai.pydantic.dev/) 之上，你仍然可以用 Python [编写自己的工具](https://agentogami.github.io/agentogami/zh-cn/mcp-and-tools/)。 |
| **工作流工具**（n8n 风格） | 在画布上逐个节点地画出流程，并连接许多应用。 | 步骤事先已知，工作是在系统之间搬运数据。 |
| **应用构建器**（Dify 风格） | 在可视化构建器中组装提示词、知识和流程，然后测试并发布。 | 你想亲自塑造应用的每一个部分。 |
| **Agentogami** | 通过对话描述工作。Brain 构建并测试智能体，引擎负责执行审批、支出上限和机密。 | 你想为一项业务工作得到一个可以工作、受治理的智能体，而无需自己设计它。 |

## 工作原理

```mermaid
flowchart LR
    you(["You"]) --> brain["The Brain<br/>interviews you"]
    brain --> build["Build"]
    build --> test["Self-test"]
    test --> live["Go live<br/>(your click)"]
    live --> chat["Chat page"]
    live --> widget["Website widget"]
    live --> api["OpenAI-style API"]
    live --> mcp["MCP"]

    subgraph kernel["Governed engine"]
        direction LR
        gw["Gateway<br/>models, budgets, retries"]
        dp["Dispatch<br/>tools, permissions, approvals"]
        db[("PostgreSQL<br/>one writer per table")]
    end
    brain -.-> kernel
    live -.-> kernel

    classDef action fill:#EEF2FF,stroke:#4F46E5,color:#1E1B4B
    classDef brainNode fill:#FDF4FF,stroke:#C026D3,color:#4A044E
    classDef core fill:#F8FAFC,stroke:#94A3B8,color:#0F172A
    class build,test,live,chat,widget,api,mcp,you action
    class brain brainNode
    class gw,dp,db core
```

每一次模型调用都经过同一个 Gateway，每一次工具调用都经过 Dispatch。Dispatch 会检查权限、预算和审批，并记录这次调用。Brain 可以构建智能体，但它不能批准自己的工作。更多内容见[智能体如何工作](https://agentogami.github.io/agentogami/zh-cn/how-an-agent-works/)和[架构与治理不变量](https://agentogami.github.io/agentogami/zh-cn/architecture/)。

## 从代码中使用你的智能体

已上线的智能体使用 OpenAI 的聊天格式，因此任何 OpenAI 客户端都可以直接使用：

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://<your-host>/agents/<agent-slug>/v1", api_key=os.environ["AGENTOGAMI_API_KEY"])
reply = client.chat.completions.create(model="agent", messages=[{"role": "user", "content": "Where is my order 4417?"}])
print(reply.choices[0].message.content)
```

Studio 会显示确切的地址并创建密钥。网站组件、MCP、限额和错误说明见[使用你的智能体](https://agentogami.github.io/agentogami/zh-cn/use-your-agent/)。

## 运行方式

- **Agentogami Cloud。** 托管服务，地址为 [app.agentogami.com](https://app.agentogami.com)，无需安装。
- **用 Docker Compose 自托管。** Studio、Brain 和 PostgreSQL 运行在你自己的机器或服务器上，步骤见[快速开始](#快速开始)。生产环境设置和团队登录见[自托管](https://agentogami.github.io/agentogami/zh-cn/self-hosting/)。
- **一个智能体，一个容器。** 把构建好的智能体连同它的聊天页面、API 和 MCP 服务器，打包为[单个容器](https://agentogami.github.io/agentogami/zh-cn/self-hosting/)。
- **从代码开始。** [你的第一个智能体](https://agentogami.github.io/agentogami/zh-cn/first-agent/)用五步从命令行构建一个智能体，[`examples/`](../../examples) 里还有五个小智能体供阅读和运行。

## 文档

[文档网站](https://agentogami.github.io/agentogami/zh-cn/)收录了所有指南，同样的页面也在 [`docs/`](../README.md) 中。

| 从这里开始 | 运行 | 扩展 | 深入理解 |
|---|---|---|---|
| [快速开始](https://agentogami.github.io/agentogami/zh-cn/quickstart/) | [自托管](https://agentogami.github.io/agentogami/zh-cn/self-hosting/) | [工具与 MCP](https://agentogami.github.io/agentogami/zh-cn/mcp-and-tools/) | [智能体如何工作](https://agentogami.github.io/agentogami/zh-cn/how-an-agent-works/) |
| [你的第一个智能体](https://agentogami.github.io/agentogami/zh-cn/first-agent/) | [模型提供方](https://agentogami.github.io/agentogami/zh-cn/providers/) | [添加连接](https://agentogami.github.io/agentogami/zh-cn/adding-a-connection/) | [架构](https://agentogami.github.io/agentogami/zh-cn/architecture/) |
| [使用你的智能体](https://agentogami.github.io/agentogami/zh-cn/use-your-agent/) | | [添加技能](https://agentogami.github.io/agentogami/zh-cn/adding-a-skill/) | [参考参数](../REFERENCE-PARAMETERS.md) |

## 社区

- **[GitHub Discussions](https://github.com/agentogami/agentogami/discussions)**：在 Q&A 中提问，在 Ideas 中提建议，并在 Show and tell 中分享你构建的智能体。
<!-- Discord: add a line here, as in the English README's history, once the server's invite link exists. -->
- **[Issues](https://github.com/agentogami/agentogami/issues)**：附上步骤的、可以复现的缺陷。
- **安全**：请私下报告漏洞，绝不要在公开的 issue 中报告。见 [SECURITY.md](../../SECURITY.md)。

如何提出好问题、如何分享你的工作，见 [COMMUNITY.md](../../COMMUNITY.md)。参与的每个人都须遵守[行为准则](../../CODE_OF_CONDUCT.md)。

## 参与贡献

欢迎贡献，而且大多数贡献无需了解引擎的内部实现：

- **第一次贡献。** 选一个[适合新手的 issue](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22)，并在评论中说明你会处理它。
- **一个技能。** 一个教智能体某项工作的文字文件夹。见[添加技能](https://agentogami.github.io/agentogami/zh-cn/adding-a-skill/)。
- **一个连接。** 一个小的 YAML 文件，向 Brain 介绍一个外部系统。见[添加连接](https://agentogami.github.io/agentogami/zh-cn/adding-a-connection/)。
- **一份翻译。** 带有 [`i18n`](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3Ai18n) 标签的 issue。

[CONTRIBUTING.md](../../CONTRIBUTING.md) 用五步带你从克隆到拉取请求，[AGENTS.md](../../AGENTS.md) 则记录了每项改动都要遵守的规则。

## 许可证

[Apache License 2.0](../../LICENSE)。另见 [NOTICE](../../NOTICE) 和 [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md)。

“Agentogami”及 Agentogami 的折纸标志是 Alex Mofidi 的商标，不在 Apache-2.0 许可证范围内授予。
