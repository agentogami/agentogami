<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="54">
  </picture>
</p>

<p align="center">
  <strong>Falten Sie eine Idee zu einem strikt kontrollierten KI-Agenten.</strong><br>
  Ein integrierter KI-Ingenieur (<em>The Brain</em>) entwirft, testet und veröffentlicht Ihren Agenten im Dialog — auf einem deterministischen Kernel, der jeden Modellaufruf, jedes Tool, jedes Secret und jede menschliche Freigabe architektonisch absichert.
</p>

<p align="center">
  <a href="../../README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.es.md">Español</a> ·
  <strong>Deutsch</strong> ·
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

## Warum Agentogami?

1. **Dialogbasiertes Engineering statt fragiler Node-Graphen:** Beschreiben Sie Ihren Anwendungsfall in **Studio**; **The Brain** stellt Rückfragen, schreibt typisierte Python-Tools, führt Selbsttests aus und erzeugt eine saubere `agent.yaml`.
2. **Qualitäts-Gate vor dem Go-Live:** Automatisierte Evaluierungen gegen Ihre eigenen Testfälle und Sicherheitsregeln vor jeder Veröffentlichung.
3. **SHA-256-gebundene menschliche Freigaben:** Schreibende Aktionen erfordern eine echte menschliche HTTP-Bestätigung für exakt den angezeigten Inhaltshash. Weder Modelle noch MCP-Clients können sich selbst freigeben.
4. **Zentrales Gateway & Dispatch:** Vorab-Budgetprüfung, keine versteckten SDK-Retries (`max_retries=0`), deterministische Fallbacks und Vault-Referenzen (`{secret: name}`) statt Klartext-Schlüsseln.
5. **Sofort einsatzbereite Kanäle:** OpenAI-kompatible `/v1`-API, **Streamable HTTP `/mcp`** (für Claude Code, Claude Desktop & Cursor), Web-Chat, Website-Widget und Einzelcontainer-Appliance.

---

## 2-Minuten-Schnellstart (Docker Compose)

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

- **1-Key-Modus (OpenRouter):** `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` und `OPENROUTER_API_KEY=sk-or-...` in `.env` setzen.
- **Direkter Modus:** `AGENTOGAMI_ENV=prod` belassen und `ANTHROPIC_API_KEY=sk-ant-...` eintragen.

```bash
docker compose up --build -d
```

Öffnen Sie **http://127.0.0.1:8080** und melden Sie sich mit `STUDIO_ACCESS_TOKEN` (Standard: `agm-local-dev-token`) an.

## Dokumentation

- [Schnellstart & Offline-Testsuite (25.700+ Tests)](../QUICKSTART.md)
- [Modellanbieter & Lokales Ollama](../PROVIDERS.md)
- [Kontrollierte Tools & MCP-Integration](../MCP-AND-TOOLS.md)
- [Self-Hosting & Einzelcontainer-Appliance](../SELF-HOSTING.md)
- [Architektur & 12 Sicherheitsinvarianten](../ARCHITECTURE.md)

## Lizenz

Veröffentlicht unter der [Apache License 2.0](../../LICENSE). Beiträge für Konnektoren, Beispiele und deutsche Studio-Übersetzungen sind herzlich willkommen!
