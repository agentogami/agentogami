<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/lockup-light.svg">
    <img alt="Agentogami" src="docs/assets/lockup-light.svg" height="56">
  </picture>
</p>

<h3 align="center">Describe the job. Agentogami builds, tests and runs the AI agent for your business.</h3>

<p align="center">
  An AI designer interviews you, builds the agent, tests it and puts it live as a chat page, a website widget, an API and an MCP server.<br>
  Approvals, spending limits and secrets are enforced by the engine, not left to the model.
</p>

<p align="center">
  <a href="https://app.agentogami.com"><b>Try Agentogami Cloud</b></a> ·
  <a href="#quick-start"><b>Self-host with Docker</b></a> ·
  <a href="https://agentogami.github.io/agentogami/"><b>Docs</b></a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-4F46E5.svg" alt="License: Apache 2.0"></a>
  <a href="https://github.com/agentogami/agentogami/actions/workflows/ci.yml"><img src="https://github.com/agentogami/agentogami/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://github.com/agentogami/agentogami/discussions"><img src="https://img.shields.io/badge/GitHub-Discussions-4F46E5.svg?logo=github" alt="GitHub Discussions"></a>
  <!-- owner: replace DISCORD_INVITE_URL with the server's invite link -->
  <a href="DISCORD_INVITE_URL"><img src="https://img.shields.io/badge/chat-Discord-5865F2.svg?logo=discord&logoColor=white" alt="Discord"></a>
</p>

<p align="center"><sub>
  <b>English</b> ·
  <a href="docs/i18n/README.ko.md">한국어</a> ·
  <a href="docs/i18n/README.ja.md">日本語</a> ·
  <a href="docs/i18n/README.zh-CN.md">简体中文</a> ·
  <a href="docs/i18n/README.fr.md">Français</a> ·
  <a href="docs/i18n/README.es.md">Español</a> ·
  <a href="docs/i18n/README.ar.md">العربية</a>&lrm; ·
  <a href="docs/i18n/README.fa.md">فارسی</a>&lrm; ·
  <a href="docs/i18n/README.de.md">Deutsch</a>
</sub></p>

<p align="center">
  <a href="#see-it">
    <img src="docs/assets/demo/readme-loop.webp" width="880"
         alt="Agentogami in the real Studio, step by step: the models found on a local server; a bike shop's job typed in plain words; the brain asks two questions; Approve and build on one card; the self-test report, 9 of 9 test questions passed; Go live pressed by the person; the live chat page answers a customer.">
  </a>
  <br><sub>From a job described in plain words to a live chat page: the designer builds the agent and tests it, and you press Go live. Scripted example: real Studio, model replies written in advance. <a href="#see-it">Watch the full 75-second film.</a></sub>
</p>

## Quick start

You need Docker and one model key, for example from [OpenRouter](https://openrouter.ai).

<p align="center">
  <a href="docs/assets/demo/setup-16x9.mp4">
    <img src="docs/assets/demo/setup-poster-16x9.jpg" width="720"
         alt="Watch the 65-second setup film: get the code, choose a setup in .env, build and start it with Docker Compose, sign in to Studio, connect a model with your own API key or a local Ollama server, and ask the designer a first question.">
  </a>
  <br><sub><b>Watch the setup, 65 seconds, with sound.</b> Every command is real; the model's reply is scripted. Filmed on <code>dev</code> before this start reached <code>main</code>.</sub>
</p>

**1. Get the code**

```bash
git clone https://github.com/agentogami/agentogami.git && cd agentogami
```

**2. Start it**

```bash
docker compose up -d --wait
```

This starts Studio, the designer, PostgreSQL and the Go live service, and returns when Studio answers. It uses the ready-made image, or builds it from your copy when it cannot pull it. Changed the code? Run `docker compose up --build -d --wait`.

**3. Open Studio and add your key**

Open <http://127.0.0.1:8080> and sign in with the token `agm-local-dev-token`. Open **Operator → Models and keys** and add your model key: the designer uses it at once, with no restart. Then describe the agent you want in the box, and the designer takes it from there. When it is built, click **Go live** and Studio shows its chat page, for example <http://127.0.0.1:8100/chat>.

Port 8080 busy? Set `STUDIO_PORT=8090` in a `.env` file (copy [`.env.example`](.env.example)) and open port 8090. Before you share the server, set your own `STUDIO_ACCESS_TOKEN` there too. Keys, the first day's spending limit and Go live are explained in [Self-hosting](docs/SELF-HOSTING.md#model-keys-and-the-first-days-budget); other model setups and the developer workspace are in the [Quickstart guide](docs/QUICKSTART.md).

## What you get

| | | |
|---|---|---|
| **A designer that builds for you**<br>It asks about your business, then writes the agent, its knowledge and its test questions. Ask it for changes in plain words. | **A self-test before go live**<br>The designer runs the agent against its test questions and shows you the report. Going live is your click. | **Four ways to reach a live agent**<br>A chat page to share, a widget for your website, an OpenAI-style API and an MCP server for Claude, Cursor or VS Code. |
| **Approvals for actions**<br>An action that changes something waits until a person approves the exact arguments. A changed argument needs a new approval. | **Spending limits**<br>Every model call is checked against a budget before it is sent. Each agent has a daily limit and a limit per answer. | **Knowledge from your site and files**<br>Website pages and documents (PDF, Word, text) become searchable knowledge, and answers cite their sources. |
| **Skills in the open format**<br>Teach an agent a job with a folder of text in the Agent Skills format. A skill is checked and pinned by its hash, and never grants a tool. | **Any model provider**<br>Anthropic, OpenAI, OpenRouter, Gemini, or a local model through Ollama, vLLM or LM Studio. One gateway owns retries and fallbacks. | **Secrets stay secret**<br>Keys are stored encrypted. Prompts, logs and exports hold a reference to a key, never its value. |

## See it

<p align="center">
  <a href="docs/assets/demo/demo-16x9.mp4">
    <img src="docs/assets/demo/poster-16x9.jpg" width="880"
         alt="Watch the 75-second demo in the real Agentogami Studio: set up the models, describe a bike shop's job in plain words, answer the brain's questions, approve the build, read the self-test report and ask the designer about it, press Go live, and see the chat page answer a customer.">
  </a>
  <br><sub><b>The full film, 75 seconds, no sound.</b> Click to play. Scripted example: real Studio, model replies written in advance.</sub>
</p>

<table>
  <tr>
    <td width="50%"><img src="docs/assets/screenshots/studio-use-your-agent.png" alt="Studio: the chat page, website widget, API and MCP of a live agent, each with its address and limits"></td>
    <td width="50%"><img src="docs/assets/screenshots/public-chat.png" alt="The public chat page of a live agent answering a customer's question"></td>
  </tr>
  <tr>
    <td><sub><b>Use your agent.</b> Every way to reach a live agent, with its address and limits, on one page.</sub></td>
    <td><sub><b>The chat page.</b> What your customers see. They need no account.</sub></td>
  </tr>
</table>

## How it compares

Each approach fits a different job. This is where Agentogami sits.

| | What you do | It fits when |
|---|---|---|
| **Building by hand** (an agent framework and your own code) | Write the agent loop, the tools, the tests, the hosting and the guard rails yourself. | You want full control and have engineers for it. Agentogami runs on [PydanticAI](https://ai.pydantic.dev/), and you can still [write your own tools](docs/MCP-AND-TOOLS.md) in Python. |
| **Workflow tools** (n8n style) | Draw the process on a canvas, node by node, and connect many apps. | The steps are known in advance and the job is moving data between systems. |
| **App builders** (Dify style) | Assemble prompts, knowledge and flows in a visual builder, then test and publish. | You want to shape every part of the app yourself. |
| **Agentogami** | Describe the job in conversation. The designer builds and tests the agent, and the engine enforces approvals, spending limits and secrets. | You want a working, governed agent for one business job without designing it yourself. |

## How it works

```mermaid
flowchart LR
    you(["You"]) --> brain["The designer<br/>interviews you"]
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

Every model call goes through one gateway, and every tool call through dispatch, which checks permissions, budgets and approvals and records the call. The designer can build an agent, but it cannot approve its own work. More in [How an agent works](docs/HOW-AN-AGENT-WORKS.md) and [Architecture](docs/ARCHITECTURE.md).

## Use your agent from code

A live agent speaks the OpenAI chat format, so any OpenAI client works:

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://<your-host>/agents/<agent-slug>/v1", api_key=os.environ["AGENTOGAMI_API_KEY"])
reply = client.chat.completions.create(model="agent", messages=[{"role": "user", "content": "Where is my order 4417?"}])
print(reply.choices[0].message.content)
```

Studio shows the exact address and makes the key. The widget, MCP, limits and errors are in [Use your agent](docs/USE-YOUR-AGENT.md).

## Ways to run it

- **Agentogami Cloud.** The hosted service at [app.agentogami.com](https://app.agentogami.com). Nothing to install.
- **Self-host with Docker Compose.** Studio, the designer and PostgreSQL on your machine or server, as in the [Quick start](#quick-start). Production settings and team sign-in are in [Self-hosting](docs/SELF-HOSTING.md).
- **One agent, one container.** Package a built agent with its chat page, API and MCP server as a [single container](docs/SELF-HOSTING.md#2-packaging-a-built-agent-as-a-single-container-appliance).
- **From code.** [Your first agent](docs/FIRST-AGENT.md) builds one from the command line in five steps, and [`examples/`](examples) has five small agents to read and run.

## Documentation

The [documentation website](https://agentogami.github.io/agentogami/) has every guide. The same pages are in [`docs/`](docs/README.md).

| Start here | Run it | Extend it | Understand it |
|---|---|---|---|
| [Quickstart](docs/QUICKSTART.md) | [Self-hosting](docs/SELF-HOSTING.md) | [Tools and MCP](docs/MCP-AND-TOOLS.md) | [How an agent works](docs/HOW-AN-AGENT-WORKS.md) |
| [Your first agent](docs/FIRST-AGENT.md) | [Model providers](docs/PROVIDERS.md) | [Adding a connection](docs/ADDING-A-CONNECTION.md) | [Architecture](docs/ARCHITECTURE.md) |
| [Use your agent](docs/USE-YOUR-AGENT.md) | | [Adding a skill](docs/ADDING-A-SKILL.md) | [Reference parameters](docs/REFERENCE-PARAMETERS.md) |

## Community

- **[GitHub Discussions](https://github.com/agentogami/agentogami/discussions)**: ask in [Q&A](https://github.com/agentogami/agentogami/discussions/categories/q-a), suggest something in [Ideas](https://github.com/agentogami/agentogami/discussions/categories/ideas), and share the agent you built in [Show and tell](https://github.com/agentogami/agentogami/discussions/categories/show-and-tell).
- **[Discord](DISCORD_INVITE_URL)**: talk with other builders and the maintainers. <!-- owner: replace DISCORD_INVITE_URL -->
- **[Issues](https://github.com/agentogami/agentogami/issues)**: a bug you can reproduce, with the steps.
- **Security**: report a vulnerability privately, never in a public issue. See [SECURITY.md](SECURITY.md).

How to ask a good question and how to share your work: [COMMUNITY.md](COMMUNITY.md). Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Contributing

Contributions are welcome, and most need no knowledge of the engine:

- **A first contribution.** Pick a [good first issue](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22) and say in a comment that you are on it.
- **A skill.** A folder of text that teaches an agent one job. See [Adding a skill](docs/ADDING-A-SKILL.md).
- **A connection.** One small YAML file that teaches the designer an outside system. See [Adding a connection](docs/ADDING-A-CONNECTION.md).
- **A translation.** Issues with the [`i18n`](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3Ai18n) label.

[CONTRIBUTING.md](CONTRIBUTING.md) takes you from a clone to a pull request in five steps, and [AGENTS.md](AGENTS.md) holds the rules every change follows.

## License

[Apache License 2.0](LICENSE). See also [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
"Agentogami" and the Agentogami origami marks are trademarks of Alex Mofidi and are not granted under the Apache-2.0 license.
