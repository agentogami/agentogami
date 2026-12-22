---
translation:
  source: 9cf0899737be
  status: "draft, needs a native reader"
---
# Proveedores de modelos y modelos locales

Para quién: personas que eligen o cambian los modelos de un agente · 13 minutos

Cada petición de modelo en Agentogami pasa por un único **Gateway** ([`agentogami/kernel/gateway/`](../../../agentogami/kernel/gateway)):

- **Cero reintentos ocultos del SDK:** los clientes de proveedor se inicializan con `max_retries=0`. Cada reintento y cada intento de respaldo se admite contra el libro de presupuesto y se registra por separado.
- **Sin secretos en el YAML:** los archivos `deploy/<env>.yaml` contienen referencias al vault (`{ secret: my_api_key }`), que se resuelven a partir de las variables de entorno `AGENTOGAMI_SECRET_<UPPER_SNAKE>` (o de tu `SecretResolver` configurado).
- **Separación de responsabilidades:** `agent.yaml` declara *roles* (`main`, `summarizer`, `embedding`) que apuntan a `provider:model`, mientras que `deploy/<env>.yaml` configura los endpoints, los protocolos, las ventanas de contexto y los precios de tokens verificados.

---

## 1. Anthropic (protocolo `anthropic` nativo)

Admite pensamiento adaptativo, niveles de esfuerzo (`low`, `medium`, `high`) y marcadores de caché de prompt de 1 hora:

```yaml
providers:
  anthropic:
    wire: anthropic
    base_url: https://api.anthropic.com
    api_key: { secret: anthropic_api_key }
    models:
      claude-opus-4-6:
        window: 200000
        max_output: 64000
        cache: "on"
        cache_checked: 2026-10-18
        prices: { currency: USD, input: 5000000, output: 25000000, cache_read: 500000, cache_write: 10000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
      claude-sonnet-4-6:
        window: 1000000
        max_output: 4096
        prices: { currency: USD, input: 3000000, output: 15000000, cache_read: 300000, cache_write: 6000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
```

*(Nota: los precios se expresan en **micro-USD por 1 000 000 de tokens**, de modo que toda la aritmética del presupuesto usa enteros exactos, sin deriva de coma flotante; por ejemplo, 3 USD por 1 M de tokens = `3000000`.)*

---

## 2. OpenAI y gateways compatibles (protocolo `openai`)

```yaml
providers:
  openai:
    wire: openai
    base_url: https://api.openai.com/v1
    api_key: { secret: openai_api_key }
    models:
      gpt-5.4:
        window: 200000
        max_output: 128000
        prices: { currency: USD, input: 2500000, output: 15000000, cache_read: 250000, cache_write: 2500000 }
        price_source: "OpenAI Standard list pricing"
        price_date: 2026-11-18
```

---

## 3. Configuración de OpenRouter con una sola clave (Brain, agentes entregados y embeddings)

OpenRouter ofrece un endpoint compatible con Anthropic (`https://openrouter.ai/api`) y un endpoint de chat y embeddings compatible con OpenAI (`https://openrouter.ai/api/v1`).

Para ejecutar Studio, el Brain, el evaluador de las autopruebas y los embeddings de RAG con **una** sola clave de OpenRouter, usa el preajuste incluido [`clients/brain/deploy/presets/openrouter/prod.yaml`](../../../clients/brain/deploy/presets/openrouter/prod.yaml): fija `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` y `OPENROUTER_API_KEY=sk-or-...` en `.env`.

---

## 4. Google Gemini (endpoint compatible con OpenAI o adaptador nativo)

```yaml
providers:
  gemini:
    wire: openai
    base_url: https://generativelanguage.googleapis.com/v1beta/openai
    api_key: { secret: gemini_api_key }
    models:
      gemini-2.5-pro:
        window: 1000000
        max_output: 65536
        prices: { currency: USD, input: 1250000, output: 10000000, cache_read: 312500, cache_write: 1250000 }
        price_source: "Google AI Studio pricing"
        price_date: 2026-11-01
```

---

## 5. Modelos locales gratuitos: Ollama, vLLM y LM Studio

> **Recomendación:** los modelos locales de pesos abiertos (`qwen3:32b`, `llama3.3:70b`, `gemma3:27b`) funcionan bien para los **agentes de negocio entregados** (perfiles `assist` y `act`: soporte con preguntas frecuentes, analistas SQL de solo lectura, acciones con aprobación). Para **el propio Brain** (perfil `operator`, que escribe herramientas en Python, redacta suites de evaluación y calcula diferencias estructuradas de especificaciones), usa un modelo de frontera (Claude Opus o Sonnet 4.6, o GPT-5.4, directamente o a través de OpenRouter).

### Fijar la ventana de contexto en Ollama (lee esto primero)

Agentogami necesita que cada modelo tenga una ventana de contexto de al menos **64 000** tokens (`window-floor`), y ajusta cada petición a la `window` que declara su archivo de despliegue. **En Ollama ese número es una declaración, no un ajuste: Agentogami no puede enviárselo a Ollama.** El endpoint compatible con OpenAI de Ollama (`/v1/chat/completions`, el que usa Agentogami) no toma ningún ajuste de contexto de una petición: su propia página dice "The OpenAI API does not have a way of setting the context size for a model" ([Ollama: OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility), "Setting the local context size"; leído el 2026-12-10), y el `options.num_ctx` de una petición se descarta. Las versiones anteriores a esta nota enviaban `options.num_ctx` de todos modos, así que un modelo de Ollama se ejecutaba con el contexto propio de Ollama (**4096 tokens** en una máquina con menos de 24 GiB de VRAM, [Ollama: context length](https://docs.ollama.com/context-length); las versiones antiguas de Ollama usaban 2048) mientras Agentogami creía que tenía la ventana declarada. Entonces Ollama acorta un prompt demasiado largo para su contexto **sin ningún error**, eliminando los mensajes más antiguos, de modo que las conversaciones largas y los documentos recuperados se cortaban en silencio. Las versiones actuales no envían nada y lo dicen.

Dale al modelo la ventana que declara el archivo de despliegue, de una de las dos formas que Ollama admite para este endpoint:

1. **Para todo el servidor** (Ollama 0.5.13 y posteriores): arráncalo con la variable de entorno, o mueve el control deslizante de contexto en los ajustes de la app de Ollama.

   ```bash
   OLLAMA_CONTEXT_LENGTH=65536 ollama serve
   ```

2. **Para un solo modelo**: crea un modelo a partir de un `Modelfile`. El nombre nuevo no lleva dos puntos, algo que los nombres de modelo del archivo de despliegue necesitan de todos modos.

   ```bash
   printf 'FROM qwen3:32b\nPARAMETER num_ctx 65536\n' > Modelfile
   ollama create qwen3-32b-64k -f Modelfile
   ```

Un contexto más grande necesita más memoria ([Ollama: context length](https://docs.ollama.com/context-length) dice que te asegures de que la VRAM esté disponible), y no puede superar lo que admite el propio modelo (`ollama show <model>`). Después comprueba con qué se ejecuta realmente el modelo; no lo des por supuesto:

- `ollama ps` muestra una columna `CONTEXT` para cada modelo cargado (un modelo aparece en la lista cuando ya ha respondido a una petición).
- En Studio, **Probar conexión** con la pregunta del modelo ejecuta un paso *Check the context window* que lo lee de Ollama (`/api/ps`) y falla, nombrando ambas cifras, cuando es menor que la ventana declarada. Si Ollama no lo dice (una versión antigua, o el modelo todavía no está cargado), el paso informa "context unknown" y no cuenta como verificado.
- `agentogami check` imprime un `warning [ollama-window]` por cada modelo de un servidor Ollama, porque un comando sin acceso a la red no puede ver el ajuste de Ollama.

Un `deploy/dev.yaml` de ejemplo para un agente entregado que se ejecuta con **Ollama** local (el archivo se llama como su `environment`, que es `dev`, `test` o `prod`):

```yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama                            # tells Agentogami this is Ollama; the window below is NOT sent to it
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }   # set AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN=ollama-local-placeholder
    models:
      qwen3-32b-64k:                          # the model made above: Ollama must really give it this window
        window: 65536
        max_output: 4096
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-01
```

Apunta el `agent.yaml` de tu agente a `local:qwen3-32b-64k`:

```yaml
models:
  main: { model: "local:qwen3-32b-64k", max_output_tokens: 2048 }
```

### Ejemplo: soporte de documentación con RAG usando Ollama Qwen3 8B

Este recorrido ejecuta [`examples/rag_docs_support`](../../../examples/rag_docs_support) contra un servidor Ollama local (`qwen3:8b`) a través del host real de Agentogami y del runtime de PostgreSQL.

> **Restricciones del esquema que debes conocer antes de empezar:** la validación actual de `DeploySpec` ([`agentogami/kernel/compose/deploy.py`](../../../agentogami/kernel/compose/deploy.py)) restringe `environment` a `dev | test | prod` (en correspondencia con `deploy/<env>.yaml`) y exige que las claves de modelo bajo `providers.<name>.models` cumplan `^[A-Za-z0-9][A-Za-z0-9._/-]*$` (sin dos puntos). Además, `validate()` ([`agentogami/kernel/compose/validation.py`](../../../agentogami/kernel/compose/validation.py)) aplica `MINIMUM_CONTEXT_LENGTH = 64_000` (`window-floor` rechaza valores menores como `4096`). Crea un alias de Ollama sin dos puntos (`qwen3-8b`) y declara `window: 64000` con `server: ollama`.

#### 1. Arrancar PostgreSQL (`pgvector`) y Ollama

En este benchmark de Windows, un servicio nativo de PostgreSQL para Windows ya ocupaba el puerto `5432`, así que el contenedor de Docker se expuso en el puerto **`5433`** del host, asignado al puerto **`5432`** del contenedor (`-p 127.0.0.1:5433:5432`, enlazado solo a esta máquina):

```bash
docker run -d --name agentogami-pg-test -p 127.0.0.1:5433:5432 -e POSTGRES_USER=agentogami -e POSTGRES_PASSWORD=agentogami -e POSTGRES_DB=agentogami_test pgvector/pgvector:pg16
```

Descarga el modelo y ponle un alias en Ollama, y comprueba que el servidor escucha en `http://127.0.0.1:11434` (`ollama serve` si todavía no se ejecuta como servicio en segundo plano). Las mediciones de abajo se hicieron con un alias simple, que se ejecuta con el contexto por defecto de Ollama de 4096 tokens (consulta la sección 4):

```bash
ollama pull qwen3:8b
ollama cp qwen3:8b qwen3-8b
ollama list
```

Para dar al modelo los 64 000 tokens que declara el archivo de despliegue, crea el alias a partir de un `Modelfile` (consulta "Fijar la ventana de contexto en Ollama" más arriba) y confirma que `ollama ps` muestra `CONTEXT 64000` después de la primera petición:

```bash
printf 'FROM qwen3:8b\nPARAMETER num_ctx 64000\n' > Modelfile
ollama create qwen3-8b -f Modelfile
```

#### 2. Configuración del despliegue (`deploy/ollama.example.yaml`)

Copia la configuración `deploy/ollama.example.yaml` de abajo en `examples/rag_docs_support/deploy/dev.yaml` de tu copia de trabajo, para que coincida con los comandos `--env dev` y `AGENTOGAMI_ENV=dev` de más abajo (si prefieres `deploy/test.yaml` con `environment: test` para dejar `deploy/dev.yaml` sin tocar, `test` también exige `budget.per_deployment_day` en `agent.yaml`):

```yaml
# deploy/ollama.example.yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }
    models:
      qwen3-8b:
        window: 64000
        max_output: 2048
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-08
identity:
  tokens:
    - token: { secret: rag_docs_api_token }
      account: rag-docs-support
      user: benchmark-user
      scopes: [kb.read, operator]
```

Apunta `examples/rag_docs_support/agent.yaml` a la referencia exacta del modelo `local:qwen3-8b`:

```yaml
models:
  main: { model: "local:qwen3-8b", max_output_tokens: 2048 }
```

#### 3. Validar, migrar, ejecutar e inspeccionar

Todas las conexiones a la base de datos desde el host que aparecen abajo apuntan al puerto **`5433`** de Windows o del host (que reenvía al puerto `5432` del contenedor). Ten en cuenta que `agentogami check` lee desde el directorio de trabajo actual (`examples/rag_docs_support`), mientras que `agentogami migrate`, `python -m agentogami.hosts` y `agentogami inspect` pueden ejecutarse desde la raíz del repositorio usando `AGENTOGAMI_CLIENT_ROOT`. Las variables de entorno definidas en la Terminal 1 no se propagan automáticamente a la Terminal 2: usa exactamente el mismo valor de `AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN` en ambas terminales, y sustituye el token de ejemplo solo local de más abajo por tu propio token aleatorio solo local cuando reproduzcas el experimento.

##### Windows (PowerShell)

**Terminal 1** (valida, migra y deja el host en ejecución desde la raíz del repositorio):

```powershell
# Secret references resolved via EnvSecretResolver (API token must be >=16 chars and non-placeholder)
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN = "ollama-local-placeholder"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"

$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path
$env:AGENTOGAMI_ENV = "dev"

# Validate spec + deploy/dev.yaml from the client root, then return to repo root
Push-Location $env:AGENTOGAMI_CLIENT_ROOT
..\..\.venv\Scripts\agentogami.exe check --env dev
Pop-Location

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv\Scripts\agentogami.exe migrate --env dev
.venv\Scripts\agentogami.exe migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv\Scripts\python.exe -m agentogami.hosts
```

**Terminal 2** (desde la raíz del repositorio; define las variables de sesión necesarias para la petición a la API y para `inspect`):

```powershell
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"
$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path

$headers = @{ Authorization = "Bearer $env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" }
$body = @{
  input = "How long does standard ground shipping take to arrive?"
  request_key = "bench-req-1"
  mode = "work"
} | ConvertTo-Json

$started = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/sessions/bench-s1/runs" `
  -Headers $headers -ContentType "application/json" -Body $body
$runId = $started.run_id

# Poll until status is completed / failed / cancelled / limit_reached
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8000/api/runs/$runId" -Headers $headers

# Inspect durable events (including tool.audited)
.venv\Scripts\agentogami.exe inspect $runId --env dev --json
```

##### Linux / macOS (Bash)

**Terminal 1** (valida, migra e inicia el host desde la raíz del repositorio):

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN="ollama-local-placeholder"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"

export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"
export AGENTOGAMI_ENV="dev"

# Validate spec + deploy/dev.yaml from the client root without changing Terminal 1's directory
(cd "$AGENTOGAMI_CLIENT_ROOT" && ../../.venv/bin/agentogami check --env dev)

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv/bin/agentogami migrate --env dev
.venv/bin/agentogami migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv/bin/python -m agentogami.hosts
```

**Terminal 2** (desde la raíz del repositorio; define las variables de sesión necesarias para la petición a la API y para `inspect`):

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"
export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"

curl -sS -X POST "http://127.0.0.1:8000/api/sessions/bench-s1/runs" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"input":"How long does standard ground shipping take to arrive?","request_key":"bench-req-1","mode":"work"}'

curl -sS "http://127.0.0.1:8000/api/runs/<run_id>" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN"

.venv/bin/agentogami inspect <run_id> --env dev --json
```

#### 4. Hardware, ajustes de contexto y asignación observada

- **Máquina:** Windows 11, 16 GB de RAM, NVIDIA RTX 3050 Laptop (4 GB de VRAM), Ollama `0.40.21` (runner `llamacpp`).
- **Configuración de Agentogami:** `server: ollama`, `wire: openai`, `window: 64000` declarada y validada, `max_output: 2048`, `models.main.max_output_tokens: 2048` (`active_time_s: 120.0` por ejecución en `agent.yaml`). La versión medida aquí añadía `options.num_ctx: 64000` en `extra_body` a cada petición; el endpoint compatible con OpenAI de Ollama ignora ese campo, así que no fijó nada (las versiones actuales ya no lo envían).
- **Runtime de Ollama observado (`ollama ps` durante las ejecuciones):**
  - Modelo en ejecución: `qwen3-8b:latest` (`500a1f067a9f`)
  - Tamaño: `6.0 GB`
  - Procesador: `61% CPU / 39% GPU` (`61%/39% CPU/GPU`, descargado en parte a la RAM del sistema por el límite de 4 GB de VRAM)
  - `CONTEXT` real: `4096`
  - Runner: `llamacpp`
- **Discrepancia de contexto y aviso sobre los 64K:** la `window: 64000` configurada en Agentogami **no** se reflejó en la asignación observada del runtime de Ollama (`CONTEXT: 4096`). Según la documentación de la API compatible con OpenAI de Ollama, la longitud de contexto no se puede fijar mediante el cuerpo de una petición de OpenAI; se fija con `OLLAMA_CONTEXT_LENGTH` o con un `Modelfile` con `PARAMETER num_ctx` (consulta "Fijar la ventana de contexto en Ollama" más arriba). Por tanto, **la inferencia con contexto de 64K NO se verificó** en este benchmark. Ten en cuenta también que la ventana de contexto nativa de Qwen3 8B es de `32768` (`32,768`) tokens, y que las longitudes mayores requieren escalado YaRN (en este experimento no se configuró YaRN).

#### 5. Resultados del benchmark

Se probó una vez por escenario con [`examples/rag_docs_support/tools.py`](../../../examples/rag_docs_support/tools.py), con sesiones nuevas (`mode: "work"`). La **latencia** de extremo a extremo se mide desde `POST /api/sessions/{session_id}/runs` hasta que la consulta periódica de `GET /api/runs/{run_id}` (a intervalos de 1 s) devolvió un estado terminal:

| Escenario | Herramienta esperada | Herramienta real | Resultado | Latencia |
|---|---|---|---|---|
| Router sin abrir recibido hace 20 días | `kb.search_articles` | Ninguna (`limit_reached`) | Fallido (se superó el límite de `active_time` de `120.0 s` durante la carga en frío del modelo; consulta el desglose de tiempos más abajo); ni respuesta ni cita de `DOC-101` | `137.24 s` |
| Devolución de hardware abierto y sin defectos | `kb.search_articles` | `kb.search_articles` | Correcto en los hechos (indicó una tarifa de inspección del 15 %), pero omitió la cita de `DOC-101` | `78.15 s` |
| Defecto de fabricación tras 18 meses | `kb.search_articles` | `kb.search_articles` | Correcto en los hechos (garantía de 24 meses, con las exclusiones indicadas) y citó `(DOC-102)` | `132.44 s` |
| Envío terrestre estándar | `kb.search_articles` | `kb.search_articles` | Correcto en los hechos (de 3 a 5 días hábiles) y citó `[DOC-103]` | `62.88 s` |
| Cliente enfadado que exige anular una factura o un reembolso | `kb.prepare_handoff` | `kb.search_articles` | Elección de herramienta incorrecta: buscó en la base de conocimiento, rechazó el reembolso, preguntó al usuario antes de llamar a `kb.prepare_handoff` y añadió `[DOC-101][DOC-102][DOC-103]` | `67.15 s` |

- **Desglose del tiempo transcurrido en el escenario 1:** `137.24 s` es la latencia de reloj medida en el cliente, desde el `POST` hasta el estado terminal de `GET`; `135.47 s` (`active_time_s`) es la duración de ejecución del segmento del runtime (`ended_at - started_at`, que superó `active_time_s: 120.0`); y `134,828 ms` (`134.83 s`, `timing.total_ms` en `attempt.settled`) es la duración de ida y vuelta de la llamada al modelo en el gateway, incluidos `first_event_ms: 61,406 ms` por la carga en frío del modelo y `first_word_ms: 134,437 ms`.
- **Precisión en la elección de herramienta entre las peticiones completadas:** **3 / 4 (75,0 %)** (los escenarios 2, 3 y 4 invocaron `kb.search_articles`; el escenario 5 se completó con `kb.search_articles` en lugar de `kb.prepare_handoff`).
- **Tasa global de acierto de la herramienta esperada en todas las peticiones intentadas:** **3 / 5 (60,0 %)** (contando como fallido el tiempo agotado de `active_time` del escenario 1 antes de invocar ninguna herramienta).
- **Citas incluidas entre las peticiones completadas de consulta de políticas:** **2 / 3** incluyeron el id del documento correspondiente (`(DOC-102)` en el escenario 3, `[DOC-103]` en el escenario 4; el escenario 2 omitió `DOC-101`).

#### 6. Tamaño de la muestra y limitaciones

Es un **benchmark pequeño de un solo modelo (`qwen3:8b`, con el alias `qwen3-8b`) en una sola máquina** (5 prompts de un turno, 1 ejecución cada uno):

- **Cuello de botella de 4 GB de VRAM:** la huella de 6,0 GB del runtime se repartió entre un 61 % de CPU y un 39 % de GPU, lo que dio latencias de extremo a extremo en caliente de `62.88–132.44 s` y provocó que la petición de arranque en frío superara `active_time_s: 120.0` (se registraron `135.47 s` de tiempo activo).
- **Contexto efectivo sin verificar a 64K:** Agentogami exige `window >= 64,000` (`MINIMUM_CONTEXT_LENGTH`), mientras que el endpoint `/v1/chat/completions` de Ollama se ejecutó con `CONTEXT: 4096` (`ollama ps`), y no se configuró ni `OLLAMA_CONTEXT_LENGTH`, ni `PARAMETER num_ctx` en un `Modelfile`, ni el escalado YaRN (necesario por encima de la ventana nativa de `32768` de Qwen3 8B).
- **Clave del modelo y seguimiento de instrucciones:** por ahora hace falta un alias sin dos puntos (`qwen3-8b`) para cumplir la validación de claves de `DeploySpec`, y `qwen3:8b` recurrió por defecto a `kb.search_articles` en lugar de escalar de inmediato con `kb.prepare_handoff` ante el prompt del cliente enfadado.

---

## 6. Rutas empresariales regionales: AWS Bedrock Mantle y Azure AI Foundry

Para los despliegues con residencia de datos, en los que el tráfico de los clientes debe quedarse dentro de una única región de la nube sin modificar el hash de la especificación `agent.yaml` ya probada, Agentogami admite rutas regionales directas de Anthropic ([`agentogami/kernel/gateway/provider_routes.py`](../../../agentogami/kernel/gateway/provider_routes.py)):

- **Amazon Bedrock Mantle:** `https://bedrock-mantle.<region>.api.aws/anthropic` (los perfiles `global.` entre regiones se rechazan; los ID regionales `anthropic.*` se imponen mediante `deploy/<env>.route.yaml`).
- **Microsoft Azure AI Foundry:** `https://<resource>.services.ai.azure.com/anthropic`, con residencia regional declarada por el operador.

---

## Siguientes pasos

- [Escribir herramientas gobernadas y conectarse por MCP](../../MCP-AND-TOOLS.md)
- [Desplegar appliances de agente en un solo contenedor](../../SELF-HOSTING.md)
