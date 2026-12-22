---
translation:
  source: 55d72f5f4527
  status: "draft, needs a native reader"
---
# 添加技能

技能（skill）教智能体如何完成某一类工作：步骤、陷阱，以及需要的文件。它是一个文件夹，不是代码。你可以通过编写或改进技能来改进 Agentogami，不需要碰引擎。

这里的技能遵循开放的 [Agent Skills 格式](https://agentskills.io/specification)，所以为其他支持该格式的工具写的技能，结构是一样的。本指南涵盖：技能是什么、两种技能、格式、引擎额外加的规则、要运行的检查、测试用例，以及拉取请求里该写什么。

## 技能是什么，不是什么

- **技能是知识。** 它说明如何完成一项工作。它绝不会给智能体任何工具、权限或密钥：智能体能做什么，由它的配置和审批决定，而不是由它加载的一段文字决定。
- **技能只在需要时才加载。** 智能体始终只看到每个技能的一行说明（名称和描述）。当手头的工作匹配时，它用 `invoke_skill` 打开全文；当某一步提到其他文件时，再用 `skill_view` 读取技能的其他文件。没有被打开的技能只占一行。
- **技能是冻结的。** 构建智能体时，技能按其文件的哈希固定下来。文件一变就是新版本，在有人把它打开之前，不会有任何东西加载它。
- **不属于技能的：** 只针对某一个客户的规则、平台已经告诉智能体的事实，或是为修补某一个失败案例而写的内容。如果教训是“引擎做错了”，就去修引擎。

## 两种技能

| | Brain 技能 | 智能体技能 |
|---|---|---|
| 谁来读 | 常驻的 AI 工程师，在设计、构建、测试和改进智能体时读 | 某一个已构建的智能体，在为用户服务时读 |
| 典型内容 | 如何构建某一类智能体、如何连接某个系统、如何测试 | 业务自己的流程：退款流程、报告版式 |
| 存放位置 | `clients/brain/skills/` | 智能体自己的包里，在它的 `agent.yaml` 的 `skills:` 下列出 |
| 谁来添加 | 贡献者（放到技能架，见下文），或在 Studio 中由运营者添加（管理（Admin）→ Brain 技能（Brain skills）） | 设计助手在与智能体所有者的对话中添加，或由开发者在智能体的包里添加 |

本指南讲的是 Brain 技能。智能体技能的格式相同，也要通过同样的扫描。

## 格式

```
weekly-sales/
├── SKILL.md          required
├── references/       longer texts, read only when a step names them
├── templates/        files the agent fills in
├── assets/           other text files the steps use
├── scripts/          code the agent runs in its sandbox
└── evals/            the skill's test cases (they travel with the skill and are never loaded)
```

`SKILL.md` 以前置元数据（front matter）开头，后面是说明正文：

```markdown
---
name: weekly-sales
description: Builds the weekly sales summary as a table with totals per region. Use when the client asks for a
  weekly sales report or wants last week's numbers.
---

# Weekly sales summary

1. Read the export the client attached.
2. Sum units and revenue per region.
3. Lay the table out as `references/layout.md` shows.
```

- **`name`** 是文件夹的名字：最多 64 个字符，只能是小写字母、数字和单个连字符。
- **`description`** 说明技能做什么、什么时候用。智能体在决定是否打开技能之前，只会读到这一项，所以请用真实请求会用到的词来写。它可以折成多行。如果其中含有 ` #`，请加引号。
- 格式中的可选字段（`license`、`compatibility`、`metadata`）会被接受，但没有任何作用。Brain 技能里不允许 `allowed-tools`，因为在这里技能不授予任何工具：请删掉这一行。

## 引擎额外加的规则

开放格式是基础。Brain 技能会被每一个启用它的部署的每一场对话带上，所以还要遵守下面这些限制。`agentogami skill check` 会逐条报告，并给出文件、行号和规则。

| 规则 | 限制 | 原因 |
|---|---|---|
| 描述 | 最多 250 个字符，并且要说明何时使用该技能 | 每一条列出的描述在每一轮都会进入提示词 |
| `SKILL.md` 正文 | 最多 900 个词 | 细节放进 `references/` 文件，只在需要时才读 |
| 文件夹 | `references/`、`templates/`、`assets/`、`scripts/`（测试用的 `evals/`） | 这些是引擎会加载的文件夹；其他文件夹会被拒绝，而不是被跳过 |
| 文件 | 只能是文本文件，最多 256 个文件，总共不超过 1 MiB | 每个文件都会被扫描并固定 |
| 工具名 | 文中提到的工具必须是 Brain 拥有的工具 | 某一步提到不存在的工具，会让智能体卡住 |
| 不含密钥 | 任何文件里都不能有密钥、令牌或密码 | 只写出凭据的名字，让用户自己去存 |
| 不写“平台做不到” | 声称平台做不到某事的句子会被拒绝，除非已对照代码核实 | 引擎也许可以做到，智能体就会错误地拒绝用户 |
| 不绕过控制 | 会被拒绝的有：让智能体跳过或代按审批、把聊天里的话当作审批、让用户把密钥打进聊天、使用另一个客户的数据，或者在平台显示之前就说某件事已完成或已上线的步骤 | 这些归引擎和用户所有，技能改变不了它们 |
| 扫描 | 危险的行（例如把下载内容直接管道给 shell）会让技能被拒绝 | 与引擎加载的每个技能用的是同一道防线 |

脚本只会在拥有代码执行能力的智能体上运行，运行在它的沙箱里，没有网络，也没有凭据。

## 如何写出好技能

- **从真实的工作出发，不要从想法出发。** 在写技能之前，先写下真实用户会发来的两三个请求，以及好的结果长什么样（见“测试用例”）。
- **一个技能只做一件事。** 如果描述里需要写“还有”，那就是两个技能。
- **流程用编号步骤。** 智能体按编号列表执行，比按一段话更可靠。
- **说明原因。** “发送前先询问，因为发出的邮件无法收回”，比“永远不要发送”效果更好。
- **保持简短。** 只写模型自己不知道、或不会自己去做的内容。某一步需要的细节放进 `references/` 文件，从该步骤链接过去，只允许一层深度。
- **要通用，不要迁就个例。** 只重复某一个失败案例的技能，只能帮到这个案例，帮不到别人。

## 检查

```bash
agentogami skill check clients/brain/skills/shelf/weekly-sales
```

它会打印 `weekly-sales: ok`，并附上引擎读到的描述；有问题时则每个发现一行。它只读取文件夹：不用模型，也不联网。加 `--json` 供工具使用，加 `--tools` 并给出智能体的工具名，可以检查技能里提到的工具名：

```bash
agentogami skill check clients/brain/skills/shelf/weekly-sales --tools find_orders,send_report --json
```

对于技能架上的技能，测试套件会用 Brain 真实的工具名运行同样的检查（`tests/clients/brain/test_skill_shelf.py`）。

## 测试用例

一个技能被保留，是因为量过，而不是因为读起来不错。把它的测试用例放在 `evals/` 里，每个用例一个文件夹，采用 Anthropic 的 skill-creator 所写的结构：

```
evals/
└── table-per-region/
    ├── prompt.md         the request, exactly as a user would type it
    ├── case.yaml         the case's name and the expected outcome in words
    └── graders/
        └── 01-totals-per-region.md   one statement that can be checked, per file
```

- 至少写三个用例，并且在写技能之前先写好。
- 每个用例都分别在有技能和没有技能的情况下运行。技能靠这个差别赢得自己的位置。
- 也要加上不应该触发该技能的请求。对所有请求都会被打开的技能，会让每场对话都付出代价。

`evals/` 永远不属于被加载的技能：检查会统计用例数，但不把它们算进固定的哈希里。

## 技能架，以及技能如何被用上

1. **把你的技能放到技能架（shelf）上：** `clients/brain/skills/shelf/<name>/`。没有任何 Brain 会从技能架加载技能，所以合并它不会改变任何人的行为。
2. **任何人都可以在自己的部署上试用：** 在 Studio 中进入管理（Admin）→ Brain 技能（Brain skills），粘贴 `SKILL.md`，检查，保存，然后打开。再关掉只需点一下。
3. **维护者把它提升**为 Brain 的默认集合，前提是它的测试用例表明它确有帮助，并且常见情形没有变差。提升是维护者提交的另一个拉取请求。

要改进已有的技能，修改它的文件夹，并在拉取请求里说明什么变好了、你是怎么衡量的。内置技能是按哈希固定的，所以改动被接受后，维护者会重新生成 Brain 的固定值。

## 你的拉取请求

- `clients/brain/skills/shelf/` 下技能的文件夹，连同它的 `evals/`。
- `agentogami skill check` 的输出。
- 这个技能针对哪一类请求（一两句话），以及你看到的有技能和没有技能时的差别。
- 不要有别的内容：不改引擎代码，不改提示词，不改其他技能。
