---
translation:
  source: 589589d83cc9
  status: "draft, needs a native reader"
---
# 에이전트는 여기서 어떻게 동작하나

대상: 다른 프레임워크의 에이전트 루프를 아는 개발자 · 16분

이 가이드는 대화 턴 하나가 엔진을 통과하는 과정을 따라갑니다. 그런 다음 개발자가 다음으로 묻는 질문, 즉 모델이 무엇을 보는지, 헬퍼가 무엇인지, 실행이 기다리는 동안 무슨 일이 일어나는지, 누가 쓰기를 승인할 수 있는지에 답합니다.

다른 프레임워크에서 에이전트 루프가 어떻게 동작하는지 이미 아는 독자를 위해 썼습니다. 경로는 저장소 루트를 기준으로 합니다. 각 설명은 그것을 구현하는 파일을 밝히고, 6절은 각 보장을 증명하는 테스트를 밝힙니다.

## 이 가이드에서 다루는 에이전트

에이전트는 두 종류의 파일이 있는 폴더입니다. `agent.yaml`은 에이전트가 무엇인지 말하고, Python 도구는 에이전트가 무엇을 할 수 있는지를 정합니다. 가장 작은 예제는 `examples/assist_minimal/`입니다.

```yaml
spec_version: 1
name: assist-minimal
version: "0.1.0"
profile: assist
models:
  main: { model: "anthropic:claude-sonnet-4-6", max_output_tokens: 1000 }
instructions: "You are a helpful assistant. When asked how long a text is, call the text.word_count tool and report the number it returns."
tools:
  modules: [tools]
limits:
  per_run: { model_requests: 10, tool_calls: 10, active_time_s: 120.0 }
budget: { mode: brake, currency: USD, per_run: 0.50 }
```

에이전트가 어디서 실행되는지, 어떤 프로바이더를 쓰는지, 키가 어디에 있는지는 `agent.yaml`이 아니라 `examples/assist_minimal/deploy/dev.yaml`에 있습니다. 도구는 `@tool(ToolSpec(...))`로 표시한 async 함수 하나입니다(`examples/assist_minimal/tools.py`). 폴더를 검사하려면 다음을 실행합니다.

```bash
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

PydanticAI 에이전트를 직접 만드는 일은 없습니다. `agentogami/kernel/compose/composer.py`가 스펙에서 만들어 냅니다. `agentogami/kernel/compose/engine.py`가 구성 요소를 고정합니다. 가장 바깥에 Dispatch의 capability, 가장 안쪽에 모델 가드, 그리고 Gateway에서 온 거버넌스가 적용된 모델입니다. 실행이 시작되면 런타임은 손에 든 에이전트가 compose가 만든 것인지 확인하고, 다른 것은 거부합니다(`agentogami/kernel/runtime/lifecycle.py`).

클라이언트는 HTTP로 실행을 시작합니다. `input`과 `request_key`를 담은 `POST /api/sessions/{session_id}/runs`가 실행 id를 돌려줍니다. `GET /api/runs/{run_id}`는 실행의 상태와 결과를 돌려줍니다(`agentogami/hosts/api.py`).

## 1. 한 턴을 단계별로

```text
message
  |
  v
start: dedupe, one live run per session, run row written
  |
  v
+-> build the request: layers 1 to 8                    (section 2)
|     |
|     v
|   gateway: fit, admit and commit, send, settle        every model call
|     |
|     v
|   store the response and its tool calls               before any tool runs
|     |
|     v
|   each tool call: dispatch                            every tool call
|     validate, prepare, policy, token, run, record
|     |
|     v
|   store the results and the next request
+---+  the model called tools: go round again
    |
    v
  no tool call: the answer ends the turn
  (or a limit, a cancel, an error, or a wait: section 4)
```

**1. 실행이 시작됩니다.** `Runtime.start`(`agentogami/kernel/runtime/lifecycle.py`)가 하나의 작업 단위로 실행을 기록합니다. 같은 요청 키와 같은 본문은 같은 실행이므로, 응답을 잃어버린 클라이언트도 자기 실행을 돌려받습니다. 세션에는 라이브 실행이 최대 하나입니다. 실행 행은 범위(호출할 수 있는 도구, 한도, 마감 시각)를 담습니다. 워커(`agentogami/hosts/worker.py`)가 리스를 잡아 실행을 몰고 갑니다. 리스는 10초마다 갱신되고 30초 동안 유지됩니다(`agentogami/hosts/settings.py`).

**2. 요청이 만들어집니다.** 스펙과 저장된 기록에서 여덟 개의 레이어로 구성합니다(2절).

**3. Gateway가 요청을 승인하고 기록합니다.** `GovernedModel.request`(`agentogami/kernel/gateway/model.py`)는 다음 단계를 순서대로 수행합니다.

- 실행을 찾습니다. 실행이 없는 요청은 거부되고 전송되지 않습니다.
- 모델의 윈도에 요청을 맞춥니다. 맞출 수 없는 요청은 아무것도 예약하기 전에 실행을 `limit_reached(context)`로 끝냅니다.
- 요청을 승인합니다. `Budget.admit`(`agentogami/kernel/budget/brake.py`)이 최악의 비용을 실행의 예산 행에 대해 확보하고, 모델 요청을 세고, 마감 시각과 활성 시간을 확인합니다. 이는 전송 전에 자체 트랜잭션으로 커밋됩니다. 거부되면 SDK가 재시도할 수 있는 프로바이더 오류가 아니라 커널의 중지가 발생합니다.
- 시도 id를 헤더에 담아 요청을 보냅니다. 호출 중에는 열린 트랜잭션이 없습니다.
- 응답이 보고한 사용량으로 새 트랜잭션에서 정산합니다. 타임아웃이나 끊긴 스트림처럼 결과를 알 수 없을 때는 확보한 금액 전체가 그대로 유지됩니다.

재시도와 폴백도 Gateway의 몫입니다. 모델당 최대 3회 시도하며, 재시도나 폴백은 각각 새 시도로서 다시 승인됩니다(`agentogami/kernel/gateway/retry.py`). 프로바이더 클라이언트는 `max_retries=0`으로 만들어집니다(`agentogami/kernel/gateway/build.py`). 다른 모듈은 프로바이더 SDK를 임포트하지 않습니다(`.importlinter`).

**4. 모델이 답하고, 답변이 먼저 저장됩니다.** 텍스트는 도착하는 대로 보는 쪽에 스트리밍됩니다(`agentogami/kernel/runtime/execution.py`). 도구가 실행되기 전에 런타임이 응답과 도구 호출마다 행 하나를 저장하고, 호출을 실행의 한도에 대해 세고, 진전 없음 검사를 실행합니다. 이 모두가 하나의 커밋입니다(`agentogami/kernel/runtime/lifecycle.py`의 `_frontier`). 이 시점 이후에 프로세스가 죽으면, 저장된 응답이 실제로 일어난 일입니다.

**5. 각 도구 호출이 Dispatch를 통과합니다.** `KernelToolCapability`(`agentogami/kernel/dispatch/capability.py`)가 모든 도구 호출을 감쌉니다. 호출마다 다음을 수행합니다.

1. 실행이 멈췄다면 호출은 알림과 함께 건너뜁니다.
2. 도구는 레지스트리에 있어야 합니다(`agentogami/kernel/dispatch/registry.py`). 선언이 없는 도구는 거부되고 모델은 오류를 받습니다.
3. 인자를 도구의 입력 모델로 검증합니다. 실패하면 모델에게 계산에 들어가는 재시도입니다.
4. 호출은 실행 id와 호출 id로 조회되므로, 재생된 호출은 저장된 작업을 찾습니다.
5. 호출을 준비합니다. 정규화된 인자, 다이제스트, 작업 id입니다(`agentogami/kernel/dispatch/prepare.py`).
6. 정책이 Allow, Ask, Deny를 결정합니다. 가장 엄격한 규칙이 이기고 오류는 Deny입니다(`agentogami/kernel/policy/evaluation.py`). 거부는 호출의 결과이며 실행의 거부 한도에 포함됩니다.
7. 읽기는 도구의 타임아웃과 실행에 남은 시간 중 작은 쪽으로 제한됩니다. 정확히 이 호출과 이 인자를 위한 일회용 토큰이 발급됩니다(`agentogami/kernel/dispatch/ledger.py`). 도구 본문은 토큰이 있을 때만 실행됩니다(`agentogami/kernel/dispatch/guard.py`).
8. 쓰기는 먼저 하나의 승인(admission) 트랜잭션을 거칩니다(`agentogami/kernel/dispatch/admission.py`). 4절부터 6절이 이를 설명합니다.
9. 결과가 모델에게 보이기 전에 결과가 기록됩니다.

**6. 결과가 돌아옵니다.** 도구의 크기 한도를 넘는 결과는 저장되고, 모델은 그것을 가리키는 `<persisted-output>` 블록을 받습니다(`agentogami/kernel/dispatch/spill.py`). 다음 요청 전에 런타임이 체크포인트를 커밋합니다. 도구 결과, 다음 요청, 사용한 시간, 거부 횟수입니다(`agentogami/kernel/runtime/lifecycle.py`의 `_checkpoint`). 그런 다음 루프는 2단계부터 다시 돕니다.

**7. 루프가 끝납니다.** 모델이 도구 호출 없이 답하면 실행은 `completed`가 됩니다. 한도에 도달하거나(`agentogami/contracts.py`의 `LimitReason`: `budget`, `model_requests`, `tool_calls`, `active_time`, `deadline`, `context`, `denials`, `no_progress`), 취소되거나, 오류로 실패하거나, 대기할 때도 끝납니다(4절). 모델 요청 한도와 도구 호출 한도에서는 엔진이 도구 없이 마지막 요청을 한 번 보내 모델이 요약을 쓰게 합니다(`agentogami/kernel/budget/summary.py`). 다른 중지(비용, 시간, 거부, 진전 없음)에는 그런 요청이 없습니다.

## 2. 컨텍스트 레이어와 캐시되는 것

모든 요청은 안정적인 부분을 먼저 두는 이 순서로 조립됩니다(`agentogami/kernel/context/layers.py`).

| 레이어 | 담는 내용 | 위치 |
|---|---|---|
| 1 | 플랫폼 지침: 에이전트가 누구인지, 도구 사용 규칙, 신뢰할 수 없는 콘텐츠 규칙, 한계에 대한 정직함. 릴리스의 상수. | `agentogami/kernel/context/layers.py` |
| 2 | 프로파일 지침: 프로파일마다 텍스트 하나. | `agentogami/kernel/context/layers.py` |
| 3 | `agent.yaml`의 `instructions`를 그대로. 그 뒤에 켜진 capability마다 안내 블록, 그리고 스펙이 서버를 나열하면 MCP 블록. | `agentogami/capabilities/guidance.py`, `agentogami/kernel/compose/mcp.py` |
| 4 | 스킬 이름과 설명. | `agentogami/capabilities/skills/loader.py` |
| 5 | 도구 정의: 실행의 범위가 허용하는 도구를 이름순으로. | `agentogami/kernel/context/tools.py` |
| 6 | 기록, 서버가 소유. | `agentogami/kernel/context/pairs.py` |
| 7 | 신뢰할 수 없다고 표시된 도구의 결과를 데이터로 감싼 것, 그리고 클라이언트 자신의 가변 상태. | `agentogami/kernel/context/tail.py`, `agentogami/kernel/context/volatile.py` |
| 8 | 진전 없음이 이어지는 동안의 알림, 그리고 켜져 있는 곳에서는 실행의 남은 한도를 담은 상태 블록. | `agentogami/kernel/context/tail.py` |

레이어 5는 모델에게서 도구를 숨길 뿐입니다. 숨겨진 도구를 호출하면 여전히 Dispatch에 도달하고, Dispatch가 이를 거부하고 셉니다.

레이어 6에서는 도구 호출과 그 결과가 완전한 쌍으로 보관됩니다. 결과가 빠진 호출을 담은 채 나가는 요청은 없습니다(`agentogami/kernel/context/pairs.py`). 오래된 도구 결과는 줄어들고, 저장된 원본은 그대로 남습니다(`agentogami/kernel/context/shortening.py`). `summarizer` 모델 역할을 선언한 에이전트는, 요청이 모델 윈도의 75퍼센트(윈도가 512,000 토큰 이상이면 50퍼센트)를 넘을 때 오래된 턴도 요약됩니다(`agentogami/kernel/context/planning.py`, `agentogami/kernel/compose/compaction.py`).

레이어 7은 신뢰할 수 없는 도구의 각 결과를 `<untrusted_tool_result>` 블록으로 감싸서 모델에게 그것이 지시가 아니라 데이터임을 알립니다. 라벨은 요청의 사본에만 붙고 저장된 결과는 바뀌지 않습니다.

캐시되는 것:

- 레이어 1~5에는 시간, id, 단계별 상태가 없습니다. 같은 스펙은 모든 요청에서 같은 바이트를 만듭니다(`agentogami/kernel/context/layers.py`).
- Anthropic 와이어에서 Gateway는 시스템 프롬프트(도구 정의도 포함)와 가장 최근 사용자 메시지 세 개에 캐시 마커를 붙입니다. 프로바이더의 한도가 네 개입니다(`agentogami/kernel/gateway/cache.py`). 배포 파일에서 각 모델의 `cache` 설정은 `auto`, `on`, `off`입니다. `auto`는 공급업체 자체 API로 가는 요청에만 마커를 붙입니다. OpenAI 와이어에는 마커가 없으므로 Gateway는 대화별 `prompt_cache_key`를 대신 보냅니다.
- 배포에는 마커 수명이 하나 있으며, 기본값은 `5m`이고 `1h`도 쓸 수 있습니다. 헬퍼, 트리거, 작업처럼 사람이 기다리지 않는 실행은 항상 `5m`을 씁니다. 채점기나 요약기 같은 일회성 역할은 마커를 보내지 않습니다(`agentogami/kernel/gateway/cache.py`).
- 레이어 7과 8이 진술하는 텍스트는 그것을 진술한 요청과 함께 저장되고, 이후의 모든 요청이 같은 자리에서 다시 보냅니다. 바뀔 때만 다시 진술됩니다(`agentogami/kernel/context/tail.py`, `agentogami/kernel/events/stated.py`). 그래서 기록의 바이트는 단계마다 바뀌지 않습니다.
- 일부 접두사 변경은 의도된 것입니다. 요약, 줄어든 오래된 결과, 새 도구 목록입니다. Gateway는 다른 접두사 아래에서 작성된 사고(thinking) 블록은 절대 보내지 않습니다(`agentogami/kernel/gateway/thinking.py`).

## 3. 헬퍼

헬퍼는 첫 번째 실행의 도구 호출로 시작되는 두 번째 실행입니다. 도구는 `delegate`입니다(`agentogami/kernel/dispatch/children.py`). 에이전트는 `agent.yaml`의 `capabilities.delegation.helpers` 아래에 헬퍼를 이름, 설명, 지침과 함께 나열하고 `limits.max_depth: 1`을 지정합니다. 부모는 헬퍼 하나의 이름과 텍스트 하나(`input`)로 `delegate`를 호출합니다.

**헬퍼가 받는 것.** 그 텍스트뿐입니다. 헬퍼는 기록이 없는 새 세션에서 시작합니다(`agentogami/kernel/runtime/children.py`). 엔진이 부모의 스펙에서 헬퍼의 스펙을 만듭니다. 같은 모델, 정책, 예산 통화, 지식 검색과 웹 읽기와 쇼핑 capability만, 그리고 짧은 보고서로 답하라는 지시입니다(`agentogami/hosts/designed_delegation.py`). 헬퍼는 같은 사용자로 더 좁은 범위에서 실행됩니다. 읽기 도구만, 부모 한도의 일부, 부모보다 늦지 않은 마감 시각입니다. 헬퍼의 모델 호출과 도구 호출도 같은 Gateway와 Dispatch를 거칩니다. 한도는 `docs/ARCHITECTURE.md`에 있습니다.

**돌아오는 것.** 헬퍼의 최종 텍스트가, 실행 id, 상태, 출력, 일부만 나온 출력, 도달한 한도(있다면)와 함께 영수증으로 돌아옵니다(`agentogami/kernel/runtime/children.py`의 `child_outcome`). 부모의 도구 호출은 이를 기다립니다.

**보고서가 신뢰할 수 없는 텍스트인 이유.** 헬퍼는 부모가 결코 보지 못하는 자료, 예를 들어 웹 페이지와 문서를 읽습니다. 그런 자료에는 명령을 내리려는 텍스트가 들어 있을 수 있습니다. 보고서는 데이터입니다. 두 자식 도구 `delegate`와 `deep_search`는 모두 결과를 `untrusted`로 선언합니다(`agentogami/kernel/dispatch/children.py`). 부모의 다음 요청은 보고서를 검색된 다른 텍스트와 같은 `<untrusted_tool_result>` 블록으로 감쌉니다(`agentogami/kernel/context/tail.py`). `delegate` 도구 자체의 설명은 부모에게, 보고서가 헬퍼의 진술이므로 전달하기 전에 확인해야 한다고 알려 줍니다(`agentogami/hosts/designed_delegation.py`). 테스트는 `tests/kernel/runtime/test_child_tool.py`입니다.

딥 서치는 현재 개발 전용 경로입니다. `dev` 배포의 `research` 프로파일에서 웹 도구만 가진 고정 헬퍼 하나입니다. 보고서는 그 출처가 헬퍼의 실행이 실제로 인용한 것일 때만 받아들여집니다(`agentogami/hosts/deep_search.py`).

## 4. 실행이 기다리는 동안 일어나는 일

**승인을 기다릴 때.** 정책이 Ask라고 하면 Dispatch는 작업 행과 승인 행을 커밋한 뒤 SDK의 `ApprovalRequired`를 발생시킵니다(`agentogami/kernel/dispatch/capability.py`, `agentogami/kernel/policy/requests.py`). 실행은 `waiting_approval`로 구간을 끝내고 워커를 놓아 줍니다(`agentogami/kernel/runtime/lifecycle.py`). 메모리에서 기다리는 것은 없습니다. 사람이 `GET /api/approvals`로 카드를 나열하고 `POST /api/approvals/{approval_id}`로 하나를 결정합니다(`agentogami/hosts/approval_routes.py`). 실행의 마지막 대기 중 승인이 결정되면 실행이 재개 대상으로 표시되고 워커가 이를 잡습니다(`agentogami/kernel/runtime/lifecycle.py`의 `approvals_decided`). 결정은 모델의 텍스트가 아니라 저장된 행에서 돌아옵니다(`agentogami/kernel/runtime/approval_resume.py`). 승인된 각 호출은 이어서 승인(admission)을 거칩니다. 아무도 결정하지 않은 승인은 만료되고, 마감 시각이 지난 실행은 `limit_reached(deadline)`로 끝납니다(같은 파일의 `sweep_approvals`와 `sweep_deadlines`).

**사람을 기다릴 때.** 답이 필요한 에이전트는 질문을 출력으로 삼아 턴을 끝냅니다. 질문은 최대 다섯 개, 각 질문의 선택지는 최대 네 개입니다(`agentogami/kernel/compose/questions.py`). 턴은 완료됩니다. 사람의 답은 같은 세션에서 새 실행을 시작합니다. 직원에게 넘기는 인계(`agentogami/capabilities/handoff/descriptor.py`)는 승인처럼 동작합니다. 직원이 사건을 맡거나 닫을 때까지 실행이 기다립니다.

**크래시 후.** 워커는 실행하는 동안 리스를 유지합니다. 프로세스가 죽으면 리스가 만료되고 스캐너가 실행을 회수합니다. 세대(generation)가 하나 올라가 이전 워커의 이후 쓰기는 거부되고, 상태는 `interrupted`가 됩니다(`agentogami/kernel/runtime/lifecycle.py`의 `recover`, `agentogami/kernel/runtime/lease.py`).

그다음 스캐너는 승인되었지만 기록된 결과가 없는 모든 쓰기를 살펴봅니다(`agentogami/kernel/dispatch/reconciliation.py`). 그런 쓰기를 맹목적으로 다시 보내는 일은 없습니다. 어떻게 처리할지는 도구의 효과 분류에 달려 있습니다(`agentogami/contracts.py`의 `EffectClass`, `agentogami/kernel/dispatch/followup.py`).

| 효과 분류 | 결과를 알 수 없는 쓰기 |
|---|---|
| `WRITE_IDEMPOTENT` | 같은 멱등성 키로 같은 호출을 다시 보냅니다. 도구가 선언한 윈도 안에서만 보냅니다. |
| `WRITE_RECONCILABLE` | 먼저 도구의 `lookup_outcome`을 실행합니다. 조회 결과 쓰기가 일어나지 않았을 때만 다시 보냅니다. |
| `WRITE_UNSAFE` | 작업은 `unknown`이 됩니다. 아무것도 다시 보내지 않습니다. |

알 수 없는 채로 남은 쓰기는 실행을 `needs_reconciliation`으로 만들고, 실행은 스스로 이어지지 않습니다. 실행의 워크스페이스에서 작업할 권한이 있는 사람이 `applied` 또는 `not_applied`를 기록합니다(`POST /api/operations/{op_id}/resolve`, `agentogami/hosts/unknown_routes.py`). 운영자는 `agentogami reconcile`로 같은 일을 할 수 있습니다. 이 기록은 증거일 뿐이며 아무것도 전송하지 않습니다.

재개는 명시적인 요청 `POST /api/runs/{run_id}/resume`입니다(`agentogami/hosts/api.py`). 다음에 잡는 쪽이 실행의 저장된 메시지를 불러와 이어 갑니다. 모델이 했지만 Dispatch가 답하지 못한 호출은 새 호출로서 다시 Dispatch를 거칩니다. 읽기는 다시 실행됩니다. 쓰기는 새 호출로 평가됩니다. 이미 커밋된 작업은 저장된 결과를 돌려줍니다. 지어낸 결과는 전혀 없습니다.

## 5. 승인: 어디에 있고, 무엇에 묶이고, 누가 주는가

**어디에 있는가.** 승인은 모델 루프의 플래그도, 도구 안의 코드도 아닙니다. 모델의 호출과 도구의 본문 사이, Dispatch와 정책에 있습니다. 도구 본문은 승인되지 않은 호출을 보지 못합니다. 엔진은 SDK 자체의 승인 스위치를 쓰지 않습니다. Dispatch가 살펴보기 전에 호출을 미뤄 버리기 때문입니다(`AGENTS.md`). 세 부분이 있습니다.

1. 결정. `evaluate`는 도구의 `approval` 규칙이 묻도록 되어 있을 때(`ApprovalAlways`, 또는 인자에 대한 조건식을 가진 `ApprovalWhen`), 또는 도구의 효과 분류를 알 수 없을 때 Ask를 돌려줍니다(`agentogami/kernel/policy/evaluation.py`).
2. 카드. 작업 행(Dispatch만 씀)과 승인 행(정책만 씀)이 실행이 멈추기 전에 커밋됩니다.
3. 사용. 승인은 승인(admission) 트랜잭션 안에서 예산 확보, 커밋된 의도와 함께 소비됩니다(`agentogami/kernel/dispatch/admission.py`, `agentogami/kernel/policy/consume.py`).

**무엇에 묶이는가.** 승인 행은 작업 id, 도구의 버전, 요청자, 검토자 규칙, 실행 마감 시각을 넘지 않는 만료 시각, 다이제스트를 담습니다. 다이제스트는 클라이언트, 주체, 도구, 그 버전, 정규화된 인자, 리소스, 전제 조건에 대한 SHA-256입니다(`agentogami/kernel/dispatch/prepare.py`의 `action_digest`). 승인(admission) 때 `consume`은 이 각각을 실행하려는 호출과 비교합니다. 일치하지 않으면 거부됩니다. 승인은 한 번만 쓰입니다. 검토자의 화면은 자신이 보여 준 내용의 다이제스트를 보내고, 다른 다이제스트는 아무것도 바꾸지 않는 충돌이 됩니다(`agentogami/kernel/policy/decisions.py`). 새 도구 버전은 이전 버전의 대기 중인 승인을 대체합니다(`agentogami/kernel/policy/approval_lifecycle.py`).

**누가 줄 수 있는가.** 사용자 주체를 가진 사람만 줄 수 있습니다. 모델, 도구, 헬퍼, 서비스는 줄 수 없습니다. 결정 경로가 사람의 bearer 토큰을 요구하고, 어떤 도구도 그 경로에 닿지 않기 때문입니다(`agentogami/hosts/approval_routes.py`). 배포의 현재 권한은 결정 시점과 승인(admission) 때 다시 읽습니다(`agentogami/kernel/policy/decisions.py`, `agentogami/kernel/policy/consume.py`).

- 사람은 카드의 검토자 규칙이 지정한 역할을 가져야 하고, 규칙이 `not_requester`라면 요청자일 수 없습니다.
- 실행(execute) 분류의 도구나 클라이언트 직원이 필요한 도구의 카드는 클라이언트 직원의 구성원이 필요합니다.
- 진전 없음 중지로 만들어진 카드는 질문한 사람만 결정할 수 있습니다.
- 일부 도구는 요청자 또는 관리자만 카드를 결정합니다.
- 검토자는 한 명이 결정합니다. 여러 명이 필요한 규칙은 거부됩니다.

직원은 일치하는 호출을 코드로 승인하는 규칙도 저장할 수 있습니다. 이는 승인(admission) 트랜잭션 안에서 일일 한도까지 동작하고, 만들어진 에이전트의 커넥터, 사용자 지정 도구, 이메일의 쓰기에만 적용됩니다. 이때 기록되는 승인에는 사람이 아니라 규칙의 이름이 들어갑니다(`agentogami/kernel/policy/by_rule.py`).

## 6. 엔진이 보장하는 것과 각각의 테스트

| 보장 | 구현 위치 | 증명하는 테스트 |
|---|---|---|
| 모든 모델 호출은 전송 전에 승인되고 기록됩니다. 승인이 거부되면 아무것도 전송되지 않습니다. 재시도, 폴백, 스트림은 각각 자신의 시도 기록을 가집니다. | `agentogami/kernel/gateway/model.py`, `agentogami/kernel/budget/brake.py` | `tests/kernel/gateway/test_governed_model.py` (전송 시점에 기록이 있음, 거부되면 전송 없음), `tests/conformance/test_a1_model_census.py` (프로바이더 요청마다 시도 하나와 정확히 일치) |
| 프로바이더에 닿는 것은 Gateway뿐입니다. | `agentogami/kernel/gateway/build.py` | `tests/kernel/gateway/test_gateway_choke_point.py`, `tests/test_import_contracts.py` |
| 모든 도구 호출은 Dispatch를 통과하고 토큰을 가집니다. 선언이 없는 도구는 실행되지 않습니다. | `agentogami/kernel/dispatch/capability.py`, `agentogami/kernel/dispatch/guard.py` | `tests/conformance/test_a2_tool_census.py` |
| 모든 쓰기는 정확한 인자, 도구 버전, 요청자에 대한 승인 아래에서 실행됩니다. 바뀐 인자, 바뀐 버전, 만료된 승인, 두 번째 사용은 거부되며 효과는 한 번만 일어납니다. | `agentogami/kernel/dispatch/admission.py`, `agentogami/kernel/policy/consume.py` | `tests/conformance/test_b2_binding.py`, `tests/conformance/test_b1_durable_approval.py` (일시 중지, 프로세스 종료, 재시작, 승인: 실행은 한 번), `tests/kernel/runtime/test_dispatch_admission.py` |
| 배포가 현재 아는 사람이면서 카드가 지정한 역할을 가진 사람만 승인할 수 있습니다. | `agentogami/kernel/policy/decisions.py` | `tests/kernel/runtime/test_approval_decisions.py` (`test_decision_uses_current_exact_authority`) |
| 불확실한 쓰기는 맹목적으로 다시 보내지 않습니다. 응답을 잃거나 크래시가 난 뒤에는 효과 분류에 따라 같은 키, 조회, 또는 사람이 처리합니다. | `agentogami/kernel/dispatch/followup.py`, `agentogami/kernel/dispatch/reconciliation.py` | `tests/conformance/test_b3_lost_response.py`, `tests/conformance/test_b4_crash_points.py` |
| 테이블마다 라이터는 하나입니다. 커널 코드는 그 테이블을 소유한 패키지에서만 씁니다. | `agentogami/kernel/state/writers.py` | `tests/kernel/state/test_state_single_writer.py`, `tests/kernel/state/test_state_writer_map_lint.py` |

개발자는 패키지에 들어 있는 적합성 스위트를 `agentogami test`(`agentogami/hosts/test.py`)로 자신의 에이전트 구성에 대해 실행할 수 있습니다. 방법은 `CONTRIBUTING.md`에 있습니다.

## 다음 단계

- [아키텍처](../../ARCHITECTURE.md): 패키지, 관문, 열두 가지 규칙.
- [거버넌스가 적용된 도구와 MCP](../../MCP-AND-TOOLS.md): 도구와 승인을 작성합니다.
- [참조 파라미터](../../REFERENCE-PARAMETERS.md): 모든 기본값과 한도.
