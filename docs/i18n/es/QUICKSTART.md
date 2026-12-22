---
translation:
  source: dccc93480af9
  status: "draft, needs a native reader"
---
# Inicio rápido

Para quién: cualquiera que quiera Agentogami en su propio equipo · 3 minutos de lectura, unos 2 minutos para ponerlo en marcha

Pon en marcha **Agentogami Studio**, el **Brain** residente, **PostgreSQL (`pgvector`)**, **OCR** y el **servicio de publicación** en tu equipo en menos de dos minutos. O prepara un entorno de desarrollo sin conexión para Python y TypeScript.

---

## Opción 1: una clave de OpenRouter (lo más rápido)

Si tienes una clave de API de [OpenRouter](https://openrouter.ai), puedes ejecutar toda la plataforma (Claude Opus / Sonnet para el Brain, GPT-5.4 como respaldo y los embeddings de conocimiento `baai/bge-m3` de 1024 dimensiones) con **una sola clave**:

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

Edita `.env` y define:

```dotenv
AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter
OPENROUTER_API_KEY=sk-or-v1-...
```

Arranca los servicios:

```bash
docker compose up -d --wait
```

Compose descarga la imagen ya preparada (`ghcr.io/agentogami/agentogami`) y, si no puede descargarla, la construye desde tu copia. `--wait` vuelve cuando Studio responde, no antes.

Abre **http://127.0.0.1:8080** e inicia sesión con `STUDIO_ACCESS_TOKEN` de `.env` (por defecto, `agm-local-dev-token`).

- **¿El puerto 8080 ya está en uso?** Define `STUDIO_PORT` en `.env` (por ejemplo, `STUDIO_PORT=8090`), vuelve a ejecutar `docker compose up -d --wait` y abre ese puerto.
- **¿Has cambiado el código?** Añade `--build`: `docker compose up --build -d --wait` construye tu copia en lugar de usar la imagen publicada.
- **Una versión fija:** define `AGENTOGAMI_VERSION` en `.env` con un número de versión (por ejemplo, `0.2.0` para la versión etiquetada `v0.2.0`). Si no lo defines, los servicios usan `latest`, la última versión de `main`. Para actualizar, ejecuta `docker compose pull` y después `docker compose up -d --wait`.

### Publicar

El conjunto de servicios incluye el servicio de publicación (el servicio `golive`). Cuando pulsas **Publicar** en un agente creado, el servicio lo arranca como su propio conjunto de contenedores en este equipo, y Studio muestra su página de chat, por ejemplo `http://127.0.0.1:8100/chat`. Cada agente publicado recibe el siguiente puerto libre entre 8100 y 8199 (`AGENTOGAMI_GOLIVE_PORTS`), solo en 127.0.0.1. Un agente publicado usa las claves de modelo de este servidor (de `.env` o de las que defines en el área de **Operador** de Studio) y sigue funcionando cuando detienes los servicios (`docker compose down`). Para detenerlo, pulsa **Detener** en Studio.

El servicio de publicación tiene el socket de Docker, así que puede arrancar y detener contenedores en este equipo. [Autoalojamiento](SELF-HOSTING.md#publicar-en-docker-compose) explica qué hace con él, qué guarda y dónde, y cómo ejecutarlo sin él.

---

## Opción 2: claves directas de Anthropic y OpenAI (preajuste `prod` por defecto)

Deja `AGENTOGAMI_ENV=prod` en `.env` y añade tus claves directas de proveedor:

```dotenv
AGENTOGAMI_ENV=prod
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...          # optional fallback & judge models
OPENROUTER_API_KEY=sk-or-...   # used when ingesting PDF/web documents into pgvector
```

```bash
docker compose up -d --wait
```

---

## Opción 3: sandbox de código aislado

Por defecto, [`docker-compose.yml`](../../../docker-compose.yml) ejecuta `app` como usuario sin privilegios (`uid 10001`) **sin** montar `/var/run/docker.sock`.

Cuando quieras que el Brain ejecute Python no fiable o verifique herramientas personalizadas recién generadas dentro de contenedores hermanos aislados (`--network none`, `--read-only`, `--cap-drop ALL`, `--pull=never`), añade encima [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml):

```bash
# 1. Pre-pull the pinned sandbox runtime digest once on the host
docker pull python:3.12-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# 2. Start Studio & Brain with isolated sandbox execution enabled
DOCKER_GID=$(stat -c '%g' /var/run/docker.sock) \
  docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --wait
```

---

## Opción 4: entorno de desarrollo y pruebas sin conexión

La suite de pruebas de Agentogami bloquea todo el tráfico de red que no sea de bucle local (`tests/conftest.py`) y usa modelos simulados deterministas. Así puedes desarrollar y ejecutar las pruebas **completamente sin conexión y con un gasto de API de \$0**.

### Requisitos previos
- **Python 3.12+**
- **Node.js 20+ / 22+** (para Studio `ui/`)
- **PostgreSQL 16 con `pgvector`** (necesario para las pruebas de estado y RAG marcadas con `@pytest.mark.postgres`)

### Instalar y verificar

```bash
# 1. Start a disposable local pgvector test database (optional if you already run Postgres 16 + pgvector)
docker run -d --name agentogami-pg-test \
  -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=agentogami \
  -e POSTGRES_PASSWORD=agentogami \
  -e POSTGRES_DB=agentogami_test \
  pgvector/pgvector:pg16

# 2. Create virtualenv and install exact pinned dependencies
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade "pip>=25.1"
.venv/bin/python -m pip install -e ".[kernel,service,mysql]" --group dev
.venv/bin/python -m pip install --no-deps -e clients/brain

# 3. Verify architecture boundaries, single Alembic head, and generated wire schemas
.venv/bin/lint-imports
.venv/bin/alembic heads
.venv/bin/python scripts/gen_wire_types.py --check
.venv/bin/python scripts/gen_agentspec_schema.py --check

# 4. Run offline tests (database name must end in `_test`)
export AGENTOGAMI_TEST_DATABASE_URL="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test"
.venv/bin/python -m pytest tests/conformance tests/contracts -q

# 5. Build Studio and run the design-system & WCAG contrast checks
npm --prefix ui ci
npm --prefix ui run build
npm --prefix ui run check:design-system
```

### Validar un agente de ejemplo desde la línea de comandos

```bash
# Static validation of an example agent spec against its deployment config
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

---

## Siguientes pasos

- [Tu primer agente](FIRST-AGENT.md): `agentogami new`, `dev` y `run`.
- [Usa tu agente](USE-YOUR-AGENT.md): la página de chat, el widget, la API y MCP.
- [Proveedores de modelos](PROVIDERS.md): otros modelos, y modelos locales con Ollama.
- [Autoalojamiento](SELF-HOSTING.md): ajustes de producción y appliances de un solo contenedor.
- [Arquitectura](ARCHITECTURE.md): las reglas que mantiene el diseño.
