---
translation:
  source: 43283e94a90d
  status: "draft, needs a native reader"
---
# Arquitectura e invariantes de gobernanza

Para quién: colaboradores y revisores que necesitan el mapa del sistema · 7 minutos

Agentogami separa la **ingeniería conversacional de agentes** (a cargo del Brain residente, en [`clients/brain/`](../../../clients/brain)) de la **gobernanza determinista del runtime** (que aplican [`agentogami/kernel/`](../../../agentogami/kernel) y [`agentogami/hosts/`](../../../agentogami/hosts)).

```mermaid
flowchart TB
    subgraph Surface["User & Developer Surfaces"]
        UI["Studio Web UI (ui/)"]
        API["OpenAI-Compatible /v1 API"]
        MCP["Streamable HTTP /mcp (Claude, Cursor, VS Code)"]
        SDK["TypeScript SDK (sdk/typescript/)"]
    end

    subgraph Host["Host Layer (agentogami/hosts/)"]
        HTTP["FastAPI HTTP / SSE Host & Auth"]
        EVAL["Self-Test Runner & Calibrated Judge"]
        APP["Appliance & Go-Live Deployer"]
    end

    subgraph Clients["Agents on One Engine (Never Forked)"]
        BRAIN["The Brain (clients/brain/ — Operator Profile)"]
        AGENT["Delivered Business Agents (agent.yaml + tools/)"]
    end

    subgraph Kernel["Governed Kernel (agentogami/kernel/ on PydanticAI)"]
        COMP["Compose & Context Fitting"]
        GW["Model Gateway (Budget Hold, max_retries=0, Fallback, Cache)"]
        DISP["Tool Dispatch (Scopes, Hash-Bound Human Approvals, Durable Intents)"]
        STATE["Single-Writer State & Outbox Events"]
    end

    subgraph Infra["Backing Services & Capabilities"]
        PG[("PostgreSQL 16 + pgvector")]
        SBX["Isolated Sibling Sandbox (--network none)"]
        EXT["Providers (Anthropic, OpenAI, OpenRouter, Local, Bedrock, Foundry)"]
    end

    Surface --> Host
    Host --> Clients
    Clients --> COMP
    COMP --> GW
    COMP --> DISP
    GW --> EXT
    DISP --> SBX
    GW --> STATE
    DISP --> STATE
    STATE --> PG
```

---

## Ciclo de vida de la aprobación de una escritura y su ejecución idempotente

```mermaid
sequenceDiagram
    participant U as Human Reviewer (Studio)
    participant H as HTTP Host
    participant D as Kernel Dispatch
    participant DB as PostgreSQL (Single-Writer)
    participant T as External Destination Tool

    Note over D,DB: 1. Model proposes WRITE_RECONCILABLE tool call
    D->>DB: Persist pending approval row + SHA-256 hash of exact shown args
    D-->>H: Run pauses (status = waiting_approval)
    U->>H: Clicks Approve (authenticated HTTP POST with content hash)
    H->>DB: Record verified user_confirmed event (never callable by LLM/MCP)
    D->>DB: Re-verify current auth + exact arg hash + budget hold + durable intent
    D->>T: Execute write with deterministic idempotency_key
    alt Uncertain network timeout / crash
        D->>T: Reconcile via lookup_outcome(idempotency_key) — never blind replay
    end
    D->>DB: Commit receipt & settle budget
```

---

## Ayudantes (delegación)

Un ayudante es una ejecución hija que la ejecución madre inicia con la herramienta `delegate`. [Cómo funciona un agente aquí](../../HOW-AN-AGENT-WORKS.md) muestra dónde encaja esto en un turno. Esta sección da las reglas.

**Declarar ayudantes.** Un agente enumera sus ayudantes en `agent.yaml`, en `capabilities.delegation.helpers` (un nombre, una descripción e instrucciones para cada uno), y fija `limits.max_depth: 1`. No escribe las especificaciones de los hijos ni los límites. El motor deriva la especificación de cada hijo a partir de la del padre y la fija con un hash (`agentogami/hosts/designed_delegation.py`). La regla de composición `designed-helpers` rechaza una especificación que fije a mano `allowed_specs`, `max_concurrent`, `sublimit` o `timeout_s` (`agentogami/kernel/compose/validation.py`).

**Qué recibe un ayudante.**

- Un solo texto, el argumento `input` de la llamada, en una sesión nueva sin historial (`agentogami/kernel/runtime/children.py`).
- Los modelos, la política y la moneda de presupuesto del padre, y la instrucción de responder con un informe breve.
- Solo las capacidades de búsqueda de conocimiento, web y tienda, y solo sus herramientas de lectura. Un ayudante no tiene habilidades, servidores MCP, memoria, tareas ni ejecución de código, y tampoco ayudantes propios (`limits.max_depth: 0`). `create_schedule`, `set_auto_resume`, `memory_write` y `memory_edit` están bloqueadas en todo hijo (`agentogami/capabilities/delegation/scope.py`).
- La misma persona que el padre, y el mismo gateway y el mismo dispatch. Las llamadas al modelo de un ayudante se admiten y se registran, y sus llamadas a herramientas se autorizan, como las de cualquier otra ejecución.

**Qué vuelve.** La llamada `delegate` del padre espera al ayudante y recibe un recibo: el id de ejecución del ayudante, su estado, su salida, cualquier salida parcial, el límite que alcanzó y sus operaciones sin resolver (`child_outcome` en `agentogami/kernel/runtime/children.py`). La respuesta se corta a 2000 tokens. El recibo es texto no fiable. Llega a la siguiente petición del padre dentro de un bloque `<untrusted_tool_result>`, igual que una página web (`agentogami/kernel/dispatch/children.py`, `agentogami/kernel/context/tail.py`). Un ayudante solo lee, así que cualquier cambio que sugiera es una llamada nueva del padre, y esa llamada pasa por dispatch y la política como cualquier otra.

**Profundidad y límites.**

- La profundidad es 1. Un padre en la profundidad 0 puede iniciar un ayudante. Un ayudante no puede iniciar otro (`agentogami/kernel/dispatch/children.py`, `agentogami/capabilities/delegation/scope.py`).
- Para un mismo padre hay como máximo 3 asignaciones de ayudante abiertas (`allocate_child` en `agentogami/kernel/budget/children.py`). La herramienta `delegate` es secuencial, así que en la práctica el padre tiene un ayudante a la vez.
- Cada ayudante recibe como máximo el 30 por ciento de los límites de la ejecución madre: peticiones al modelo, llamadas a herramientas, tiempo activo, denegaciones y gasto. Los mínimos son 3 peticiones al modelo y 1 llamada a herramienta. Estos valores se limitan a lo que aún le queda al árbol de ejecuciones, y se reserva una petición al modelo para la respuesta del propio padre. Un ayudante nunca recibe más de lo que permite su propia especificación.
- El padre conserva una reserva del 10 por ciento de su presupuesto. El gasto de un ayudante se retiene de la asignación del padre cuando el ayudante empieza. Si la retención rompiera la reserva, la llamada se detiene con `limit_reached(budget)` (`agentogami/kernel/budget/children.py`).
- El plazo de un ayudante nunca es posterior al del padre.
- Cancelar una ejecución cancela todo su árbol, ayudantes incluidos (`cancel` en `agentogami/kernel/runtime/lifecycle.py`).
- Las cifras son filas de [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md).

**Búsqueda profunda.** La herramienta `deep_search` es un ayudante fijo que solo tiene herramientas web. Solo está disponible en el perfil `research` de un despliegue `dev` (`agentogami/hosts/deep_search.py`). Devuelve un informe con fuentes, y el motor solo lo acepta si sus fuentes son de las que la ejecución del ayudante citó de verdad. Su resultado también es texto no fiable.

---

## Límites de paquetes que se hacen cumplir (`.importlinter`)

[`.importlinter`](../../../.importlinter) comprueba 22 contratos de arquitectura en cada ejecución de la CI:

1. **`agentogami.contracts` y `agentogami.api`:** contratos hoja versionados (goldens y comprobaciones semver en `tests/contracts/`). No importan nada interno del runtime, ningún framework web ni ningún SDK de proveedor.
2. **`agentogami.kernel`:** compone `AgentSpec` y `DeploySpec` sobre PydanticAI (`compose`), ajusta el contexto (`context`), admite y enruta las peticiones al modelo (`gateway`), clasifica y autoriza las herramientas (`dispatch`, `policy`, `budget`) y persiste el estado (`state`, `events`). **Solo `agentogami.kernel.gateway` puede importar SDK de proveedores (`anthropic`, `openai`, `google`).**
3. **`agentogami.capabilities` y `agentogami.adapters`:** recuperación híbrida pgvector y léxica BM25 (con normalización de persa y árabe y OCR opcional con Tesseract o PDFium), sandbox de código aislado en Docker, adaptadores HTTP, SQL y MCP de salida con protección, y resolutores de secretos del vault.
4. **`agentogami.hosts`:** un host ASGI, un worker en segundo plano, el ejecutor de autopruebas de calidad, el supervisor del appliance de un solo contenedor y los canales de entrega `/v1`, `/mcp` y widget.
5. **`clients/brain`:** el paquete del ingeniero de IA residente, construido estrictamente sobre `agentogami.api`. **El paquete raíz `agentogami` nunca importa `brain`.**

---

## Los 12 invariantes de ingeniería básicos

1. **Las puertas solo las abren eventos HTTP humanos verificados:** ni un modelo, ni una herramienta, ni un cliente MCP, ni un ayudante pueden marcar su propio trabajo como confirmado o aprobado.
2. **El Brain nunca escribe la verdad de la máquina:** el estado de la creación, las tasas de acierto de las autopruebas, el estado activo y el gasto de tokens los registra el motor a partir de lo que realmente se ejecutó.
3. **Las confirmaciones se atan a un hash de contenido SHA-256:** si una propuesta o un argumento de herramienta cambia en un solo byte, la aprobación anterior deja de valer.
4. **Los secretos son referencias al vault:** los prompts, las especificaciones, los logs, los eventos y las exportaciones llevan `{secret: name}`, nunca credenciales en bruto.
5. **Puntos de paso únicos:** cada llamada al modelo pasa por el **Gateway**; cada llamada a una herramienta pasa por **Dispatch**.
6. **Admisión atómica de escrituras y ninguna repetición a ciegas:** una escritura se ejecuta solo con una autorización vigente, una aprobación de los argumentos exactos que no haya caducado, una retención de presupuesto y una intención duradera confirmada. Un resultado desconocido detiene la ejecución en lugar de repetirla a ciegas.
7. **Una tabla, un escritor:** cada tabla de la base de datos tiene un único módulo escritor, y lo hacen cumplir las fijaciones por digest del AST en `tests/kernel/state/`.
8. **Las rarezas de cada proveedor se quedan dentro del Gateway:** los errores se clasifican por su estructura, nunca con comparaciones frágiles de subcadenas fuera del gateway.
9. **Los agentes son configuración más herramientas de dominio:** nunca se bifurca el motor para un caso de uso; los preajustes y `agent.yaml` definen el comportamiento.
10. **Contratos públicos versionados:** los campos añadidos llevan valores por defecto; los cambios incompatibles del protocolo o de los contratos hacen fallar `tests/test_contract_semver.py`.
11. **Cada valor por defecto se rastrea hasta [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md):** con la etiqueta `OBSERVED`, `PROPOSED` o `NET-NEW`, y lo verifica `tests/test_config_conformance.py`.
12. **Migraciones solo hacia delante:** una única cabeza lineal de Alembic (se comprueba con `alembic heads`), sin scripts de `downgrade` y con DDL aditivo compatible con versiones anteriores para poder volver atrás sin tiempo de inactividad.

## Siguientes pasos

- [Cómo funciona un agente aquí](../../HOW-AN-AGENT-WORKS.md): un turno, paso a paso.
- [Parámetros de referencia](../../REFERENCE-PARAMETERS.md): cada valor por defecto y cada límite.
- [CONTRIBUTING.md](../../../CONTRIBUTING.md): cómo cambiar el código bajo estas reglas.
