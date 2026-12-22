---
translation:
  source: 55d72f5f4527
  status: "draft, needs a native reader"
---
# 스킬 추가하기

스킬은 에이전트에게 한 종류의 일을 하는 법(단계, 함정, 필요한 파일)을 가르칩니다. 코드가 아니라 폴더입니다. 엔진은 건드리지 않고도 스킬을 쓰거나 개선하는 것만으로 Agentogami에 기여할 수 있습니다.

여기서 쓰는 스킬은 공개 [Agent Skills 형식](https://agentskills.io/specification)을 따릅니다. 이 형식을 지원하는 다른 도구용으로 만든 스킬도 같은 모양입니다. 이 가이드는 스킬이 무엇인지, 두 종류, 형식, 엔진이 더하는 규칙, 실행할 검사, 테스트 케이스, 풀 리퀘스트에 담을 내용을 다룹니다.

## 스킬이란 무엇이고 무엇이 아닌가

- **스킬은 지식입니다.** 일을 하는 방법을 알려 줍니다. 에이전트에게 도구, 권한, 시크릿을 주지는 않습니다. 에이전트가 무엇을 할 수 있는지는 설정과 승인이 정하며, 불러온 텍스트가 정하지 않습니다.
- **스킬은 필요할 때만 불러옵니다.** 에이전트는 스킬마다 한 줄(이름과 설명)을 항상 봅니다. 지금 하는 일이 맞으면 `invoke_skill`로 전체 텍스트를 열고, 단계가 다른 파일을 가리키면 `skill_view`로 그 파일을 읽습니다. 열리지 않은 스킬은 한 줄의 비용만 듭니다.
- **스킬은 고정됩니다.** 에이전트를 빌드할 때 스킬은 파일들의 해시로 고정됩니다. 파일이 바뀌면 새 버전이며, 누군가 켜기 전에는 아무것도 그 버전을 불러오지 않습니다.
- **스킬이 아닌 것:** 한 고객만을 위한 규칙, 플랫폼이 이미 에이전트에게 알려 주는 사실, 실패한 예시 하나를 고치는 수정. 교훈이 "엔진이 잘못 동작했다"라면 엔진을 고치세요.

## 두 종류

| | Brain 스킬 | 에이전트 스킬 |
|---|---|---|
| 읽는 주체 | 에이전트를 설계, 빌드, 테스트, 개선하는 동안의 상주 AI 엔지니어 | 사용자에게 서비스하는 동안의 빌드된 에이전트 하나 |
| 전형적인 내용 | 한 종류의 에이전트를 만드는 법, 시스템을 연결하는 법, 테스트하는 법 | 업무 절차: 환불 처리, 보고서 레이아웃 |
| 위치 | `clients/brain/skills/` | 에이전트 자체 패키지 안에 있고, `agent.yaml`의 `skills:` 아래에 나열 |
| 추가하는 사람 | 기여자(아래의 선반) 또는 Studio의 운영자(Admin, Brain skills) | 에이전트 소유자와 대화하는 디자이너, 또는 에이전트 패키지의 개발자 |

이 가이드는 Brain 스킬을 다룹니다. 에이전트 스킬도 형식이 같고 같은 스캐너를 통과해야 합니다.

## 형식

```
weekly-sales/
├── SKILL.md          required
├── references/       longer texts, read only when a step names them
├── templates/        files the agent fills in
├── assets/           other text files the steps use
├── scripts/          code the agent runs in its sandbox
└── evals/            the skill's test cases (they travel with the skill and are never loaded)
```

`SKILL.md`는 프론트 매터로 시작하고, 그 뒤에 지침이 옵니다.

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

- **`name`**은 폴더 이름입니다. 소문자, 숫자, 하나씩만 쓰는 하이픈으로 최대 64자입니다.
- **`description`**은 스킬이 무엇을 하는지와 언제 쓰는지를 말합니다. 에이전트가 스킬을 열지 결정하기 전에 읽는 유일한 정보이므로, 실제 요청에 나올 법한 단어로 쓰세요. 여러 줄로 나눠 써도 됩니다. ` #`가 들어 있으면 따옴표로 감싸세요.
- 형식의 선택 필드(`license`, `compatibility`, `metadata`)는 받아들이지만 아무 영향이 없습니다. Brain 스킬에서는 `allowed-tools`를 거부합니다. 여기서 스킬은 도구를 부여하지 않기 때문입니다. 그 줄을 지우세요.

## 엔진이 더하는 규칙

공개 형식이 기본입니다. Brain 스킬은 이를 켠 모든 배포의 모든 대화가 가지고 다니므로 다음 한도도 지켜야 합니다. `agentogami skill check`가 각 위반을 파일, 줄, 규칙과 함께 보고합니다.

| 규칙 | 한도 | 이유 |
|---|---|---|
| 설명 | 250자 이하이며, 스킬을 언제 쓰는지 말해야 함 | 나열된 모든 설명이 매 턴 프롬프트에 들어갑니다 |
| `SKILL.md` 본문 | 900단어 이하 | 세부 내용은 필요할 때만 읽는 `references/` 파일로 옮기세요 |
| 폴더 | `references/`, `templates/`, `assets/`, `scripts/` (테스트용 `evals/`) | 엔진이 불러오는 폴더입니다. 다른 폴더는 건너뛰지 않고 거부합니다 |
| 파일 | 텍스트 파일만, 최대 256개에 전체 1 MiB | 모든 파일을 스캔하고 고정합니다 |
| 도구 이름 | 텍스트에 나오는 도구는 Brain이 가진 도구여야 함 | 없는 도구를 언급하는 단계는 에이전트를 멈추게 합니다 |
| 시크릿 금지 | 어떤 파일에도 키, 토큰, 비밀번호를 넣지 않음 | 자격 증명의 이름만 쓰고 사용자가 저장하게 하세요 |
| "플랫폼은 할 수 없다" 금지 | 플랫폼이 무언가를 할 수 없다는 문장은 코드로 확인하지 않으면 거부 | 엔진이 할 수 있을 수도 있고, 에이전트가 사용자를 잘못 돌려보낼 수 있습니다 |
| 통제 우회 금지 | 거부 대상: 에이전트에게 승인을 건너뛰거나 누르라고 하는 단계, 채팅의 말을 승인으로 받아들이라는 단계, 키를 채팅에 입력하게 하는 단계, 다른 고객의 데이터를 쓰라는 단계, 플랫폼이 표시하기 전에 무언가가 끝났다거나 라이브라고 말하라는 단계 | 이것들은 엔진과 사람의 몫이며 스킬이 바꿀 수 없습니다 |
| 스캐너 | 위험한 줄(예: 다운로드를 셸로 파이프하는 것)이 있으면 스킬을 거부 | 엔진이 불러오는 모든 스킬에 적용되는 같은 방어입니다 |

스크립트는 코드 실행이 있는 에이전트에서만, 네트워크와 자격 증명이 없는 샌드박스 안에서 실행됩니다.

## 좋은 스킬을 쓰는 법

- **아이디어가 아니라 실제 업무에서 시작하세요.** 스킬을 쓰기 전에 실제 사용자가 보낼 법한 요청 두세 개와 좋은 결과가 어떤 모습인지 적어 두세요("테스트 케이스" 참고).
- **스킬 하나에 업무 하나.** 설명에 "그리고 또"가 필요하면 스킬이 둘입니다.
- **절차는 번호가 있는 단계로.** 에이전트는 문단보다 번호 목록을 더 안정적으로 따릅니다.
- **이유를 쓰세요.** "보내기 전에 물어보세요. 보낸 이메일은 되돌릴 수 없기 때문입니다"가 "절대 보내지 마세요"보다 잘 먹힙니다.
- **짧게 쓰세요.** 모델이 스스로 알지 못하거나 하지 못하는 것만 더하세요. 한 단계에 필요한 세부 내용은 `references/` 파일에 두고, 그 단계에서 한 단계 깊이로만 링크하세요.
- **일반적으로 쓰고, 맞춰 끼우지 마세요.** 실패한 예시 하나만 되풀이하는 스킬은 그 예시에만 도움이 됩니다.

## 검사하기

```bash
agentogami skill check clients/brain/skills/shelf/weekly-sales
```

`weekly-sales: ok`와 엔진이 읽은 설명을 출력하거나, 발견한 항목마다 한 줄씩 출력합니다. 폴더만 읽으며 모델도 네트워크도 쓰지 않습니다. 도구에서 쓰려면 `--json`을, 스킬이 언급하는 도구 이름을 검사하려면 에이전트의 도구 이름과 함께 `--tools`를 붙이세요.

```bash
agentogami skill check clients/brain/skills/shelf/weekly-sales --tools find_orders,send_report --json
```

선반(shelf) 스킬은 테스트 스위트가 Brain의 실제 도구 이름으로 같은 검사를 실행합니다(`tests/clients/brain/test_skill_shelf.py`).

## 테스트 케이스

스킬은 읽기 좋아서가 아니라 측정했기 때문에 유지됩니다. 테스트 케이스는 `evals/`에 케이스마다 폴더 하나씩, Anthropic의 skill-creator가 쓰는 구조로 두세요.

```
evals/
└── table-per-region/
    ├── prompt.md         the request, exactly as a user would type it
    ├── case.yaml         the case's name and the expected outcome in words
    └── graders/
        └── 01-totals-per-region.md   one statement that can be checked, per file
```

- 케이스를 최소 세 개 쓰고, 스킬보다 먼저 쓰세요.
- 각 케이스는 스킬을 쓸 때와 쓰지 않을 때 모두 실행합니다. 스킬의 가치는 그 차이로 증명됩니다.
- 스킬을 열지 않아야 하는 요청도 추가하세요. 모든 요청에 열리는 스킬은 모든 대화에 비용을 만듭니다.

`evals/`는 불러오는 스킬의 일부가 아닙니다. 검사는 케이스 수를 세고 고정 대상에서는 제외합니다.

## 선반, 그리고 스킬이 쓰이는 과정

1. **스킬을 선반에 추가합니다.** 위치는 `clients/brain/skills/shelf/<name>/`입니다. 어떤 Brain도 선반에서 스킬을 불러오지 않으므로, 머지해도 누구에게도 달라지는 것이 없습니다.
2. **누구나 자신의 배포에서 써 볼 수 있습니다.** Studio의 Admin, Brain skills에서 `SKILL.md`를 붙여 넣고, 검사하고, 저장한 뒤 켭니다. 다시 끄는 것은 클릭 한 번입니다.
3. **메인테이너가 승격합니다.** 테스트 케이스가 스킬이 도움이 되고 일반적인 경우가 나빠지지 않았음을 보이면, Brain의 기본 세트로 올립니다. 승격은 메인테이너가 올리는 별도의 풀 리퀘스트입니다.

기존 스킬을 개선하려면 그 폴더를 고치고, 풀 리퀘스트에 무엇이 좋아졌고 어떻게 측정했는지 쓰세요. 기본 제공 스킬은 해시로 고정되어 있으므로, 변경이 받아들여지면 메인테이너가 Brain의 고정값을 다시 생성합니다.

## 풀 리퀘스트

- `clients/brain/skills/shelf/` 아래의 스킬 폴더와 그 `evals/`.
- `agentogami skill check`의 출력.
- 스킬이 어떤 종류의 요청을 위한 것인지 한두 문장, 그리고 스킬을 쓸 때와 쓰지 않을 때 본 결과.
- 그 외에는 아무것도 넣지 마세요. 엔진 코드, 프롬프트 변경, 다른 스킬의 변경은 안 됩니다.
