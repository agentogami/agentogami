---
translation:
  source: c387251f5905
  status: "draft, needs a native reader"
---
# 첫 번째 에이전트: 클론에서 첫 답변까지

대상: 엔진이 직접 만든 도구를 실행하는 모습을 보고 싶은 Python 개발자 · 읽는 데 5분, 따라 하는 데 약 10분

다섯 단계로 진행합니다. 설치, 프로젝트 만들기, 도구 하나 작성, 서비스 실행, 에이전트와 대화입니다. Python 3.12, Anthropic API 키, Docker(또는 pgvector가 설치된 Postgres 16 데이터베이스)가 필요합니다.

## 1. 설치

이 저장소를 클론한 폴더에서 실행합니다.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[kernel,service]"
```

## 2. 프로젝트 만들기

```bash
agentogami new my-agent --dir ../my-agent
cd ../my-agent
```

프로젝트에는 에이전트(`agent.yaml`), 시스템 프롬프트(`prompts/system.md`), 도구 하나(`src/my_agent/tools/words.py`의 `text.word_count`), 배포 파일이 들어 있습니다. 각 파일의 설명은 프로젝트의 `README.md`에 있습니다.

## 3. 도구 하나 작성

`src/my_agent/tools/units.py`를 만듭니다.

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

에이전트의 도구 모듈이 이 도구를 가지도록 `src/my_agent/tools/__init__.py`에 한 줄을 추가합니다.

```python
from my_agent.tools.units import km_to_miles
```

에이전트가 언제 도구를 써야 하는지 알도록 `prompts/system.md`에도 한 줄을 추가합니다.

```text
When you are asked to convert kilometres to miles, call the units.km_to_miles tool and report its result.
```

도구는 `AuthorizedAction`을 받습니다. 검증과 권한 확인을 마친 인자이며, 모델이 쓴 원문이 아닙니다. 외부를 바꾸는 도구(쓰기)는 승인 방식을 직접 선언해야 합니다. 자세한 내용은 [MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md)와 프로젝트의 `write_tools.py` 예제를 보세요.

## 4. 서비스 실행

모델 키의 값을 환경 변수로 지정합니다(파일에는 절대 넣지 않습니다). 그다음 개발 호스트를 시작합니다.

```bash
export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=sk-ant-...
agentogami dev
```

`agentogami dev`가 하는 일은 다음과 같습니다.

- 에이전트를 `http://127.0.0.1:8000`에서 서비스합니다. 이 컴퓨터에서만 접속할 수 있고(공개 주소는 거부됩니다), API 문서는 `http://127.0.0.1:8000/api/docs`에 있습니다.
- `AGENTOGAMI_SECRET_POSTGRES_DSN`이 설정되어 있으면 그 데이터베이스를 씁니다. 없으면 `127.0.0.1`에서 일회용 Postgres 컨테이너(`pgvector/pgvector:pg16`)를 시작합니다. 데이터는 메모리에만 있고, dev를 종료하면 컨테이너도 삭제됩니다.
- 데이터베이스 마이그레이션을 실행합니다.
- 새 로컬 토큰을 `.agentogami/dev-token`에 씁니다. 파일은 본인만 읽을 수 있습니다. 이 토큰은 현재 dev 프로세스에서만 유효합니다. 다른 방식으로 띄운 호스트는 이 토큰을 거부하고, dev를 다시 시작하면 새 토큰이 만들어집니다. 이 폴더는 `.gitignore`에 들어 있습니다.

다른 옵션: 포트를 바꾸려면 `agentogami dev --port 8010`을 사용합니다. 종료는 Ctrl+C입니다. 파일을 고쳐도 자동으로 다시 불러오지 않으므로, 종료했다가 다시 시작하세요.

## 5. 에이전트와 대화

두 번째 터미널에서, 같은 가상 환경을 활성화한 상태로 프로젝트 폴더에서 실행합니다.

```bash
agentogami run
```

```text
you> How far is 42 km in miles?
agent> 42 km is 26.10 miles.
```

`agentogami run`은 호스트의 HTTP 경로를 그대로 사용하며, `.agentogami/dev-token`의 토큰으로 인증합니다. 어떤 작업이 승인을 기다리면 그 작업을 보여 주고 물어봅니다. 입력한 답은 검토자의 답과 마찬가지로 호스트의 승인 경로로 전달됩니다. 종료하려면 `exit`를 입력하세요. 다른 포트를 쓰려면 `agentogami run --url http://127.0.0.1:8010`을 사용합니다.

## 선택 사항: 형식이 정해진 (JSON) 답변

다른 프로그램이 에이전트의 답변을 읽어야 한다면, `agent.yaml`에 답변의 형태를 JSON Schema(Draft 2020-12, 최상위는 객체)로 지정합니다.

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

`prompts/system.md`에 그 객체로 답하라고 적습니다. dev를 종료했다가 다시 시작한 뒤 질문합니다.

```text
you> How far is 10 km in miles?
agent> {"km":10,"miles":6.21}
```

- JSON 객체인 답변은 저장하기 전에 스키마로 검사합니다. 틀린 답변은 문제 목록과 함께 모델에게 돌려보내며, 실행당 출력 재시도 3회 안에서 처리합니다.
- `always: true`이면 JSON 객체가 아닌 답변도 다시 요청합니다. 때때로 일반 문장으로 답해도 되는 에이전트라면 이 줄을 빼세요(`false`).
- 재시도를 모두 쓰면 실행은 실패로 끝나고 답변은 저장되지 않습니다. `agentogami run`은 `the run ended failed (output_invalid)`를 출력합니다.
- 답변은 여전히 문자열, 즉 JSON 텍스트입니다. 프로그램에서 직접 파싱하세요.

## 다음 단계

- 사용자에게 공개하기: [USE-YOUR-AGENT.md](../../USE-YOUR-AGENT.md)
- CI와 같은 방식으로 프로젝트 검사하기: `agentogami check --env dev`
- 다른 모델이나 프로바이더 선택하기: [PROVIDERS.md](../../PROVIDERS.md)
- 도구, 승인, MCP 서버: [MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md)
- 엔진의 동작 방식과 보장 사항: [ARCHITECTURE.md](../../ARCHITECTURE.md)
