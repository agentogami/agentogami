<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="54">
  </picture>
</p>

<p align="center">
  <strong>像折纸一样，把想法折叠成受严格治理的 AI 智能体（Agent）。</strong><br>
  常驻 AI 工程师（<em>The Brain</em>）在对话中为您设计、编写工具、自动化测试并上线智能体 —— 底层内核从架构上强制保障每一次模型调用、工具执行、密钥引用与人工审批的安全。
</p>

<p align="center">
  <a href="../../README.md">English</a> ·
  <strong>简体中文</strong> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.de.md">Deutsch</a> ·
  <a href="README.ar.md">العربية</a>
</p>

---

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/studio-design-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="../assets/studio-design-light.png">
    <img alt="Agentogami Studio" src="../assets/studio-design-dark.png" width="100%">
  </picture>
</p>

## 为什么选择 Agentogami？

告别繁琐脆弱的“拖拽连线节点图（Dify / Langflow / n8n）”和“缺乏生产级安全边界的裸代码框架”：

1. **对话式构建，零节点连线：** 在 **Studio** 中用自然语言描述业务需求并上传文档，常驻 AI 工程师 **The Brain** 会主动访谈、编写强类型 Python 工具、生成测试用例并输出声明式 `agent.yaml`。
2. **上线前自动黄金集评测：** 内置评测运行器与校准裁判模型，在智能体对外服务前根据您的质量门槛自动打分，安全用例必须 100% 通过。
3. **SHA-256 内容哈希绑定的人工写审批：** 任何外部写操作（退款、改库、发信）必须经真实人类在 HTTP 路由确认，且审批与所展示参数的 SHA-256 摘要严格绑定；大模型或 MCP 客户端绝无可能自我审批。
4. **单一网关与单一调度出口：** 所有模型请求经由 **Gateway**（预扣预算、禁用 SDK 隐式重试、显式降级链路）；所有工具调用经由 **Dispatch**（权限校验、幂等对账、超时控制）。密钥全程以 `{secret: name}` 引用传递，绝不泄露明文。
5. **全渠道交付：** 每个上线智能体原生提供 **OpenAI 兼容 `/v1` API**、**Streamable HTTP `/mcp`（直连 Claude Code / Claude Desktop / Cursor）**、独立网页对话、网站嵌入组件，或导出为**单容器独立镜像**。

---

## 2 分钟快速启动（Docker Compose）

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

- **单密钥极速模式（推荐）：** 在 `.env` 中设置 `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` 与 `OPENROUTER_API_KEY=sk-or-...`
- **直连模式：** 保持 `AGENTOGAMI_ENV=prod` 并填入 `ANTHROPIC_API_KEY=sk-ant-...`

```bash
docker compose up --build -d
```

浏览器打开 **http://127.0.0.1:8080**，使用 `.env` 中的 `STUDIO_ACCESS_TOKEN`（默认 `agm-local-dev-token`）登录。

---

## 直连 Claude Code / Cursor (MCP)

```bash
claude mcp add --transport http my-agent https://your-agent.example.com/mcp \
  --header "Authorization: Bearer ${AGENT_API_KEY}"
```

## 文档导航

- [快速开始与离线开发测试（25,700+ 离线用例）](../QUICKSTART.md)
- [模型提供商与本地 Ollama 配置](../PROVIDERS.md)
- [编写受治理工具与 MCP 接入指南](../MCP-AND-TOOLS.md)
- [私有化部署与单容器智能体设备](../SELF-HOSTING.md)
- [系统架构与 12 条安全不变量](../ARCHITECTURE.md)

## 开源许可

基于 [Apache License 2.0](../../LICENSE) 开源。欢迎提交新连接器、示例智能体以及 Studio 界面多语言翻译 PR！
