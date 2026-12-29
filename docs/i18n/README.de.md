<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="56">
  </picture>
</p>

<p align="center"><sub>Diese Übersetzung ist ein Entwurf; noch hat sie niemand mit Deutsch als Muttersprache geprüft. Maßgeblich ist das englische README.</sub></p>
<!-- translation: source=e161ae17e3d9, status="draft, needs a native reader" -->

<h3 align="center">Beschreiben Sie die Aufgabe. Agentogami baut, testet und betreibt den KI-Agenten für Ihr Unternehmen.</h3>

<p align="center">
  Eine KI namens Brain befragt Sie, baut den Agenten, testet ihn und stellt ihn live: als Chatseite, Website-Widget, API und MCP-Server.<br>
  Freigaben, Ausgabenlimits und Geheimnisse setzt die Engine durch; sie bleiben nicht dem Modell überlassen.
</p>

<p align="center">
  <a href="https://app.agentogami.com"><b>Agentogami Cloud ausprobieren</b></a> ·
  <a href="#schnellstart"><b>Selbst hosten mit Docker</b></a> ·
  <a href="https://agentogami.github.io/agentogami/"><b>Dokumentation (Englisch)</b></a>
</p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-4F46E5.svg" alt="Lizenz: Apache 2.0"></a>
  <a href="https://github.com/agentogami/agentogami/actions/workflows/ci.yml"><img src="https://github.com/agentogami/agentogami/actions/workflows/ci.yml/badge.svg" alt="CI-Status"></a>
  <a href="https://github.com/agentogami/agentogami/discussions"><img src="https://img.shields.io/badge/GitHub-Discussions-4F46E5.svg?logo=github" alt="GitHub Discussions"></a>
  <!-- Discord badge, once the server's invite link exists:
  <a href="DISCORD_INVITE_URL"><img src="https://img.shields.io/badge/chat-Discord-5865F2.svg?logo=discord&logoColor=white" alt="Discord"></a> -->
</p>

<p align="center"><sub>
  <a href="../../README.md">English</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.fr.md">Français</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.ar.md">العربية</a>&lrm; ·
  <a href="README.fa.md">فارسی</a>&lrm; ·
  <b>Deutsch</b>
</sub></p>

<p align="center">
  <a href="#ansehen">
    <img src="../assets/demo/readme-loop.webp" width="880"
         alt="Agentogami im echten Studio, Schritt für Schritt: die Modelle auf einem lokalen Server; die Aufgabe eines Fahrradladens in einfachen Worten; Brain stellt zwei Fragen; Freigeben und Bauen auf einer Karte; der Selbsttest, 9 von 9 Testfragen bestanden; der Mensch klickt auf Go live; die Chatseite antwortet einem Kunden.">
  </a>
  <br><sub>Von einer Aufgabe in einfachen Worten zur aktiven Chatseite: Brain baut und testet den Agenten, und Sie klicken auf Go live. Beispiel nach Drehbuch: echtes Studio, vorab geschriebene Modellantworten. <a href="#ansehen">Den ganzen Film ansehen (75 Sekunden).</a></sub>
</p>

## Schnellstart

Sie brauchen Docker und einen Modellschlüssel, zum Beispiel von [OpenRouter](https://openrouter.ai).

**1. Code holen**

```bash
git clone https://github.com/agentogami/agentogami.git && cd agentogami
```

**2. Starten**

```bash
docker compose up -d --wait
```

Das startet Studio, Brain, PostgreSQL und den Go-live-Dienst und kehrt zurück, sobald Studio antwortet. Es verwendet das fertige Image oder baut es aus Ihrer Kopie, wenn es sich nicht laden lässt. Code geändert? Führen Sie `docker compose up --build -d --wait` aus.

**3. Studio öffnen und Schlüssel hinzufügen**

Öffnen Sie <http://127.0.0.1:8080> und melden Sie sich mit dem Token `agm-local-dev-token` an. Öffnen Sie **Operator → Models and keys** und fügen Sie Ihren Modellschlüssel hinzu: Brain verwendet ihn sofort, ohne Neustart. Beschreiben Sie dann im Eingabefeld den gewünschten Agenten; den Rest übernimmt Brain. Wenn er gebaut ist, klicken Sie auf **Go live**, und Studio zeigt seine Chatseite, zum Beispiel <http://127.0.0.1:8100/chat>.

Port 8080 ist belegt? Setzen Sie `STUDIO_PORT=8090` in einer `.env`-Datei (kopieren Sie [`.env.example`](../../.env.example)) und öffnen Sie Port 8090. Bevor Sie den Server mit anderen teilen, setzen Sie dort auch Ihren eigenen `STUDIO_ACCESS_TOKEN`. Schlüssel, das Ausgabenlimit des ersten Tages und Go live erklärt [Self-hosting](../SELF-HOSTING.md#model-keys-and-the-first-days-budget); andere Modellkonfigurationen und die Entwicklungsumgebung stehen im [Quickstart](../QUICKSTART.md) (beide auf Englisch).

## Was Sie bekommen

| | | |
|---|---|---|
| **Brain baut für Sie**<br>Brain fragt nach Ihrem Unternehmen und schreibt dann den Agenten, sein Wissen und seine Testfragen. Änderungen verlangen Sie in einfachen Worten. | **Selbsttest vor dem Go live**<br>Brain prüft den Agenten mit seinen Testfragen und zeigt Ihnen den Bericht. Live geht er erst mit Ihrem Klick. | **Vier Wege zum aktiven Agenten**<br>Eine Chatseite zum Teilen, ein Widget für Ihre Website, eine API im OpenAI-Stil und ein MCP-Server für Claude, Cursor oder VS Code. |
| **Freigaben für Aktionen**<br>Eine Aktion, die etwas verändert, wartet, bis ein Mensch genau diese Argumente freigibt. Ein geändertes Argument braucht eine neue Freigabe. | **Ausgabenlimits**<br>Jeder Modellaufruf wird vor dem Senden gegen ein Budget geprüft. Jeder Agent hat ein Tageslimit und ein Limit pro Antwort. | **Wissen aus Ihrer Website und Ihren Dateien**<br>Webseiten und Dokumente (PDF, Word, Text) werden durchsuchbares Wissen, und Antworten nennen ihre Quellen. |
| **Skills im offenen Format**<br>Bringen Sie einem Agenten mit einem Textordner im Format Agent Skills eine Aufgabe bei. Ein Skill wird geprüft, über seinen Hash festgelegt und gewährt nie ein Werkzeug. | **Jeder Modellanbieter**<br>Anthropic, OpenAI, OpenRouter, Gemini oder ein lokales Modell über Ollama, vLLM oder LM Studio. Ein Gateway ist für Wiederholungen und Ausweichmodelle zuständig. | **Geheimnisse bleiben geheim**<br>Schlüssel werden verschlüsselt gespeichert. Prompts, Logs und Exporte enthalten nur einen Verweis auf einen Schlüssel, nie seinen Wert. |

## Ansehen

<p align="center">
  <a href="../assets/demo/demo-16x9.mp4">
    <img src="../assets/demo/poster-16x9.jpg" width="880"
         alt="Die 75-Sekunden-Demo im echten Agentogami Studio: Modelle einrichten, die Aufgabe eines Fahrradladens beschreiben, die Fragen von Brain beantworten, den Bau freigeben, den Selbsttest lesen und Brain dazu befragen, auf Go live klicken und sehen, wie die Chatseite einem Kunden antwortet.">
  </a>
  <br><sub><b>Der ganze Film, 75 Sekunden, ohne Ton.</b> Zum Abspielen klicken. Beispiel nach Drehbuch: echtes Studio, vorab geschriebene Modellantworten.</sub>
</p>

<table>
  <tr>
    <td width="50%"><img src="../assets/screenshots/studio-use-your-agent.png" alt="Studio: Chatseite, Website-Widget, API und MCP eines aktiven Agenten, jeweils mit Adresse und Limits"></td>
    <td width="50%"><img src="../assets/screenshots/public-chat.png" alt="Die öffentliche Chatseite eines aktiven Agenten beantwortet die Frage eines Kunden"></td>
  </tr>
  <tr>
    <td><sub><b>Den Agenten nutzen.</b> Alle Wege zu einem aktiven Agenten, mit Adresse und Limits, auf einer Seite.</sub></td>
    <td><sub><b>Die Chatseite.</b> Was Ihre Kunden sehen. Sie brauchen kein Konto.</sub></td>
  </tr>
</table>

## Der Vergleich

Jeder Ansatz passt zu einer anderen Aufgabe. Hier steht Agentogami.

| | Was Sie tun | Passt, wenn |
|---|---|---|
| **Selbst programmieren** (ein Agenten-Framework und eigener Code) | Sie schreiben Agentenschleife, Werkzeuge, Tests, Hosting und Schutzmechanismen selbst. | Sie volle Kontrolle wollen und das Entwicklungsteam dafür haben. Agentogami läuft auf [PydanticAI](https://ai.pydantic.dev/), und Sie können weiterhin [eigene Werkzeuge](../MCP-AND-TOOLS.md) in Python schreiben. |
| **Workflow-Werkzeuge** (wie n8n) | Sie zeichnen den Ablauf Knoten für Knoten und verbinden viele Apps. | Die Schritte vorher feststehen und Daten zwischen Systemen bewegt werden sollen. |
| **App-Baukästen** (wie Dify) | Sie stellen Prompts, Wissen und Abläufe in einem visuellen Editor zusammen, testen und veröffentlichen. | Sie jeden Teil der App selbst gestalten wollen. |
| **Agentogami** | Sie beschreiben die Aufgabe im Gespräch. Brain baut und testet den Agenten, und die Engine setzt Freigaben, Ausgabenlimits und Geheimnisse durch. | Sie einen funktionierenden, kontrollierten Agenten für eine Aufgabe im Unternehmen wollen, ohne ihn selbst zu entwerfen. |

## So funktioniert es

```mermaid
flowchart LR
    you(["Sie"]) --> brain["Brain<br/>befragt Sie"]
    brain --> build["Bauen"]
    build --> test["Selbsttest"]
    test --> live["Go live<br/>(Ihr Klick)"]
    live --> chat["Chatseite"]
    live --> widget["Website-Widget"]
    live --> api["API im OpenAI-Stil"]
    live --> mcp["MCP"]

    subgraph kernel["Kontrollierte Engine"]
        direction LR
        gw["Gateway<br/>Modelle, Budgets, Wiederholungen"]
        dp["Dispatch<br/>Werkzeuge, Rechte, Freigaben"]
        db[("PostgreSQL<br/>ein Schreiber pro Tabelle")]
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

Jeder Modellaufruf geht durch ein Gateway und jeder Werkzeugaufruf durch Dispatch, das Rechte, Budgets und Freigaben prüft und den Aufruf aufzeichnet. Brain kann einen Agenten bauen, aber seine eigene Arbeit nicht freigeben. Mehr dazu in [How an agent works](../HOW-AN-AGENT-WORKS.md) und [Architecture](../ARCHITECTURE.md).

## Den Agenten aus Code nutzen

Ein aktiver Agent spricht das Chat-Format von OpenAI, daher funktioniert jeder OpenAI-Client:

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://<your-host>/agents/<agent-slug>/v1", api_key=os.environ["AGENTOGAMI_API_KEY"])
reply = client.chat.completions.create(model="agent", messages=[{"role": "user", "content": "Where is my order 4417?"}])
print(reply.choices[0].message.content)
```

Studio zeigt die genaue Adresse und erstellt den Schlüssel. Widget, MCP, Limits und Fehler beschreibt [Use your agent](../USE-YOUR-AGENT.md).

## Betriebsarten

- **Agentogami Cloud.** Der gehostete Dienst unter [app.agentogami.com](https://app.agentogami.com). Nichts zu installieren.
- **Selbst hosten mit Docker Compose.** Studio, Brain und PostgreSQL auf Ihrem Rechner oder Server, wie im [Schnellstart](#schnellstart). Produktionseinstellungen und Teamanmeldung stehen in [Self-hosting](../SELF-HOSTING.md).
- **Ein Agent, ein Container.** Verpacken Sie einen gebauten Agenten mit Chatseite, API und MCP-Server als [einzelnen Container](../SELF-HOSTING.md#2-packaging-a-built-agent-as-a-single-container-appliance).
- **Aus Code.** [Your first agent](../FIRST-AGENT.md) baut einen Agenten in fünf Schritten auf der Kommandozeile, und [`examples/`](../../examples) enthält fünf kleine Agenten zum Lesen und Ausführen.

## Dokumentation

Alle Anleitungen stehen auf der [Dokumentationswebsite](https://agentogami.github.io/agentogami/), auf Englisch und in sieben weiteren Sprachen, aber noch nicht auf Deutsch. Die englischen Seiten liegen auch in [`docs/`](../README.md).

| Einstieg | Betreiben | Erweitern | Verstehen |
|---|---|---|---|
| [Quickstart](../QUICKSTART.md) | [Self-hosting](../SELF-HOSTING.md) | [Tools and MCP](../MCP-AND-TOOLS.md) | [How an agent works](../HOW-AN-AGENT-WORKS.md) |
| [Your first agent](../FIRST-AGENT.md) | [Model providers](../PROVIDERS.md) | [Adding a connection](../ADDING-A-CONNECTION.md) | [Architecture](../ARCHITECTURE.md) |
| [Use your agent](../USE-YOUR-AGENT.md) | | [Adding a skill](../ADDING-A-SKILL.md) | [Reference parameters](../REFERENCE-PARAMETERS.md) |

## Community

- **[GitHub Discussions](https://github.com/agentogami/agentogami/discussions)**: Fragen in [Q&A](https://github.com/agentogami/agentogami/discussions/categories/q-a), Vorschläge in [Ideas](https://github.com/agentogami/agentogami/discussions/categories/ideas) und Ihr eigener Agent in [Show and tell](https://github.com/agentogami/agentogami/discussions/categories/show-and-tell).
<!-- Discord: add a line here (a link to the server and what it is for) once the server's invite link exists. -->
- **[Issues](https://github.com/agentogami/agentogami/issues)**: ein Fehler, den Sie reproduzieren können, mit den Schritten dazu.
- **Sicherheit**: Melden Sie eine Schwachstelle vertraulich, nie in einem öffentlichen Issue. Siehe [SECURITY.md](../../SECURITY.md).

Wie Sie eine gute Frage stellen und Ihre Arbeit teilen, steht in [COMMUNITY.md](../../COMMUNITY.md). Für alle Beteiligten gilt der [Verhaltenskodex](../../CODE_OF_CONDUCT.md).

## Mitwirken

Beiträge sind willkommen, und die meisten erfordern keine Kenntnis der Engine:

- **Ein erster Beitrag.** Wählen Sie ein [good first issue](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22) und schreiben Sie in einem Kommentar, dass Sie daran arbeiten.
- **Ein Skill.** Ein Textordner, der einem Agenten eine Aufgabe beibringt. Siehe [Adding a skill](../ADDING-A-SKILL.md).
- **Eine Verbindung.** Eine kleine YAML-Datei, die Brain ein externes System beibringt. Siehe [Adding a connection](../ADDING-A-CONNECTION.md).
- **Eine Übersetzung.** Issues mit dem Label [`i18n`](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3Ai18n).

[CONTRIBUTING.md](../../CONTRIBUTING.md) führt in fünf Schritten vom Klon zum Pull Request, und [AGENTS.md](../../AGENTS.md) enthält die Regeln, denen jede Änderung folgt.

## Lizenz

[Apache License 2.0](../../LICENSE). Siehe auch [NOTICE](../../NOTICE) und [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md).
"Agentogami" und die Origami-Zeichen von Agentogami sind Marken von Alex Mofidi und werden nicht unter der Apache-2.0-Lizenz eingeräumt.
