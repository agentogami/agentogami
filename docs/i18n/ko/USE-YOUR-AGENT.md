---
translation:
  source: f30881f3fed2
  status: "draft, needs a native reader"
---
# 에이전트 사용하기

대상: 에이전트를 라이브로 올렸고, 사람이나 소프트웨어가 에이전트와 대화하게 하려는 모든 사용자 · 10분

라이브 에이전트에는 문이 네 개 있습니다. 각 문은 직접 켜야 하며, 모두 같은 거버넌스가 적용된 에이전트(같은 도구, 승인, 예산, 한도)로 연결됩니다.

| 문 | 사용하는 사람 | 공유하는 것 |
|---|---|---|
| [채팅 페이지](#1-채팅-페이지) | 고객, 동료 | 링크 |
| [웹사이트 위젯](#2-웹사이트-위젯) | 웹사이트 방문자 | HTML 한 줄 |
| [API](#3-api-openai-형식) | 직접 만든 소프트웨어 | 베이스 URL과 키 |
| [MCP](#4-mcp) | Claude, Cursor, VS Code 같은 AI 앱 | MCP URL과 키 |

각 주소를 어디서 찾는지는 에이전트가 실행되는 곳에 따라 다릅니다. 맨 끝의 [주소: 직접 운영하는 서버 또는 호스팅 플랫폼](#주소-직접-운영하는-서버-또는-호스팅-플랫폼)을 보세요.

## 시작하기 전에

- 에이전트가 **라이브**(live)여야 합니다. 라이브로 전환(Go live)은 Studio의 빌드 마지막에 나오는 카드입니다.
- **고객용 에이전트**여야 합니다. 내부용 에이전트는 직원용이므로 공개 채팅 페이지, 위젯, 개발자 키가 없습니다.
- 서버가 에이전트를 공개 주소로 서비스해야 합니다. 그렇지 않으면 Studio에 "Not switched on here"(여기서는 켜져 있지 않음)가 표시됩니다. [SELF-HOSTING.md](../../SELF-HOSTING.md)를 보세요.

## 1. 채팅 페이지

채팅 페이지는 에이전트를 위한 웹 페이지입니다. 방문자는 계정이 필요 없습니다.

1. Studio에서 에이전트를 열고 **설정 → 사람들이 접속하는 곳**(Settings → Where people reach it)으로 이동합니다.
2. **공개 링크**(public link)를 켭니다. 링크를 아는 사람은 누구나 에이전트를 쓸 수 있고 그 대화가 내 예산을 쓰므로, Studio가 확인을 요청합니다.
3. **링크 복사**(Copy link)를 누르고 공유합니다.

링크는 `/chat`으로 끝납니다. 호스팅 플랫폼에서는 `https://<your-host>/agents/<agent-slug>/chat`, 에이전트 어플라이언스에서는 `http://<your-host>:8080/chat` 같은 형태입니다.

에이전트 어플라이언스에는 Studio가 없습니다. 에이전트의 배포 파일에 `public_widget`이 선언되어 있으면 채팅 페이지가 켜지고, `APPLIANCE_PUBLIC_URL`에 설정한 주소로 서비스됩니다.

방문자는 주소별로 제한되므로 방문자 한 명이 예산을 다 쓸 수는 없습니다. 어플라이언스는 한 주소에서 분당 새 세션 10개, 메시지 20개, 완료(completion) 30개를 허용합니다. 호스팅 플랫폼은 분당 위젯 호출 120회를 허용합니다. 한도를 넘으면 `Retry-After` 헤더와 함께 `429`로 응답합니다.

## 2. 웹사이트 위젯

위젯은 내 웹사이트에서 열리는 채팅 버튼입니다. 자체 섀도 루트 안에 그려지므로 내 사이트의 스타일과 위젯의 스타일이 서로 영향을 주지 않습니다.

1. 위의 방법대로 공개 링크를 켭니다. 위젯이 이 링크를 사용합니다.
2. **설정 → 사람들이 접속하는 곳**에서 **허용된 웹사이트**(allowed websites)에 내 웹사이트를 추가합니다. 예: `https://www.example.com`. **허용 후 다시 시작**(Allow and restart)을 누릅니다. 목록에 없는 웹사이트에서는 채팅이 나타나지 않으며, 브라우저 콘솔에 이유가 표시됩니다. 어플라이언스에서는 `APPLIANCE_WIDGET_ORIGINS`에 웹사이트를 쉼표로 구분해 나열합니다.
3. Studio가 보여 주는 스니펫을 복사해 페이지에 붙여 넣습니다. 형태는 다음과 같습니다.

```html
<script src="https://<your-host>/agents/<agent-slug>/widget.js" data-key="PUBLIC_KEY" data-host="https://<your-host>/agents/<agent-slug>" async></script>
```

항상 Studio에서 실제 줄을 복사하세요. 에이전트 고유의 `data-key`가 들어 있습니다. `data-key`는 위젯용으로 만든 공개 키입니다. API 키가 아니므로 페이지에 넣어도 안전합니다. `data-host` 속성은 호스팅 플랫폼처럼 에이전트가 경로 아래에서 서비스될 때 나타납니다.

웹사이트가 사용자를 로그인시킨다면, 사이트의 **서버**가 사용자가 누구인지 위젯에 전달해서 위젯이 사용자를 알아보게 할 수도 있습니다. 이때 `data-user-id`, `data-user-ts`, `data-user-hmac`을 보내며, 서버에만 있는 신원 시크릿으로 서명합니다. 브라우저에서 이 값을 계산하지 마세요. 서명 함수는 [`agentogami/hosts/delivery_widget.py`](../../../agentogami/hosts/delivery_widget.py)의 `sign_identity`입니다.

## 3. API (OpenAI 형식)

내 소프트웨어는 어떤 OpenAI 클라이언트로든 에이전트와 대화할 수 있습니다. 에이전트는 `POST /v1/chat/completions`로 답하고 `GET /v1/models`에 자신을 나열합니다.

### 키 받기

1. Studio에서 **소프트웨어 연결**(Connect your software)을 엽니다. 라이브 에이전트 목록이 나옵니다.
2. 에이전트를 고르고 **키 만들기**(Create key)를 누릅니다. "Order system"처럼 이름을 붙입니다.
3. 키를 복사합니다. 키는 **한 번만** 표시됩니다. 서버에 보관하고, 브라우저나 앱에는 절대 넣지 마세요.

플랫폼 키는 `alk_`로 시작합니다. 키는 에이전트 하나에 속합니다. 에이전트당 라이브 키를 최대 50개까지 둘 수 있고, **폐기**(Revoke)하면 키가 즉시 멈춥니다.

같은 패널에 정확한 베이스 URL, 복사해 쓸 수 있는 예제, **연결 테스트**(Test connection) 버튼이 있습니다.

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

### 에이전트가 요청을 읽는 방식

- **대화는 에이전트가 유지합니다.** 새 메시지만 보내세요. 에이전트가 이전 턴을 이미 가지고 있으므로, 각 요청에서 마지막 `user` 메시지만 사용합니다.
- **고객마다 `user`를 보내세요.** 키는 내 시스템 전체를 나타냅니다. 대화는 키와 `user` 필드(또는 `X-Agentogami-Session` 헤더)로 구분됩니다. 없으면 둘 다 "안녕하세요"로 시작한 두 고객이 한 대화를 공유합니다.
- **`model` 이름은 무시됩니다.** 에이전트는 자기 자신으로 답합니다. `GET /v1/models`가 에이전트의 이름을 나열합니다.
- **`tools`, `functions`, 1이 아닌 `n`은 거부되며** `400`을 돌려줍니다. 에이전트의 도구는 요청이 아니라 에이전트의 일부입니다.
- **스트리밍을 지원합니다.** `stream: true`를 지정하세요.
- **출처.** 모든 답변에 `{title, url}` 목록인 `x_agentogami.citations`가 들어 있습니다.

### 느린 답변과 승인

답변은 사라지지 않으며, 느리다는 이유만으로 API가 5xx로 응답하지 않습니다.

- **느린 답변**은 고정된 "아직 작업 중" 문장과 `x_agentogami: {run_id, status: "working"}`와 함께 `202`를 돌려줍니다. 실행은 계속됩니다. 나중에 같은 키로 `GET /agents/<agent-slug>/v1/runs/<run_id>`를 호출해 결과를 읽으세요.
- **승인이 필요한 쓰기**는 `x_agentogami: {run_id, status: "waiting_approval"}`와 함께 `200`을 돌려줍니다. 사람이 Studio에서 승인합니다. 호출자도 모델도 승인할 수 없습니다. 이후에는 실행 id로 실행을 읽으세요.

### 한도

아래는 호스팅 플랫폼의 한도입니다. 모두 키별이며 슬라이딩 1분 구간으로 셉니다. [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md)의 "Developer platform"을 보세요.

| 한도 | 값 |
|---|---|
| 실행을 시작하는 질문 | 분당 30회 |
| 모든 종류의 요청 | 분당 120회 |
| 동시에 작성 중인 답변 | 4개 |
| 에이전트당 라이브 키 | 50개 |
| 주소당 잘못된 키 | 분당 10회, 이후 `429` |

### 오류

오류는 OpenAI의 오류 형식 `{"error": {"message", "type", "code"}}`을 사용합니다.

| 상태 | 코드 | 해야 할 일 |
|---|---|---|
| `401` | `invalid_api_key` | 키가 틀렸거나, 폐기되었거나, 다른 에이전트의 키입니다. 응답에서는 어느 쪽인지 알려 주지 않습니다. |
| `400` | `unsupported_parameter` | `tools`, `functions`, `n`을 제거하세요. |
| `403` | `internal_agent` | 내부용 에이전트는 개발자 키를 받지 않습니다. |
| `409` | `session_busy` | 에이전트가 이 대화의 답변을 아직 쓰는 중입니다. `x_agentogami.run_id`에 표시된 실행을 기다리세요. |
| `429` | `rate_limit_exceeded`, `too_many_concurrent_runs`, `agent_busy` | `Retry-After` 헤더에 적힌 초만큼 기다린 뒤 다시 시도하세요. |
| `503` | `agent_unavailable` | 에이전트가 지금 서비스하지 않습니다. 예를 들어 다시 시작하는 중입니다. `Retry-After`가 다시 시도할 시점을 알려 줍니다. |

호스팅 플랫폼의 `429`에는 `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`도 들어 있습니다.

## 4. MCP

MCP를 쓰면 Claude, Cursor, VS Code 같은 AI 앱이 에이전트에게 질문할 수 있습니다. 에이전트는 상태를 저장하지 않는 **Streamable HTTP** MCP 서버를 제공합니다.

- **주소:** 호스팅 플랫폼에서는 `https://<your-host>/agents/<agent-slug>/mcp`, 단일 에이전트에서는 `/mcp`.
- **키:** API와 같은 키를 `Authorization: Bearer <key>`로 보냅니다.
- **도구:** `ask(message, conversation_id?)`는 메시지 하나를 보내고 출처가 달린 답변을 돌려줍니다. `get_run(run_id, wait_s?)`는 아직 작업 중이던 실행을 확인합니다.
- **리소스:** `agent://card`가 에이전트를 설명합니다.
- **거버넌스 적용:** MCP 클라이언트는 쓰기를 승인할 수 없습니다. 쓰기는 Studio에서 사람이 승인할 때까지 기다립니다.

연결(Connect) 패널에 MCP URL과 앱별 예제가 있습니다. 에이전트에서 MCP가 아직 켜지지 않았다면 에이전트를 한 번 중지했다가 다시 시작하세요.

### Claude Code

```bash
claude mcp add --transport http --scope project my-agent \
  'https://<your-host>/agents/<agent-slug>/mcp' \
  --header 'Authorization: Bearer ${AGENTOGAMI_API_KEY}'
```

작은따옴표가 중요합니다. Claude Code가 키가 아니라 변수 이름을 `.mcp.json`에 저장하기 때문입니다.

### Cursor

다음 내용을 `.cursor/mcp.json`으로 저장하세요.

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

연결 패널에는 Claude Desktop, VS Code, Windsurf, Python 예제도 있습니다.

### MCP 한도

- `ask`는 실행을 시작하므로 키의 분당 30회 실행 한도에 포함됩니다.
- `ask`는 답변을 최대 50초 기다립니다. 그 뒤에는 `run_id`와 함께 `status: working`을 돌려줍니다. 기다리려면 `wait_s`(0~60초)와 함께 `get_run`을 쓰세요.
- 다른 웹사이트에서 온 브라우저 요청은 `403`으로 거부됩니다.

## 주소: 직접 운영하는 서버 또는 호스팅 플랫폼

| 에이전트가 실행되는 곳 | 채팅 페이지 | 위젯 | API와 MCP | 키 |
|---|---|---|---|---|
| **Studio가 있는 플랫폼** (호스팅, 또는 라이브 전환(Go live)을 설정한 자체 플랫폼) | `https://<host>/agents/<slug>/chat` | `https://<host>/agents/<slug>/widget.js` | `https://<host>/agents/<slug>/v1`과 `/mcp` | `alk_...`, **소프트웨어 연결**에서 생성 |
| **에이전트 어플라이언스** (에이전트 하나, 컨테이너 하나) | `http://<host>:8080/chat` | `http://<host>:8080/widget.js` | `http://<host>:8080/v1`과 `/mcp` | `ak_...`, 소유자가 `/console`의 콘솔에서 생성 |

- **`<slug>`는 에이전트의 공개 주소용 단어입니다.** 에이전트 이름에 임의의 문자 여섯 개가 붙은 것입니다. Studio에서 볼 수 있습니다. 비밀이 아니며 접근 권한도 주지 않습니다. API 호출에는 여전히 키가 필요합니다.
- **직접 운영하기.** 기본 Docker Compose 스택은 Studio와 디자이너를 실행합니다. 운영자가 `AGENTOGAMI_SECRET_DEVELOPER_GATEWAY`와 `AGENTOGAMI_PUBLIC_URL`을 설정하고 라이브 전환(Go live) 디플로이어를 실행하기 전까지, Studio는 키 항목에 "Not switched on here"를 표시합니다. [SELF-HOSTING.md](../../SELF-HOSTING.md)를 보세요. 이런 설정 없이 에이전트 하나만 서비스하려면 어플라이언스로 패키징하세요: [`deploy/appliance/README.md`](../../../deploy/appliance/README.md).
- **호스팅 플랫폼 사용하기.** Studio가 에이전트의 연결 패널에 정확한 주소를 보여 줍니다.
- **리버스 프록시 뒤에서.** 프록시가 `X-Forwarded-For`를 덮어쓸 때만 `AGENTOGAMI_TRUST_PROXY=1`을 설정하세요. 설정하지 않으면 방문자별 한도가 방문자를 구분하지 못하고, 플랫폼의 공개 채팅 문은 닫힌 채로 있습니다.

## 문 닫기

| 문 | 끄는 방법 |
|---|---|
| 채팅 페이지와 위젯 | **설정 → 사람들이 접속하는 곳 → 공개 링크 끄기**(Turn off the public link). 둘이 함께 멈춥니다. 어플라이언스에서는 채팅 채널이 에이전트의 배포 파일(`public_widget`)에서 정해집니다. [`deploy/appliance/README.md`](../../../deploy/appliance/README.md)의 "The chat channel"을 보세요. |
| 한 웹사이트의 위젯 | 허용된 웹사이트에서 그 웹사이트를 제거합니다. |
| API와 MCP | **소프트웨어 연결**에서 키를 **폐기**(Revoke)합니다. 폐기는 즉시 적용됩니다. 어플라이언스에서는 소유자가 콘솔에서 폐기합니다. |
| 전부 | Studio에서 에이전트를 **중지**(Stop)합니다. 데이터는 보존됩니다. |

## 다음 단계

- [셀프 호스팅](../../SELF-HOSTING.md): 프로덕션 설정, 팀 로그인, 어플라이언스.
- [거버넌스가 적용된 도구와 MCP 작성](../../MCP-AND-TOOLS.md): 사람들이 접속한 뒤 에이전트가 할 수 있는 일.
- [참조 파라미터](../../REFERENCE-PARAMETERS.md): 모든 한도와 그 값의 출처.
