<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="54">
  </picture>
</p>

<p align="center">
  <strong>Pliega una idea en un agente de IA gobernado.</strong><br>
  Un ingeniero de IA residente (<em>The Brain</em>) diseña, prueba y despliega tu agente conversando contigo — sobre un kernel determinista donde cada llamada a modelos, herramientas, secretos y aprobaciones humanas está gobernada por arquitectura.
</p>

<p align="center">
  <a href="../../README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.ko.md">한국어</a> ·
  <strong>Español</strong> ·
  <a href="README.de.md">Deutsch</a> ·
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

## ¿Por qué Agentogami?

1. **Construcción conversacional, sin grafos frágiles de nodos:** Describe tu proceso en **Studio** y sube tus documentos; **The Brain** te entrevista, escribe herramientas tipadas en Python, ejecuta autopruebas y genera `agent.yaml`.
2. **Evaluación automática antes de salir a producción:** Casos de prueba propios y verificaciones de seguridad deben aprobar antes de publicar el agente.
3. **Aprobaciones humanas vinculadas por hash SHA-256:** Toda escritura externa requiere confirmación HTTP humana atada al hash SHA-256 exacto de los argumentos mostrados. Ningún LLM ni cliente MCP puede autoaprobarse.
4. **Puerta única de Modelos (Gateway) y Herramientas (Dispatch):** Presupuestos admitidos antes de cada llamada, `max_retries=0` en los SDKs, y secretos manejados exclusivamente como referencias `{secret: name}`.
5. **Canales listos para producción:** API compatible con OpenAI (`/v1`), servidor **MCP Streamable HTTP (`/mcp`)** para Claude Code / Claude Desktop / Cursor, chat web, widget integrable y contenedor autónomo.

---

## Inicio Rápido en 2 Minutos (Docker Compose)

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

- **Modo de 1 sola clave (OpenRouter):** Configura `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` y `OPENROUTER_API_KEY=sk-or-...` en `.env`.
- **Modo directo:** Mantén `AGENTOGAMI_ENV=prod` y define `ANTHROPIC_API_KEY=sk-ant-...`.

```bash
docker compose up --build -d
```

Abre **http://127.0.0.1:8080** e inicia sesión con `STUDIO_ACCESS_TOKEN` (`agm-local-dev-token` por defecto).

## Documentación

- [Guía de Inicio Rápido y Suite Offline (25.700+ pruebas)](../QUICKSTART.md)
- [Proveedores de Modelos y Ollama Local](../PROVIDERS.md)
- [Herramientas Gobernadas e Integración MCP](../MCP-AND-TOOLS.md)
- [Autoalojamiento y Contenedor Único](../SELF-HOSTING.md)
- [Arquitectura y 12 Invariantes de Seguridad](../ARCHITECTURE.md)

## Licencia

Distribuido bajo [Apache License 2.0](../../LICENSE). ¡Las contribuciones de conectores, ejemplos y traducción de Studio al español son bienvenidas!
