<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="56">
  </picture>
</p>

<!-- translation: source=535f325174c3, status="draft, needs a native reader" -->
<p align="center"><sub>이 번역은 초안입니다. 아직 원어민이 검토하지 않았습니다. 기준은 영어 README입니다.</sub></p>

<h3 align="center">에이전트를 설명하면 Agentogami가 비즈니스용 AI 에이전트를 만들고, 테스트하고, 실행합니다.</h3>

<p align="center">
  Brain이라는 AI가 대화로 요구 사항을 묻고, 에이전트를 만들고, 테스트한 뒤 채팅 페이지, 웹사이트 위젯, API, MCP 서버로 라이브에 올립니다.<br>
  승인, 지출 한도, 비밀 값은 모델이 아니라 엔진이 강제합니다.
</p>

<p align="center">
  <a href="https://app.agentogami.com"><b>Agentogami Cloud 써 보기</b></a> ·
  <a href="#빠른-시작"><b>Docker로 셀프 호스팅</b></a> ·
  <a href="https://agentogami.github.io/agentogami/ko/"><b>문서</b></a>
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
  <b>한국어</b> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.fr.md">Français</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.ar.md">العربية</a>&lrm; ·
  <a href="README.fa.md">فارسی</a>&lrm; ·
  <a href="README.de.md">Deutsch</a>
</sub></p>

<p align="center">
  <img src="../assets/screenshots/studio-designer.png" alt="Studio: Brain이 꽃집의 도움 에이전트를 만들었고, 테스트 질문 17개 중 16개를 통과해 라이브로 전환할 준비가 된 화면" width="100%">
  <br><sub>왼쪽에서 Brain과 대화합니다. Brain은 에이전트를 만들고 자체 테스트를 실행한 뒤 보고서를 오른쪽에 보여 줍니다. 언제 라이브로 전환할지는 여러분이 정합니다.</sub>
</p>

## 빠른 시작

Docker와 모델 키 하나가 필요합니다. 예를 들어 [OpenRouter](https://openrouter.ai)에서 받을 수 있습니다.

**1. 코드 받기**

```bash
git clone https://github.com/agentogami/agentogami.git && cd agentogami
```

**2. 실행하기**

```bash
docker compose up -d --wait
```

Studio, Brain, PostgreSQL, 라이브 전환 서비스를 시작하고, Studio가 응답하면 명령이 끝납니다. 미리 만들어진 이미지를 쓰며, 내려받을 수 없으면 내 사본에서 빌드합니다. 코드를 바꾸었나요? `docker compose up --build -d --wait`를 실행하세요.

**3. Studio를 열고 키 추가하기**

<http://127.0.0.1:8080>을 열고 토큰 `agm-local-dev-token`으로 로그인하세요. **운영자 영역 → 모델 및 키**를 열고 모델 키를 추가하세요. Brain은 재시작 없이 바로 이 키를 사용합니다. 그다음 상자에 만들고 싶은 에이전트를 설명하면, 나머지는 Brain이 맡습니다. 에이전트가 빌드되면 **라이브로 전환**(Go live)을 누르세요. Studio가 채팅 페이지 주소를 보여 주며, 예를 들어 <http://127.0.0.1:8100/chat>입니다.

8080 포트가 사용 중인가요? `.env` 파일(예제인 [`.env.example`](../../.env.example)을 복사해서 만드세요)에 `STUDIO_PORT=8090`을 설정하고 8090 포트를 여세요. 서버를 다른 사람과 함께 쓰기 전에는 같은 파일에 내 `STUDIO_ACCESS_TOKEN`도 설정하세요. 키, 첫날 지출 한도, 라이브 전환은 [셀프 호스팅](https://agentogami.github.io/agentogami/ko/self-hosting/#모델-키와-첫날-예산)에서 설명합니다. 다른 모델 설정과 개발자 작업 공간은 [빠른 시작 가이드](https://agentogami.github.io/agentogami/ko/quickstart/)에 있습니다.

## 제공하는 기능

| | | |
|---|---|---|
| **여러분을 위해 만드는 Brain**<br>비즈니스에 대해 묻고, 에이전트와 그 지식, 테스트 질문을 씁니다. 바꾸고 싶은 점은 쉬운 말로 요청하세요. | **라이브 전환 전 자체 테스트**<br>Brain이 에이전트를 테스트 질문으로 실행하고 보고서를 보여 줍니다. 라이브로 전환하는 것은 여러분의 클릭입니다. | **라이브 에이전트에 닿는 네 가지 방법**<br>공유할 수 있는 채팅 페이지, 내 웹사이트용 위젯, OpenAI 형식 API, Claude·Cursor·VS Code용 MCP 서버. |
| **행동에 대한 승인**<br>무언가를 바꾸는 행동은 사람이 정확한 인자를 승인할 때까지 기다립니다. 인자가 바뀌면 새로운 승인이 필요합니다. | **지출 한도**<br>모든 모델 호출은 보내기 전에 예산과 대조합니다. 에이전트마다 하루 한도와 답변 한 번당 한도가 있습니다. | **내 웹사이트와 파일의 지식**<br>웹페이지와 문서(PDF, Word, 텍스트)가 검색 가능한 지식이 되며, 답변은 출처를 인용합니다. |
| **열린 형식의 스킬**<br>Agent Skills 형식의 텍스트 폴더로 에이전트에게 일을 가르칩니다. 스킬은 해시로 검사되고 고정되며, 도구를 주지는 않습니다. | **모든 모델 프로바이더**<br>Anthropic, OpenAI, OpenRouter, Gemini, 또는 Ollama, vLLM, LM Studio를 통한 로컬 모델. 게이트웨이 하나가 재시도와 폴백을 맡습니다. | **비밀 값은 비밀로**<br>키는 암호화되어 저장됩니다. 프롬프트, 로그, 내보내기에는 키의 참조만 들어가며 값은 들어가지 않습니다. |

## 직접 보기

<table>
  <tr>
    <td width="50%"><img src="../assets/screenshots/studio-use-your-agent.png" alt="Studio: 라이브 에이전트의 채팅 페이지, 웹사이트 위젯, API, MCP가 각각의 주소와 한도와 함께 보이는 화면"></td>
    <td width="50%"><img src="../assets/screenshots/public-chat.png" alt="라이브 에이전트의 공개 채팅 페이지가 고객의 질문에 답변하는 화면"></td>
  </tr>
  <tr>
    <td><sub><b>에이전트 사용하기.</b> 라이브 에이전트에 닿는 모든 방법을 주소와 한도와 함께 한 페이지에서 보여 줍니다.</sub></td>
    <td><sub><b>채팅 페이지.</b> 고객이 보는 화면입니다. 계정이 필요 없습니다.</sub></td>
  </tr>
</table>

## 다른 방식과 비교

각 방식은 다른 일에 맞습니다. 여기서 Agentogami의 위치는 다음과 같습니다.

| | 하는 일 | 맞는 경우 |
|---|---|---|
| **직접 만들기** (에이전트 프레임워크와 직접 짠 코드) | 에이전트 루프, 도구, 테스트, 호스팅, 가드레일을 모두 직접 작성합니다. | 완전한 통제가 필요하고 이를 맡을 엔지니어가 있습니다. Agentogami는 [PydanticAI](https://ai.pydantic.dev/) 위에서 동작하며, Python으로 [도구를 직접 작성](https://agentogami.github.io/agentogami/ko/mcp-and-tools/)할 수도 있습니다. |
| **워크플로 도구** (n8n 방식) | 캔버스에서 노드를 하나씩 이어 프로세스를 그리고, 많은 앱을 연결합니다. | 단계를 미리 알고 있고, 일은 시스템 사이에서 데이터를 옮기는 것입니다. |
| **앱 빌더** (Dify 방식) | 시각적 빌더에서 프롬프트, 지식, 흐름을 조립한 뒤 테스트하고 공개합니다. | 앱의 모든 부분을 직접 다듬고 싶습니다. |
| **Agentogami** | 대화로 일을 설명합니다. Brain이 에이전트를 만들고 테스트하며, 엔진이 승인, 지출 한도, 비밀 값을 강제합니다. | 직접 설계하지 않고도 한 가지 비즈니스 일을 맡을, 관리되는 작동 에이전트가 필요합니다. |

## 작동 방식

```mermaid
flowchart LR
    you(["나"]) --> brain["Brain<br/>요구 사항을 묻습니다"]
    brain --> build["빌드"]
    build --> test["자체 테스트"]
    test --> live["라이브로 전환<br/>(내 클릭)"]
    live --> chat["채팅 페이지"]
    live --> widget["웹사이트 위젯"]
    live --> api["OpenAI 형식 API"]
    live --> mcp["MCP"]

    subgraph kernel["관리되는 엔진"]
        direction LR
        gw["Gateway<br/>모델, 예산, 재시도"]
        dp["Dispatch<br/>도구, 권한, 승인"]
        db[("PostgreSQL<br/>테이블마다 쓰는 주체 하나")]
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

모든 모델 호출은 게이트웨이 하나를 거치고, 모든 도구 호출은 Dispatch를 거칩니다. Dispatch는 권한, 예산, 승인을 확인하고 호출을 기록합니다. Brain은 에이전트를 만들 수 있지만 자기 작업을 스스로 승인할 수는 없습니다. 자세한 내용은 [에이전트는 여기서 어떻게 동작하나](https://agentogami.github.io/agentogami/ko/how-an-agent-works/)와 [아키텍처](https://agentogami.github.io/agentogami/ko/architecture/)에 있습니다.

## 코드에서 라이브 에이전트 사용하기

라이브 에이전트는 OpenAI 채팅 형식을 씁니다. 그래서 어떤 OpenAI 클라이언트로도 호출할 수 있습니다.

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://<your-host>/agents/<agent-slug>/v1", api_key=os.environ["AGENTOGAMI_API_KEY"])
reply = client.chat.completions.create(model="agent", messages=[{"role": "user", "content": "Where is my order 4417?"}])
print(reply.choices[0].message.content)
```

정확한 주소와 키는 Studio가 보여 주고 만들어 줍니다. 위젯, MCP, 한도, 오류는 [에이전트 사용하기](https://agentogami.github.io/agentogami/ko/use-your-agent/)에 있습니다.

## 실행하는 방법

- **Agentogami Cloud.** [app.agentogami.com](https://app.agentogami.com)에서 제공하는 호스팅 서비스입니다. 설치할 것이 없습니다.
- **Docker Compose로 셀프 호스팅.** [빠른 시작](#빠른-시작)처럼 내 컴퓨터나 서버에서 Studio, Brain, PostgreSQL을 실행합니다. 운영 환경 설정과 팀 로그인은 [셀프 호스팅](https://agentogami.github.io/agentogami/ko/self-hosting/)에 있습니다.
- **에이전트 하나, 컨테이너 하나.** 빌드된 에이전트를 채팅 페이지, API, MCP 서버와 함께 [컨테이너 하나짜리 패키지](https://agentogami.github.io/agentogami/ko/self-hosting/#2-빌드된-에이전트를-컨테이너-하나짜리-어플라이언스로-묶기)로 묶습니다.
- **코드로.** [첫 번째 에이전트](https://agentogami.github.io/agentogami/ko/first-agent/)는 명령줄에서 다섯 단계로 에이전트를 하나 만듭니다. [`examples/`](../../examples)에는 읽고 실행해 볼 작은 에이전트가 다섯 개 있습니다.

## 문서

[문서 웹사이트](https://agentogami.github.io/agentogami/)에 모든 가이드가 있습니다. 같은 페이지가 [`docs/`](../README.md)에도 있습니다.

| 시작하기 | 운영하기 | 확장하기 | 이해하기 |
|---|---|---|---|
| [빠른 시작](https://agentogami.github.io/agentogami/ko/quickstart/) | [셀프 호스팅](https://agentogami.github.io/agentogami/ko/self-hosting/) | [도구와 MCP](https://agentogami.github.io/agentogami/ko/mcp-and-tools/) | [에이전트는 여기서 어떻게 동작하나](https://agentogami.github.io/agentogami/ko/how-an-agent-works/) |
| [첫 번째 에이전트](https://agentogami.github.io/agentogami/ko/first-agent/) | [모델 프로바이더](https://agentogami.github.io/agentogami/ko/providers/) | [연결 추가하기](https://agentogami.github.io/agentogami/ko/adding-a-connection/) | [아키텍처](https://agentogami.github.io/agentogami/ko/architecture/) |
| [에이전트 사용하기](https://agentogami.github.io/agentogami/ko/use-your-agent/) | | [스킬 추가하기](https://agentogami.github.io/agentogami/ko/adding-a-skill/) | [참조 파라미터](../REFERENCE-PARAMETERS.md)(영어 원문) |

## 커뮤니티

- **[GitHub Discussions](https://github.com/agentogami/agentogami/discussions)**: [질문과 답변](https://github.com/agentogami/agentogami/discussions/categories/q-a)에 질문하고, [아이디어](https://github.com/agentogami/agentogami/discussions/categories/ideas)에 제안하며, [자랑하기](https://github.com/agentogami/agentogami/discussions/categories/show-and-tell)에서 만든 에이전트를 공유하세요.
<!-- Discord: add a line here (a link to the server and what it is for) once the server's invite link exists. -->
- **[이슈](https://github.com/agentogami/agentogami/issues)**: 재현할 수 있는 버그를 단계와 함께 적어 주세요.
- **보안**: 취약점은 공개 이슈에 올리지 말고 비공개로 알려 주세요. [SECURITY.md](../../SECURITY.md)를 보세요.

좋은 질문을 하는 방법과 작업을 공유하는 방법은 [COMMUNITY.md](../../COMMUNITY.md)에 있습니다. 모든 참여자는 [행동 강령](../../CODE_OF_CONDUCT.md)을 따릅니다.

## 기여하기

기여를 환영합니다. 대부분은 엔진을 알 필요가 없습니다.

- **첫 기여.** [좋은 첫 이슈](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22)를 고르고 댓글로 맡겠다고 알려 주세요.
- **스킬.** 에이전트에게 한 가지 일을 가르치는 텍스트 폴더입니다. [스킬 추가하기](https://agentogami.github.io/agentogami/ko/adding-a-skill/)를 보세요.
- **연결.** Brain에게 외부 시스템을 가르치는 작은 YAML 파일 하나입니다. [연결 추가하기](https://agentogami.github.io/agentogami/ko/adding-a-connection/)를 보세요.
- **번역.** [`i18n`](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3Ai18n) 라벨이 붙은 이슈를 보세요.

[CONTRIBUTING.md](../../CONTRIBUTING.md)는 클론에서 풀 리퀘스트까지 다섯 단계로 안내하며, [AGENTS.md](../../AGENTS.md)에는 모든 변경이 따르는 규칙이 있습니다.

## 라이선스

[Apache License 2.0](../../LICENSE). [NOTICE](../../NOTICE)와 [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md)도 보세요.
"Agentogami"와 Agentogami 종이접기 마크는 Alex Mofidi의 상표이며, Apache-2.0 라이선스로 허락되지 않습니다.
