---
translation:
  source: a5dc832f660e
  status: "draft, needs a native reader"
---
# 준비된 연결 추가하기

대상: 디자이너가 연결할 수 있는 시스템을 추가하는 기여자 · 읽는 데 13분, 테스트에는 더 오래 걸립니다

에이전트를 만드는 사람이 "내 Calendly에 예약이 들어가야 해요"라고 말합니다. Agentogami가 그 시스템을 이미 알고 있으면, 디자이너가 찾아보고 **로그인**(Sign in) 버튼(또는 키 하나를 넣는 칸)이 있는 카드 하나를 열며, 사용자는 주소를 입력하거나 API 문서를 읽을 필요가 없습니다. 그 지식이 **준비된 연결**(ready connection)입니다. `agentogami/data/connections/`에 시스템마다 작은 YAML 파일 하나가 있습니다. 시스템을 추가하려면 그 파일만 담은 풀 리퀘스트를 올리면 됩니다. 시스템마다 엔진 코드를 쓰지 않으며, 모든 항목이 같은 방식으로 작성됩니다.

이 가이드는 필드별 형식, 모든 항목이 따르는 규칙, 오프라인 검사, 라이브 검사, 풀 리퀘스트에 담을 내용을 다룹니다.

## 준비된 연결이 지금 하는 일

- 디자이너의 `find_connection` 도구가 이름이나 다른 이름으로 항목을 찾아서, 그 시스템이 무엇을 제공하는지, 사용자가 어떻게 연결하는지, 어떤 도구가 데이터를 읽고 어떤 도구가 바꾸는지를 디자이너에게 알려 줍니다.
- `catalog: <slug>`와 함께 `record_connection_need`를 호출하면 카드가 열립니다. 플랫폼은 주소, 로그인 방식, 스코프를 모델이 아니라 항목에서 가져옵니다.
- 도구 목록을 가져올 때, 항목에서 읽기로 표시한 도구는 서버가 내가 검토한 모습 그대로 계속 제공하는 한 묻지 않고 실행됩니다("검토된 다이제스트" 참고). 그 밖의 모든 도구는 쓰기이며, 쓰기는 매번 사용자에게 먼저 묻습니다.

이 버전에서는 `kind: mcp` 항목(로그인이나 키가 필요한 공급업체 자체의 원격 MCP 서버)만 카탈로그에서 열리고 라이브로 검사됩니다. 다른 종류도 형식에서 허용되고 조회에 표시되므로 디자이너가 사용자에게 할 일을 알려 줄 수 있지만, 카탈로그 없이 연결할 때와 같은 방식으로 연결됩니다.

## 필드별 형식

JSON Schema는 `agentogami/schemas/connection-entry.schema.json`입니다. 완성된 항목은 다음과 같습니다.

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

| 필드 | 담는 내용 |
|---|---|
| `catalog_version` | 항상 `1`. |
| `slug` | `.yaml`을 뺀 파일 이름. 소문자, 숫자, `_`이며 문자로 시작하고 최대 32자입니다. 연결된 서버의 이름도 됩니다. |
| `name` | 사람들이 쓰는 시스템 이름. |
| `also_called` | 사람이 쓸 만한 다른 이름: 공급업체의 도메인, 제품 이름, 쉬운 말("booking page"). 최대 12개. |
| `what_it_gives` | 한 줄: 에이전트가 이것으로 무엇을 읽거나 할 수 있는지. |
| `kind` | `mcp`(공급업체 자체의 원격 MCP 서버), `http`(웹 API), `database`, `email`. |
| `reach.url` | 공급업체 자체 서버의 주소. `mcp`에서는 원격 MCP 엔드포인트입니다. https, 공개 호스트 이름, 쿼리 문자열 없음. |
| `auth.type` | `oauth`: 사용자가 카드에서 로그인합니다. 서버가 클라이언트의 자체 등록을 허용해야 합니다. `key`: 사용자가 카드에 키 하나를 붙여 넣습니다. `oauth_registered`: 서버가 직접 등록한 앱을 요구합니다. 아직 지원하지 않습니다. |
| `auth.header` | `key`에만 해당: 키를 넣는 헤더(예: `X-Api-Key`). 생략하면 키를 bearer 토큰으로 보냅니다. |
| `scopes.read`, `scopes.write` | 로그인 스코프. 현재 카드는 읽기 스코프만 요청합니다. 동작하는 가장 작은 범위를 요청하세요. |
| `tools.reviewed_digest` | 라이브 검사가 출력하는 다이제스트. `mcp`에서 필수입니다. |
| `tools.read` | 읽기만 하는 도구. 각 도구는 정말 읽기만 해야 합니다. 내가 보증하는 것입니다. |
| `tools.write` | 무언가를 바꾸는 도구. |
| `tools.personal_data` | 다른 사람의 데이터를 보여 주거나 건드리는 도구(각각 `read` 또는 `write`에도 나열). |
| `steps` | `key`용: 사용자가 키를 어디서 찾는지 알려 주는 쉬운 단계, 최대 다섯 개. |
| `probe` | 인자가 없고 연결이 동작함을 증명하는 무해한 읽기 하나. `tools.read`에 있어야 합니다. |
| `note` | 에이전트를 위한 약 다섯 줄: 이 시스템이 무엇에 쓰이고 도구들이 어떻게 맞물리는지. 최대 600자. |
| `source` | 서버나 API에 대한 공급업체의 문서 페이지. |
| `reviewed` | 라이브 검사를 한 날짜. |

## 모든 항목이 따르는 규칙

1. **공급업체 자체의 서버 또는 API.** 제3자 중계나 "모든 앱을 하나로" 서비스는 안 됩니다.
2. **시크릿 없음.** 파일 어디에도 키, 토큰, 비밀번호, 클라이언트 시크릿을 넣지 않습니다. 테스트가 시크릿처럼 생긴 값을 거부합니다.
3. **읽기 전용 표시가 없는 도구는 쓰기이고, 쓰기는 항상 사용자에게 묻습니다.** 도구가 읽기만 한다고 확인한 뒤에만, 그리고 서버의 도구가 내 검토와 계속 일치하는 동안에만 `read`에 나열할 수 있습니다(다음 절).
4. **가장 작은 스코프.** 읽기 스코프를 먼저, 쓰기 스코프는 에이전트가 무언가를 바꿔야 할 때만.
5. **다른 사람의 데이터는 명시합니다.** 다른 사람의 기록을 보여 주거나 바꾸는 도구는 `personal_data`에 나열합니다.
6. **서버가 보낸 텍스트는 신뢰할 수 없습니다.** 플랫폼은 모델이 읽기 전에 각 도구 설명을 1,200자에서 자르고 지시처럼 보이는 문구를 제거합니다. 서버의 설명을 `note`에 복사하지 말고 직접 쓴 문장으로 쓰세요.

`tools`의 모든 도구는 `read`와 `write` 중 정확히 하나에만 있습니다. 모든 주소는 https이고 공개 주소입니다. IP 주소, `localhost`, 비공개 또는 내부 호스트 이름은 안 됩니다.

## 검토된 다이제스트

서버는 내가 검토한 뒤에도 도구를 바꿀 수 있습니다. 새 매개변수, 새 설명, 같은 이름 뒤의 다른 동작이 그 예입니다. 그래서 `read` 목록은 내가 본 모습 그대로의 도구에 대해서만 유효합니다. 라이브 검사는 각 읽기 도구의 이름, 설명, 입력 스키마를 서버가 제공하는 그대로 해시하고, 전체에 대한 다이제스트 하나를 출력합니다. 이를 `tools.reviewed_digest`에 붙여 넣습니다.

사용자의 에이전트가 서버의 도구 목록을 가져올 때마다 플랫폼은 읽기 도구를 다시 해시합니다. 다이제스트가 여전히 내 것이면 내 읽기는 읽기입니다. 읽기 도구가 하나라도 바뀌거나 사라지면 항목의 모든 도구가 다시 쓰기로 취급되고(서버 자체가 읽기 전용으로 표시한 경우는 제외), 따라서 호출마다 사용자에게 묻고, 디자이너에게는 서버가 검토 이후 바뀌었다고 알립니다. 항목에 없는 새 도구는 항상 쓰기입니다. 서버에 쓰기 도구를 추가해도 내 검토가 무효가 되지는 않습니다.

이런 일이 생기면 라이브 검사를 다시 실행하고, 무엇이 바뀌었는지 살펴본 뒤, 새 다이제스트가 담긴 풀 리퀘스트를 보내세요.

## 오프라인 검사 실행

모든 항목에 대해 테스트 스위트에서 네트워크 없이 실행됩니다.

```bash
.venv/bin/python -m pytest tests/connections -q
```

항목이 모두 형식에 맞게 파싱되는지, 시크릿처럼 생긴 값이 없는지, https 공개 주소만 쓰는지, 각 도구가 정확히 한 분류에만 있는지, 프로브가 읽기에 들어 있는지를 검사합니다. 테스트 스위트 설정은 `CONTRIBUTING.md`에 있습니다.

형식 자체(`agentogami/connections.py`)를 바꾸면 스키마를 다시 쓰고 커밋하세요.

```bash
.venv/bin/python -c "from pathlib import Path; from agentogami.connections import schema_text; Path('agentogami/schemas/connection-entry.schema.json').write_text(schema_text())"
```

## 라이브 검사 실행

라이브 검사는 내 테스트 계정으로 공급업체의 서버와 통신합니다. 테스트 스위트는 오프라인으로 유지되므로 테스트가 아니라 스크립트입니다.

```bash
# a key entry: the key comes from the environment, never from an argument, and is never printed
CONNECTION_KEY='<your test account key>' .venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml

# a sign-in entry: your browser opens the vendor's sign-in page
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

오프라인 검사를 실행하고, 플랫폼 자체의 로그인 코드(또는 내 키)로 로그인하고, 서버의 도구 목록을 가져오고, 프로브를 호출한 뒤 다음을 출력합니다.

- 서버가 나열하는 모든 도구, 항목이 부여한 분류, 서버가 읽기 전용으로 표시했는지 여부.
- 프로브가 응답했는지 여부.
- 읽기 도구의 `reviewed_digest`. 처음 실행하면 각 읽기 도구가 정말 읽기만 하는지 확인하고, 다이제스트를 항목에 붙여 넣은 뒤 검사를 다시 실행하세요. 나열된 모든 도구가 제공되고, 프로브가 응답하고, 다이제스트가 일치하면 통과합니다.

로그인할 때 브라우저는 내 컴퓨터의 일회용 주소(127.0.0.1, 시스템이 고른 포트)로 돌아옵니다. 토큰은 스크립트의 메모리에만 있으며 쓰거나 출력하지 않습니다. 실제 고객 데이터가 없는 테스트 계정을 사용하세요.

## 풀 리퀘스트에 담을 내용

- 항목 파일 `agentogami/data/connections/<slug>.yaml`만.
- 라이브 검사의 출력(키나 토큰은 나오지 않습니다)과 실행한 날짜.
- 읽기 도구마다 왜 읽기만 하는지 한 줄, `personal_data` 도구마다 누구의 데이터를 건드리는지 한 줄.
- 서버에 대한 공급업체의 문서 페이지(`source`와 같은 것).

메인테이너가 머지하기 전에 라이브 검사를 다시 실행합니다.

아래의 실습 예제는 이 내용을 채운 텍스트로 끝납니다.

## 실습 예제

항목 하나를 처음부터 끝까지 따라가 봅니다. "Example Bookings"는 지어낸 이름입니다. 존재하지 않고, 주소는 `example.com`(예시용으로 예약된 도메인) 아래에 있으며, 파일은 `agentogami/data/connections/`가 아니라 테스트와 함께 `tests/connections/example_bookings.yaml`에 있습니다. 테스트 스위트는 내 컴퓨터의 작은 대역 서버로 세 도구를 제공하므로, 아래 출력은 검사가 이 항목에 대해 실제로 출력하는 내용입니다. 내 항목은 `agentogami/data/connections/<slug>.yaml`에 두고 공급업체의 실제 서버로 검사합니다.

### 지금 추가할 수 있는 것

현재 항목은 사용자가 로그인하는(`auth.type: oauth`) 원격 MCP 서버나 사용자가 붙여 넣는 키(`auth.type: key`)를 받는 원격 MCP 서버를 설명할 수 있습니다. 디자이너는 그런 항목을 찾아서 연결 카드를 열 수 있고, 라이브 검사도 그 항목에 대해 실행됩니다. 다른 종류의 연결(일반 웹 API, 공급업체에 클라이언트를 먼저 등록해야 하는 서버 등)은 프로젝트의 공개 이슈에서 추적합니다. 다른 종류의 항목도 형식에서는 허용되고 디자이너의 조회에도 표시되지만, 그 카드는 카탈로그에서 열리지 않고 라이브 검사도 실행되지 않습니다.

### 1. 항목 작성

공급업체의 MCP 서버 문서 페이지에서 서버 주소, 사용자의 로그인 방식, 요청하는 스코프를 읽으세요. 그다음 파일을 씁니다. `reviewed_digest`는 일단 비워 두세요(4단계에서 라이브 검사가 알려 줍니다). 4단계 이후의 전체 파일은 다음과 같습니다.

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

### 2. 도구마다 읽기인지 쓰기인지 결정

서버가 제공하는 그대로의 각 도구 설명과 매개변수를 읽으세요(라이브 검사가 보여 줍니다). 도구는 호출해도 어디에서도 아무것도 바뀌지 않을 때만 읽기입니다. 만들거나, 바꾸거나, 보내거나, 예약하거나, 결제하거나, 삭제하지 않고, 그런 일을 시작하게 하지도 않아야 합니다. 확실하지 않으면 쓰기입니다. 쓰기는 호출 전에 사용자에게 묻기만 하므로 실수의 대가는 클릭 한 번이지만, 잘못된 읽기는 아무도 승인하지 않은 변경이라는 대가를 치릅니다.

Example Bookings의 경우:

- `list_event_types`는 읽기입니다. 예약할 수 있는 회의의 종류를 돌려주고 매개변수가 없습니다.
- `get_availability`는 읽기입니다. 한 종류의 회의에 대한 빈 시간을 돌려주며, 유일한 매개변수는 그 종류를 고를 뿐입니다.
- `create_booking`은 쓰기입니다. 시간대를 예약하므로 캘린더가 바뀌고 예약된 사람에게 알림이 갑니다. 이름과 이메일 주소를 받으므로 `personal_data`에도 들어갑니다.

프로브는 매개변수가 필요 없는 읽기여서 검사가 아무것도 없이 호출할 수 있습니다. 여기서는 `list_event_types`입니다.

### 3. 오프라인 검사 실행

```bash
.venv/bin/python -m pytest tests/connections -q
```

내 항목을 포함한 모든 항목이 형식과 규칙을 따르면 통과합니다.

```text
............................................                            [100%]
44 passed in 4.71s
```

(항목과 검사가 추가되면 개수가 늘어납니다.) 실패하면 항목과 문제가 표시됩니다. 예: `reach.url is not an https address`.

### 4. 라이브 검사를 실행하고 다이제스트 붙여 넣기

```bash
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

처음 실행할 때는 일치하는 다이제스트가 아직 없으므로, 검사는 붙여 넣을 다이제스트를 출력하고 통과하지 않습니다.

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

목록이 내 항목과 일치하는지, `read`로 표시한 도구가 정말 읽기만 하는지(2단계) 확인하세요. 그다음 `reviewed_digest:` 줄의 값을 `sha256:`까지 포함해 `tools.reviewed_digest`에 복사하고 검사를 다시 실행합니다.

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
PASSED: paste this output into your pull request.
```

같은 도구에 대한 다이제스트는 어느 컴퓨터에서든 같으므로, 검사를 실행하는 메인테이너도 같은 줄을 얻습니다. 공급업체가 나중에 읽기 도구를 바꾸면 다이제스트가 더 이상 일치하지 않고, 누군가 검토해 새 다이제스트를 보낼 때까지 그 도구들은 사용자에게 다시 묻습니다.

### 5. 풀 리퀘스트 열기

풀 리퀘스트에는 항목 파일만 담습니다. Example Bookings에 맞춰 채운 본문은 다음과 같습니다.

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

## 다음 단계

- 보낼 준비가 되었나요? 풀 리퀘스트 절차는 [CONTRIBUTING.md](../../../CONTRIBUTING.md)를 읽으세요.
- 에이전트가 도구를 쓰는 방식 보기: [거버넌스가 적용된 도구와 MCP](../../MCP-AND-TOOLS.md).
