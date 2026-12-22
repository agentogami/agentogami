---
translation:
  source: 53cb84fcc381
  status: "draft, needs a native reader"
---
# 自托管

适合谁：在自己服务器上运行 Agentogami 的人 · 12 分钟

Agentogami 支持两种自托管方式：

1. **完整的 Studio + Brain 服务栈（[`docker-compose.yml`](../../../docker-compose.yml)）：** 运行 PostgreSQL（`pgvector`）、OCR、数据库迁移、Studio 界面、常驻的 Brain 和上线部署器，让你的团队可以在浏览器中设计、测试、批准、上线和管理智能体。
2. **单容器智能体 appliance（[`deploy/appliance/`](../../../deploy/appliance/README.md)）：** 把**一个**已构建并获批准的智能体（`agent.yaml` + 自定义工具 + 内嵌知识索引 + 网页聊天界面 + `/v1` API + `/mcp` 端点）打包成一个自包含的容器，适用于离线环境或按部门部署。

---

## 1. 在生产环境中运行完整平台

**Docker 版本。** 在 Docker Engine 25 或更新版本上，服务中的智能体启动得更快，因为启动期间每秒都会探测它的健康检查。较旧的引擎照常工作，只是等待时间更长：上线部署器会读取其 Docker 服务器的版本，只有 25 及以上版本才使用更快的检查。

### 架构

```text
Internet / Tailscale / Corporate VPN
          │
   Reverse Proxy (TLS: Caddy / Nginx / Cloudflare Tunnel)
          │  (forwards X-Forwarded-For when AGENTOGAMI_TRUST_PROXY=1)
          ▼
   ┌─────────────────────────────────────────────────────┐
   │  app (Agentogami Host + Studio UI, port 8000,       │
   │       non-root uid 10001)                           │
   └──────────┬──────────────────────────┬───────────────┘
              │                          │
              ▼                          ▼
   ┌──────────────────────┐   ┌──────────────────────────┐
   │ postgres             │   │ ocr                      │
   │ (pgvector:pg16)      │   │ (Tesseract + PDFium,     │
   │ forward-only schema  │   │  no outbound network)    │
   └──────────────────────┘   └──────────────────────────┘

   app ──(spool: requests, state)──> golive (Go live deployer, Docker socket)
                                        │ docker compose, one project per live agent
                                        ▼
                          live agent: app + postgres + chat page on 127.0.0.1:81xx
```

### 现成的镜像

`docker compose up -d --wait` 会拉取 `ghcr.io/agentogami/agentogami`（应用，同时负责运行迁移和上线部署器）以及 `ghcr.io/agentogami/agentogami-ocr`。无法拉取镜像时，它会改为从你的副本构建。镜像由 [`.github/workflows/image.yml`](../../../.github/workflows/image.yml) 为 `linux/amd64` 构建：`main` 生成 `latest`，标签为 `v1.2.3` 的发布版生成 `1.2.3` 和 `1.2`。在其他平台上，Compose 会在你的机器上构建它们。

| 需要 | 操作 |
|---|---|
| 固定的发布版本 | 在 `.env` 中设置 `AGENTOGAMI_VERSION=1.2.3` |
| 最新的镜像 | 运行 `docker compose pull`，然后运行 `docker compose up -d --wait` |
| 你对代码的改动 | 运行 `docker compose up --build -d --wait`（以同样的名称构建并为你的副本打标签） |

镜像不包含任何机密。密钥只在容器运行时才进入该容器，来源是 `.env` 或 Studio 的**运营者区域**。

### 生产环境加固清单

| 设置 | 推荐值 | 原因 |
|---|---|---|
| **Bind Address** | `STUDIO_BIND=127.0.0.1`，放在 TLS 反向代理之后 | 绝不要在公网接口的 `0.0.0.0` 上直接暴露明文 HTTP。 |
| **Reverse Proxy Trust** | `AGENTOGAMI_TRUST_PROXY=1`（仅限于会去除伪造 `X-Forwarded-For` 的代理之后） | 确保登录和公开聊天的按 IP 限流读取的是真实客户端 IP，而不是代理的 IP。 |
| **Access Token** | `STUDIO_ACCESS_TOKEN` 至少 32 个随机十六进制或 base64 字符 | 启动时的校验会拒绝过短或占位的令牌（`MIN_TOKEN_CHARS = 16`）。 |
| **Google OAuth（可选）** | 在 `deploy/prod.yaml` 中配置 `identity.google`，设置 `public_origin: https://...`，并同时设置 `GOOGLE_CLIENT_ID` 和 `GOOGLE_CLIENT_SECRET`（两者都为空：关闭） | 使用带 `__Host-` 前缀、一次性且经 HMAC 签名的 OIDC 流程 cookie，并严格检查 `azp`、`iat` 和 `nonce`。 |
| **数据库备份与升级** | 运行 `agentogami migrate` 之前先执行 `pg_dump -Fc` | 迁移严格**只向前**（没有 `alembic downgrade`）：旧的应用容器与增量式的 schema 保持兼容，因此可以安全回滚。 |
| **升级后的生成模块** | 用新发布版的副本替换时，保留客户端文件夹中每一个 `src/agentogami_*` 文件夹 | 引擎会把已构建智能体的已批准查询、连接器、设计出的工具和已连接的 MCP 服务器写在那里；每一项都以其内容哈希命名，并在每次启动时检查，因此升级后缺失的一项会拒绝启动该智能体（日志会写明模块和检查项）。 |
| **沙箱套接字隔离** | 只在专用的构建主机上启用 [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml) | 在只运行读取型和 API 智能体、不执行代码的主机上，保持 `/var/run/docker.sock` 不挂载。 |
| **设计出的智能体的每日上限** | `AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT` 留空（部署文件预算货币中为每天 5），或设为正数，例如 `20.00` | 设计中未指定上限的智能体所获得的每日支出上限。它以部署文件的 `budget.per_deployment_day` 为准，后者是任何人都不能超过的上限；无法使用的值会拒绝启动。上线的智能体在一天（UTC）内花完上限后，会停止回答，直到下一天。 |

### 模型密钥与第一天的预算

`.env` 中留空的提供方密钥，会以 compose 文件中的占位值（`local-compose-set-<provider>-api-key`）到达服务器，任何提供方都不接受它。之后主机会在启动时为每个这样的密钥记录一行日志，指出它的变量名；Studio 的模型页面会说明本服务器的模型尚未设置；失败的一轮对话也会指出该变量。设置密钥有两种方式：在 Studio 的**运营者区域 → 模型与密钥**中设置（访问令牌即部署的运营者；密钥从下一次模型请求起生效，无需重启），或在 `.env` 中设置，然后运行 `docker compose up -d`。在**模型 → 你自己的密钥（Your own keys）**中添加的密钥属于你的工作区，供你的智能体自己的模型使用：设计助手运行在服务器的密钥上。在 OpenRouter 预设中，访问令牌所对应的账户（`brain`）使用的是付费套餐，每天 50 美元，因此服务器的所有者不受其他登录所适用的 2 美元试用上限约束。

### 团队登录：构建者与成员

默认情况下，一个共享的访问令牌就能登录 Studio。要让同事以自己的身份登录，请为所有者打开 Google 登录，并由所有者邀请他们。可以邀请两种角色：

- **构建者（Builder）：** 与所有者一样处理账户中的智能体：设计、构建、测试、连接工具、管理 webhook、更改智能体的模型、上线或停止它。构建者可以看到账户智能体中的一切（它们的文件、规格、知识和对话），但不能删除智能体，不能导出或下载其软件包以便在别处运行，不能创建开发者密钥、更改提供方密钥或提供方的默认值，不能邀请或移除他人，也不能使用账单功能。其他所有路由对构建者都返回 `403 owner_only`，包括以后新增的路由，以及未主动声明支持的宿主插件路由。
- **成员（Member）：** 只与账户中已上线的团队智能体对话，不能做其他任何事情。

只有当 `GOOGLE_CLIENT_ID` 和 `GOOGLE_CLIENT_SECRET` 两者都已设置时，Google 登录才会开启。两者都为空（默认值）时，即使出厂部署文件中有 `identity.google` 配置段，它也是关闭的：主机会记录一行日志说明这一点，Studio 只显示令牌登录而没有 Google 按钮，令牌就是唯一的登录方式。在 Google 开启时，令牌也能做只有 Google 管理员才能做的事，例如在运营者区域保存提供方密钥。如果两者只设置了一个，或者某个值是占位值或过短，主机会拒绝启动，这样配置一半或写错的生产环境就不会悄悄失去 Google 登录。

步骤：

1. 创建一个类型为“Web application”的 Google OAuth 客户端，重定向地址为 `https://<你的地址>/api/auth/google/callback`。把它的 id 和 secret 分别以 `GOOGLE_CLIENT_ID` 和 `GOOGLE_CLIENT_SECRET` 写入 `.env`。
2. 在部署文件（`AGENTOGAMI_DEPLOY_DIR` 中的 `prod.yaml`）里，把 `identity.google.public_origin` 设为你的地址，与浏览器显示的完全一致（`https://studio.example.com`）。给 `identity.google.allow` 添加一个条目，即所有者，其中的 **`account`、`user`、`scopes`、`roles` 和 `client_staff` 必须与 `identity.tokens` 中的令牌相同**。这样所有者就会登录到令牌所建立的那个账户，并保留至今用该令牌创建的全部智能体。
3. 删除 `identity.google.invite_grant`，除非你希望管理面板也能把人邀请到他们各自独立的账户中。
4. 不要开启开放注册（保持 `AGENTOGAMI_GOOGLE_OPEN_SIGNUP` 不设置）。
5. 在 `.env` 中设置 `AGENTOGAMI_TEAM_INVITES=1`。如果前面是 nginx、Caddy 或其他会覆盖 `X-Forwarded-For` 的代理，还要设置 `AGENTOGAMI_TRUST_PROXY=1`。
6. 重新启动（`docker compose up -d`），用所有者的 Google 地址登录，然后在 **设置 → 团队（Team）** 中以构建者或成员的身份邀请人员。

令牌仍然有效，并以所有者的身份行事。

本版本的限制：

- **每个账户只有一个 Home 对话。** 所有者和构建者共享与设计助手的 Home 对话；本版本不提供每个人各自的对话。
- **记录归属于账户。** 智能体、运行和更改都属于账户。是哪个人做了某项更改，记录在主机日志中（`team: request account=... person=... role=... <METHOD> <route>`），而不在记录本身里。
- **移除构建者时**，他们创建的一切仍属于账户，他们已打开的 Studio 标签页会在 15 秒内停止工作。但他们可能仍持有在 Studio 之外看到或做出的东西：webhook 签名密钥（请轮换它）、邀请他人输入凭据的链接（24 小时后过期），以及他们用自己的账户登录过的连接（请在**连接（Connections）**中移除）。
- 如果账户的所有者以不止一个身份登录，这个账户就不能拥有构建者。

### 面向团队角色自动化检查的 QA 登录

这一节只用于一件事：让运营者自己的自动化检查（脚本或 Playwright 运行）以所有者、构建者和成员的身份登录，从而无需真实的 Google 账户就能测试团队角色。**不需要它的部署请不要加入。** 部署文件中没有 `qa_people` 时，下面的路由就不存在。

QA 人员不是一种新的账户类型。QA 路径只替换 Google 的回答：密钥指明一个地址，该地址随后与 Google 登录走同样的准入流程（允许列表、账户所有者的邀请，否则拒绝），并获得同样的 Studio 会话。它的角色来自团队的记录，而不是来自请求，构建者的限制对它的适用与对 Google 构建者完全相同。

1. 只有在支持它的版本已部署并稳定之后，才把 `qa_people` 加入部署文件，绝不要与升级放在同一次部署中：之前的版本会拒绝带有它不认识的字段的部署文件，因此回滚将无法启动。
2. 地址请使用保留的顶级域名（`.test`、`.example`、`.invalid` 或 `.localhost`）。没有 Google 账户能拥有这样的地址，因此 QA 密钥永远不会冒充真人。其他任何地址在加载部署文件时都会被拒绝。请让它们难以猜测，例如 `builder-k3v9q2@x7m4p1.test`（每一部分都用 `openssl rand -hex 3` 生成）：QA 地址只能加入由另一个 QA 地址拥有的账户，但请不要照抄下面的示例。
3. 为每个地址生成一个随机密钥（`openssl rand -hex 32`）。少于 32 个字符、不同字符少于 8 个、由一段重复而成、是占位值，或与部署文件中另一个密钥相同的密钥，都会在启动时被拒绝，而且错误信息中不包含该值。像其他所有密钥一样，把每个密钥作为机密传给主机：在 Compose 覆盖文件中，于 `app` 服务的 `environment` 下写 `AGENTOGAMI_SECRET_QA_OWNER_TOKEN: ${QA_OWNER_TOKEN}`，值放在 `.env` 中。
4. 在部署文件中把它们列在 `identity.google` 下，并为 QA 所有者在检查所用的账户上添加一个 `allow` 条目（不要用你的真实账户）：

   ```yaml
   identity:
     google:
       public_origin: https://studio.example.com
       allow:
         - {email: owner-<random>@<random>.test, account: qa-account, user: qa-owner}   # plus the scopes and roles your checks need
       qa_people:
         - {email: owner-<random>@<random>.test,   token: {secret: QA_OWNER_TOKEN}}
         - {email: builder-<random>@<random>.test, token: {secret: QA_BUILDER_TOKEN}}
         - {email: member-<random>@<random>.test,  token: {secret: QA_MEMBER_TOKEN}}
   ```

   测试副本没有真实的 Google 客户端时，仍需要 `identity.google` 及其两个密钥：为 `client_id` 和 `client_secret` 填入较长的随机值。这样 Google 登录会失败，而 QA 路径可以工作。留空的话，Google 登录关闭，QA 路由也随之关闭。
5. 重新启动。主机会记录一条警告，说明 QA 登录已开启，并列出部署的环境。
6. 以 QA 所有者登录，并像邀请任何人那样邀请构建者和成员（**设置 → 团队**，或使用所有者的会话调用团队 API）。他们在第一次 QA 登录时加入。QA 地址只会加入由另一个 QA 地址（这里是 QA 所有者）拥有的账户；来自任何其他账户（包括你自己的）的邀请都会被忽略，而且 QA 地址永远不能通过开放注册获得自己的账户。
7. 每次检查都用下面的方式登录：

   ```bash
   curl -sS -c cookies.txt -X POST https://studio.example.com/api/auth/qa \
     -H "Origin: https://studio.example.com" \
     -H "Authorization: Bearer $QA_BUILDER_TOKEN"
   ```

   回答是 `{"signed_in": true}`，并附带 Studio 会话的 cookie；之后的请求使用这个 cookie。新的 QA 登录会结束该地址之前的会话，因此每个地址同一时间只保持一个会话。错误的密钥返回 `401 not_a_qa_secret`，未被录入的地址返回 `403 not_invited`，来自其他来源的请求返回 403。QA 登录与 Google 回调共用限额：同一客户端地址（IPv6 取其 /64）每 15 分钟 30 次，之后返回 `429 rate_limited`。

在生产部署（`environment: prod`）中，QA 地址永远不会充当运营者：如果部署文件里某个 QA 地址的 `allow` 条目设置了 `admin: true`、`operator` 权限或角色，或者 `client_staff: true`，该文件会被拒绝；人员页面会拒绝把 QA 地址设为管理员；已存储在 QA 地址上的管理员标记也不产生任何效力（主机会记录一条警告，并写明该账户）。进行管理工作时，请用 Google 登录运营者。密钥及其哈希都不会写入日志、事件、会话记录或导出内容；主机只在内存中保存它们的哈希。

### 在 Docker Compose 中上线

[`docker-compose.yml`](../../../docker-compose.yml) 中的 `golive` 服务就是上线部署器（[`agentogami/hosts/golive_service.py`](../../../agentogami/hosts/golive_service.py) 负责准备它，然后运行 `python -m agentogami.hosts.golive_deployer`）。当有人在 Studio 中点击 **上线（Go live）**、**启动（Start）** 或 **停止（Stop）** 时，应用会把这个请求写入两个容器共享的队列目录，再由部署器执行：

- 它把每个上线的智能体启动为自己独立的 Docker Compose 项目（`agentogami-live-<workspace>`）：智能体的应用、它自己的 Postgres 和聊天页面，分别位于两个独立的网络中。只有聊天页面对外发布，绑定在 `127.0.0.1` 上，使用 `AGENTOGAMI_GOLIVE_PORTS`（默认 `8100-8199`）中下一个空闲端口。Studio 会把这个地址显示给服务器的运营者（即 Studio 令牌的持有者）。
- 它会先检查智能体的导出内容，并以名称拒绝本服务器无法提供的东西，例如需要代码沙箱的智能体，或者其凭据无法携带的连接。
- 上线的智能体使用本服务器的模型密钥：对部署文件中的每个提供方，取 Studio 运营者区域保存的密钥，没有则取 `.env` 中的密钥。它不会得到环境变量中的其他任何内容：既没有数据库地址，也没有 Studio 令牌。它的模型请求直接发送给提供方，地址是部署文件中的 `base_url`。修改密钥之后，运行 `docker compose restart golive`，然后在每个上线的智能体上点击 **启动（Start）**。
- 停止服务栈之后，上线的智能体仍会继续运行，并在服务器重启后自动恢复（它的容器设有 `restart: unless-stopped`）。在 Studio 中点击 **停止（Stop）** 会删除它的容器，但保留其数据。

**Docker 套接字意味着什么。** 部署器挂载了 Docker 套接字（`/var/run/docker.sock`，或 `DOCKER_SOCKET`）。控制该套接字的人，就以 root 身份控制这台主机。这正是只有部署器拥有它的原因：运行智能体、读取每个客户输入的应用从不持有它（`tests/hosts/test_golive_compose_service.py` 会检查这一点）。部署器只把请求当作数据接收（ID、版本、受众、网站来源以及智能体的导出内容），用固定的模板渲染每个智能体的 Compose 文件，从不运行请求中指定的任何命令、镜像、端口或卷。它以无特权的 `golive` 用户（uid 10002）运行，带有套接字所属的用户组，并在以 root 身份准备好其文件夹之后才切换到该用户。它使用主机的网络，因为它要在 `127.0.0.1` 上读回每个智能体。

**文件放在哪里。**

| 设置（`.env`） | 默认值 | 说明 |
|---|---|---|
| `AGENTOGAMI_GOLIVE_HOME` | 运行 `docker compose` 所在文件夹中的 `.golive` | 上线智能体的文件夹、生成的机密（权限 `0600`）以及部署器自己的配置。必须是绝对路径，并以相同路径挂载到容器内，因为 Docker 守护进程读取的是主机上的智能体文件夹。请与 Docker 卷一起备份。其中的文件属于 uid 10002：停止智能体之后，用 `docker run --rm -v "$PWD:/x" alpine rm -rf /x/.golive` 删除它 |
| `AGENTOGAMI_GOLIVE_PORTS` | `8100-8199` | 聊天页面的端口，绑定在 `127.0.0.1` 上 |
| `AGENTOGAMI_GOLIVE_SUBNETS` | 留空：`10.231.0.0/16` | 智能体网络所用的私有地址段。如果这个段已在本主机上使用，请设置另一个（同一主机上的两个服务栈需要两个地址段） |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | 你的 Docker 套接字；例如使用 rootless Docker 时为 `$XDG_RUNTIME_DIR/docker.sock` |

每次都在同一个文件夹中运行 `docker compose`，或者把 `AGENTOGAMI_GOLIVE_HOME` 设为绝对路径：部署器只在那个文件夹中找到它的上线智能体。

**没有它时。** `docker compose up -d --wait --scale golive=0` 会在没有部署器的情况下运行服务栈。此时 Studio 会显示部署器没有运行，上线请求会等待它就绪，而已经上线的智能体继续提供服务。导出功能（**设置 → 导出 / 下载软件包（Export / Download package）**）仍然可用。

`docker compose logs golive` 会显示部署器做了什么，每一步一行，并说明为什么某次上线被拒绝。它从不记录密钥。

### 上线：已上线智能体的模型请求去向

当上线（Go live）在你的服务器上提供智能体服务时（上线部署器：即上面的 `golive` 服务，或者你自己搭建的主机上运行的 `python -m agentogami.hosts.golive_deployer --config <golive.yaml>`），每个智能体，无论是内部的还是面向客户的，默认都运行在**你服务器自己的模型服务**上：也就是部署器所配置的网关和提供方密钥。人们无需你做任何操作，就能让智能体上线。Studio、智能体的路由记录和它的导出内容都会明确写出 "this server's managed model services"（本服务器的托管模型服务），不写具体地区。

要求面向客户的智能体改为运行在指定地区的提供方账户上（例如合同承诺客户数据在何处处理时），请在部署器配置所在的文件夹中（在 Compose 服务栈中为 `AGENTOGAMI_GOLIVE_HOME`）编写 `golive.routes.yaml`：

```yaml
policy: client        # managed (the default when there is no file) | client | test
```

在 `policy: client` 下，只有当客户智能体的工作区被分配到 `golive.deployments.yaml`（同一文件夹）中的直连路由，或列在 `exceptions:` 中时，它才能上线；否则上线会被拒绝，并显示这句话：“This agent serves customers, so it needs a model route in a named region…”（这个智能体服务客户，因此需要一条指定地区的模型路由……）。内部智能体继续使用你服务器的模型服务。`policy: test` 会服务所有智能体，但在 `env: prod` 下会被拒绝。部署器每分钟以及每次提供服务时都会重新读取这两个文件，无需重启。

部署器在你写的文件无法被遵循时会失败关闭：无法读取、含有未知键或未知策略词的 `golive.routes.yaml`，或者没有指明策略的该文件，都会按 `policy: client` 处理；存在但无法使用的 `golive.deployments.yaml` 会拒绝所有客户智能体；被分配到未通过检查的路由的工作区会被拒绝上线，而不会改用你自己的模型服务。智能体、它的导出内容或 Studio 发送的任何东西都无法改变策略：只有服务器上的这些文件可以。

### 上线：服务器重启之后

服务器重启后，已上线的智能体会自行恢复。它的长期运行容器（应用、它的数据库、聊天页面，以及内部智能体的代码沙箱）都设有 Docker 的 `restart: unless-stopped`，因此 Docker 启动时会再次启动它们；一次性步骤（数据库迁移和知识加载）从不重新启动。被人停止的智能体保持停止：**停止（Stop）** 会删除它的容器（数据保留），因此 Docker 没有任何东西可以启动。有两件事需要你负责：Docker 必须在开机时启动（`systemctl enable docker`），并且部署器本身必须保持运行。Compose 服务栈的 `golive` 服务设有 `restart: unless-stopped`；如果你在主机上运行部署器，则需要一个设置了 `Restart=always` 或类似选项的 systemd 单元。部署器停止期间，已经上线的智能体继续提供服务；有人在此期间请求的上线或停止，会在队列中等待，并在部署器恢复后执行。

---

## 2. 把已构建的智能体打包为单容器 appliance

智能体通过 Studio 中的黄金自测（golden self-test）之后，请从 Studio 导出它的包（**设置 → 导出 / 下载软件包（Export / Download package）**），或者组装一个智能体文件夹（`agent.yaml`、`tools/`、`knowledge/`），然后用 [`deploy/appliance/Dockerfile`](../../../deploy/appliance/Dockerfile) 构建它。

完整的 appliance 运维手册见 [`deploy/appliance/README.md`](../../../deploy/appliance/README.md)，内容包括：

- 内嵌与外部 PostgreSQL 两种模式
- 首次启动时自动加载知识向量
- 签发并轮换用于 `/v1/chat/completions` 和 `/mcp` 的 `ak_` 承载密钥
- 内置的所有者控制台（`/console`），无需重建镜像即可切换模型提供方或轮换 API 密钥

## 下一步

- [使用你的智能体](../../USE-YOUR-AGENT.md)：聊天页面、网站组件、API 和 MCP 的地址、密钥与限额。
- [模型提供方与本地模型](../../PROVIDERS.md)：选择并配置模型。
- [参考参数](../../REFERENCE-PARAMETERS.md)：每一项限额和默认值。
