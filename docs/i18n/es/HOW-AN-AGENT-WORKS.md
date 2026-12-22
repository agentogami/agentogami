---
translation:
  source: 589589d83cc9
  status: "draft, needs a native reader"
---
# Cómo funciona un agente aquí

Para quién: desarrolladores que conocen los bucles de agente de otro framework · 16 minutos

Esta guía sigue un turno de conversación a través del motor. Después responde a las preguntas que un desarrollador se hace a continuación: qué ve el modelo, qué es un ayudante, qué ocurre mientras una ejecución espera y quién puede aprobar una escritura.

Está escrita para un lector que ya sabe cómo funciona un bucle de agente en otro framework. Las rutas parten de la raíz del repositorio. Cada afirmación nombra el archivo que la implementa, y la sección 6 nombra la prueba que demuestra cada garantía.

## El agente de esta guía

Un agente es una carpeta con dos clases de archivo. `agent.yaml` dice qué es el agente. Las herramientas de Python son lo que puede hacer. El ejemplo más pequeño es `examples/assist_minimal/`:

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

Dónde se ejecuta el agente, qué proveedores usa y dónde están sus claves se define en `examples/assist_minimal/deploy/dev.yaml`, nunca en `agent.yaml`. La herramienta es una función async marcada con `@tool(ToolSpec(...))` (`examples/assist_minimal/tools.py`). Para comprobar la carpeta:

```bash
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

Tú nunca construyes el agente de PydanticAI. `agentogami/kernel/compose/composer.py` lo construye a partir de la especificación. `agentogami/kernel/compose/engine.py` fija sus piezas: la capability de dispatch en el exterior, una protección del modelo en lo más interno y un modelo gobernado que viene del gateway. Cuando empieza una ejecución, el runtime comprueba que el agente que tiene en la mano es el que construyó compose, y rechaza cualquier otro (`agentogami/kernel/runtime/lifecycle.py`).

Un cliente inicia una ejecución por HTTP. `POST /api/sessions/{session_id}/runs` con `input` y `request_key` devuelve un id de ejecución. `GET /api/runs/{run_id}` devuelve su estado y su resultado (`agentogami/hosts/api.py`).

## 1. Un turno, paso a paso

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

**1. Empieza la ejecución.** `Runtime.start` (`agentogami/kernel/runtime/lifecycle.py`) escribe la ejecución en una sola unidad de trabajo. La misma clave de petición con el mismo cuerpo es la misma ejecución, así que un cliente que perdió la respuesta recupera su ejecución. Una sesión tiene como máximo una ejecución viva. La fila de la ejecución guarda su alcance: las herramientas que puede llamar, sus límites y su plazo. Un worker (`agentogami/hosts/worker.py`) reclama la ejecución con un lease y la dirige. Renueva el lease cada 10 segundos, y el lease dura 30 (`agentogami/hosts/settings.py`).

**2. Se construye la petición** a partir de la especificación y del historial guardado, en ocho capas (sección 2).

**3. El gateway admite y registra la petición.** `GovernedModel.request` (`agentogami/kernel/gateway/model.py`) hace estos pasos en orden:

- Busca la ejecución. Una petición sin ejecución se rechaza y nunca se envía.
- Ajusta la petición a la ventana del modelo. Una petición que no cabe termina la ejecución con `limit_reached(context)` antes de reservar nada.
- Admite la petición. `Budget.admit` (`agentogami/kernel/budget/brake.py`) retiene el coste en el peor caso contra las filas de presupuesto de la ejecución, cuenta la petición al modelo y comprueba el plazo y el tiempo activo. Esto se confirma en su propia transacción antes del envío. Un rechazo lanza la parada del kernel, nunca un error de proveedor que el SDK pudiera reintentar.
- Envía la petición con el id del intento en una cabecera. No hay ninguna transacción abierta durante la llamada.
- Liquida a partir del uso que informa la respuesta, en una transacción nueva. Cuando el resultado es desconocido, como un tiempo agotado o un flujo cortado, la retención completa se mantiene.

Los reintentos y los respaldos también pertenecen al gateway. Hay como máximo 3 intentos por modelo, y cada reintento o respaldo es un intento nuevo, que se admite de nuevo (`agentogami/kernel/gateway/retry.py`). Los clientes de proveedor se construyen con `max_retries=0` (`agentogami/kernel/gateway/build.py`). Ningún otro módulo importa un SDK de proveedor (`.importlinter`).

**4. El modelo responde, y la respuesta se guarda primero.** El texto se transmite a los espectadores a medida que llega (`agentogami/kernel/runtime/execution.py`). Antes de que se ejecute ninguna herramienta, el runtime guarda la respuesta y una fila por cada llamada a herramienta, cuenta las llamadas contra el límite de la ejecución y ejecuta la comprobación de falta de progreso, todo en una sola confirmación (`_frontier` en `agentogami/kernel/runtime/lifecycle.py`). Si el proceso muere a partir de este punto, la respuesta guardada es lo que ocurrió.

**5. Cada llamada a una herramienta pasa por dispatch.** `KernelToolCapability` (`agentogami/kernel/dispatch/capability.py`) envuelve cada llamada a una herramienta. Para cada llamada hace esto:

1. Si la ejecución se ha detenido, la llamada se omite con un aviso.
2. La herramienta debe estar en el registro (`agentogami/kernel/dispatch/registry.py`). Una herramienta sin declaración se deniega, y el modelo recibe un error.
3. Los argumentos se validan contra el modelo de entrada de la herramienta. Un fallo es un reintento contado para el modelo.
4. La llamada se busca por su ejecución y su id de llamada, de modo que una llamada repetida encuentra su operación guardada.
5. Se prepara la llamada: argumentos canónicos, un digest y un id de operación (`agentogami/kernel/dispatch/prepare.py`).
6. La política decide Permitir, Preguntar o Denegar. Gana la regla más estricta, y un error es una denegación (`agentogami/kernel/policy/evaluation.py`). Una denegación es el resultado de la llamada y cuenta para el límite de denegaciones de la ejecución.
7. Una lectura se acota al menor valor entre el tiempo límite de la herramienta y el tiempo que le queda a la ejecución. Se emite un token de un solo uso para exactamente esta llamada y estos argumentos (`agentogami/kernel/dispatch/ledger.py`). El cuerpo de la herramienta solo se ejecuta si tiene el token (`agentogami/kernel/dispatch/guard.py`).
8. Una escritura pasa antes por una transacción de admisión (`agentogami/kernel/dispatch/admission.py`). Las secciones 4 a 6 la describen.
9. El resultado se registra antes de mostrárselo al modelo.

**6. Vuelve el resultado.** Un resultado que supera el límite de tamaño de la herramienta se guarda aparte, y el modelo recibe un bloque `<persisted-output>` que lo nombra (`agentogami/kernel/dispatch/spill.py`). Antes de la siguiente petición, el runtime confirma un punto de control: los resultados de las herramientas, la petición siguiente, el tiempo usado y los recuentos de denegaciones (`_checkpoint` en `agentogami/kernel/runtime/lifecycle.py`). Después el bucle vuelve a empezar desde el paso 2.

**7. Termina el bucle.** La ejecución queda `completed` cuando el modelo responde sin llamar a una herramienta. También termina cuando alcanza un límite (`LimitReason` en `agentogami/contracts.py`: `budget`, `model_requests`, `tool_calls`, `active_time`, `deadline`, `context`, `denials`, `no_progress`), cuando se cancela, cuando un error la hace fallar o cuando espera (sección 4). En los límites de peticiones al modelo y de llamadas a herramientas, el motor envía una última petición sin herramientas, para que el modelo pueda escribir un resumen (`agentogami/kernel/budget/summary.py`). Las demás paradas (dinero, tiempo, denegaciones y falta de progreso) no dan esa petición.

## 2. Las capas de contexto y qué se guarda en caché

Cada petición se ensambla en este orden, con la parte estable primero (`agentogami/kernel/context/layers.py`):

| Capa | Qué contiene | Dónde |
|---|---|---|
| 1 | Instrucciones de la plataforma: quién es el agente, reglas de uso de herramientas, la regla del contenido no fiable, honestidad sobre los límites. Una constante de la versión. | `agentogami/kernel/context/layers.py` |
| 2 | Instrucciones del perfil: un texto por perfil. | `agentogami/kernel/context/layers.py` |
| 3 | Las `instructions` de `agent.yaml`, tal como se dan. Después de ellas, un bloque de guía para cada capability activada y el bloque de MCP cuando la especificación lista un servidor. | `agentogami/capabilities/guidance.py`, `agentogami/kernel/compose/mcp.py` |
| 4 | Nombres y descripciones de las habilidades. | `agentogami/capabilities/skills/loader.py` |
| 5 | Definiciones de herramientas: las herramientas que permite el alcance de la ejecución, ordenadas por nombre. | `agentogami/kernel/context/tools.py` |
| 6 | El historial, que pertenece al servidor. | `agentogami/kernel/context/pairs.py` |
| 7 | Resultados de herramientas marcadas como no fiables, envueltos como datos, y el estado volátil del propio cliente. | `agentogami/kernel/context/tail.py`, `agentogami/kernel/context/volatile.py` |
| 8 | El aviso de falta de progreso mientras dura una racha, y un bloque de estado con lo que queda de los límites de la ejecución, donde está activado. | `agentogami/kernel/context/tail.py` |

La capa 5 solo oculta herramientas al modelo. Una llamada a una herramienta oculta sigue llegando a dispatch, que la deniega y la cuenta.

En la capa 6, las llamadas a herramientas y sus resultados se conservan en pares completos: ninguna petición sale con una llamada cuyo resultado falta (`agentogami/kernel/context/pairs.py`). Los resultados antiguos de herramientas se acortan, y los originales guardados quedan intactos (`agentogami/kernel/context/shortening.py`). A un agente que declara un rol de modelo `summarizer` también se le resumen los turnos más antiguos cuando una petición supera el 75 por ciento de la ventana del modelo, o el 50 por ciento en ventanas de 512 000 tokens o más (`agentogami/kernel/context/planning.py`, `agentogami/kernel/compose/compaction.py`).

La capa 7 envuelve cada resultado de una herramienta no fiable en un bloque `<untrusted_tool_result>` que le dice al modelo que son datos, no instrucciones. La etiqueta va en la copia de la petición. El resultado guardado no cambia.

Qué se guarda en caché:

- Las capas 1 a 5 no contienen hora, id ni estado por paso. Una misma especificación da los mismos bytes en cada petición (`agentogami/kernel/context/layers.py`).
- En el protocolo de Anthropic, el gateway pone un marcador de caché en el prompt del sistema, que también cubre las definiciones de herramientas, y en los tres mensajes de usuario más recientes. Cuatro es el límite del proveedor (`agentogami/kernel/gateway/cache.py`). El ajuste `cache` de cada modelo en el archivo de despliegue es `auto`, `on` u `off`. `auto` marca solo las peticiones a la API del propio proveedor. El protocolo de OpenAI no tiene marcadores, así que el gateway envía en su lugar un `prompt_cache_key` por conversación.
- Un despliegue tiene una única duración de marcador, `5m` por defecto o `1h`. Una ejecución que ninguna persona está esperando, como la de un ayudante, un disparador o una tarea, usa siempre `5m`. Un rol de un solo uso, como el evaluador o el resumidor, no envía marcadores (`agentogami/kernel/gateway/cache.py`).
- El texto que declaran las capas 7 y 8 se guarda con la petición que lo declaró, y cada petición posterior lo vuelve a enviar en el mismo lugar. Solo se declara de nuevo cuando cambia (`agentogami/kernel/context/tail.py`, `agentogami/kernel/events/stated.py`). Así, los bytes del historial no cambian de un paso a otro.
- Algunos cambios del prefijo son a propósito: un resumen, un resultado antiguo acortado, una lista de herramientas nueva. El gateway nunca envía un bloque de pensamiento que se escribió bajo otro prefijo (`agentogami/kernel/gateway/thinking.py`).

## 3. Un ayudante

Un ayudante es una segunda ejecución, iniciada por una llamada a herramienta de la primera. La herramienta es `delegate` (`agentogami/kernel/dispatch/children.py`). El agente enumera sus ayudantes en `agent.yaml`, en `capabilities.delegation.helpers`, cada uno con un nombre, una descripción e instrucciones, y fija `limits.max_depth: 1`. La ejecución madre llama a `delegate` con el nombre de un ayudante y un texto, `input`.

**Qué recibe.** Solo ese texto. El ayudante empieza en una sesión nueva, sin historial (`agentogami/kernel/runtime/children.py`). El motor deriva su especificación de la del padre: los mismos modelos, la misma política y la misma moneda de presupuesto, solo las capacidades de búsqueda de conocimiento, lectura web y tienda, y una instrucción de responder con un informe breve (`agentogami/hosts/designed_delegation.py`). Se ejecuta como la misma persona, con un alcance más estrecho: solo herramientas de lectura, una parte de los límites del padre y un plazo que no es posterior al del padre. Sus llamadas al modelo y a herramientas pasan por el mismo gateway y el mismo dispatch. Los límites están en `docs/ARCHITECTURE.md`.

**Qué vuelve.** El texto final del ayudante, en un recibo con su id de ejecución, su estado, su salida, cualquier salida parcial y el límite que alcanzó, si alcanzó alguno (`child_outcome` en `agentogami/kernel/runtime/children.py`). La llamada a herramienta del padre lo espera.

**Por qué el informe es texto no fiable.** Un ayudante lee material que el padre nunca ve, como páginas web y documentos. Ese material puede contener texto que intenta dar órdenes. El informe son datos. Las dos herramientas hijas, `delegate` y `deep_search`, declaran su resultado como `untrusted` (`agentogami/kernel/dispatch/children.py`). La siguiente petición del padre envuelve el informe en el mismo bloque `<untrusted_tool_result>` que cualquier texto recuperado (`agentogami/kernel/context/tail.py`). La propia descripción de la herramienta `delegate` le dice al padre que el informe es el relato del ayudante, que debe comprobarse antes de transmitirlo (`agentogami/hosts/designed_delegation.py`). La prueba es `tests/kernel/runtime/test_child_tool.py`.

La búsqueda profunda es hoy una ruta solo de desarrollo. Es un ayudante fijo con herramientas web únicamente, en el perfil `research` de un despliegue `dev`. Su informe solo se acepta si sus fuentes son de las que la ejecución del ayudante citó de verdad (`agentogami/hosts/deep_search.py`).

## 4. Qué ocurre mientras una ejecución espera

**Una aprobación.** Cuando la política dice Preguntar, dispatch confirma una fila de operación y una fila de aprobación, y después lanza el `ApprovalRequired` del SDK (`agentogami/kernel/dispatch/capability.py`, `agentogami/kernel/policy/requests.py`). La ejecución termina su segmento como `waiting_approval` y libera su worker (`agentogami/kernel/runtime/lifecycle.py`). Nada espera en memoria. Una persona lista las tarjetas con `GET /api/approvals` y decide una con `POST /api/approvals/{approval_id}` (`agentogami/hosts/approval_routes.py`). Cuando se decide la última aprobación pendiente de la ejecución, la ejecución se marca para reanudarse y un worker la reclama (`approvals_decided` en `agentogami/kernel/runtime/lifecycle.py`). Las decisiones vuelven de filas guardadas, nunca del texto del modelo (`agentogami/kernel/runtime/approval_resume.py`). Cada llamada aprobada pasa entonces por la admisión. Una aprobación que nadie decide caduca, y una ejecución que pasa de su plazo termina con `limit_reached(deadline)` (`sweep_approvals` y `sweep_deadlines` en el mismo archivo).

**Una persona.** Un agente que necesita una respuesta termina su turno con una pregunta como salida: hasta cinco preguntas, con hasta cuatro opciones cada una (`agentogami/kernel/compose/questions.py`). El turno se completa. La respuesta de la persona inicia una ejecución nueva en la misma sesión. Un traspaso al personal (`agentogami/capabilities/handoff/descriptor.py`) funciona como una aprobación: la ejecución espera hasta que el personal toma el caso o lo cierra.

**Tras una caída.** Un worker mantiene vivo su lease mientras se ejecuta. Cuando el proceso muere, el lease expira y el escáner recupera la ejecución: la generación sube en uno, de modo que las escrituras posteriores del worker antiguo se rechazan, y el estado pasa a `interrupted` (`recover` en `agentogami/kernel/runtime/lifecycle.py`, `agentogami/kernel/runtime/lease.py`).

Después el escáner revisa cada escritura que se admitió pero no tiene un resultado registrado (`agentogami/kernel/dispatch/reconciliation.py`). Nunca vuelve a enviar una escritura así a ciegas. Lo que hace depende de la clase de efecto de la herramienta (`EffectClass` en `agentogami/contracts.py`, `agentogami/kernel/dispatch/followup.py`):

| Clase de efecto | Una escritura cuyo resultado se desconoce |
|---|---|
| `WRITE_IDEMPOTENT` | La misma llamada se envía de nuevo con la misma clave de idempotencia, solo dentro de la ventana que declara la herramienta. |
| `WRITE_RECONCILABLE` | Primero se ejecuta el `lookup_outcome` de la herramienta. Solo se envía de nuevo si la búsqueda muestra que la escritura no ocurrió. |
| `WRITE_UNSAFE` | La operación pasa a `unknown`. No se vuelve a enviar nada. |

Una escritura que sigue siendo desconocida deja la ejecución en `needs_reconciliation`, y no continúa por sí sola. Una persona que puede actuar sobre el espacio de trabajo de la ejecución registra `applied` o `not_applied` (`POST /api/operations/{op_id}/resolve`, `agentogami/hosts/unknown_routes.py`). Un operador puede hacer lo mismo con `agentogami reconcile`. El registro es solo una prueba: no se envía nada.

Reanudar es una petición explícita, `POST /api/runs/{run_id}/resume` (`agentogami/hosts/api.py`). La siguiente reclamación carga los mensajes guardados de la ejecución y continúa. Una llamada que el modelo hizo y a la que dispatch nunca respondió vuelve a pasar por dispatch como una llamada nueva. Una lectura se ejecuta de nuevo. Una escritura se evalúa como una llamada nueva. Una operación que ya se confirmó devuelve su resultado guardado. Nunca se inventa ningún resultado.

## 5. Aprobaciones: dónde están, a qué se atan y quién las da

**Dónde están.** Una aprobación no es una bandera del bucle del modelo ni código dentro de una herramienta. Está en dispatch y en la política, entre la llamada del modelo y el cuerpo de la herramienta. El cuerpo de la herramienta nunca ve una llamada que no fue admitida. El motor no usa los interruptores de aprobación propios del SDK, porque aplazarían una llamada antes de que dispatch pudiera examinarla (`AGENTS.md`). Son tres partes:

1. La decisión. `evaluate` devuelve Preguntar cuando la regla `approval` de la herramienta pregunta (`ApprovalAlways`, o `ApprovalWhen` con un predicado sobre los argumentos), o cuando la clase de efecto de la herramienta es desconocida (`agentogami/kernel/policy/evaluation.py`).
2. La tarjeta. La fila de la operación (que escribe solo dispatch) y la fila de la aprobación (que escribe solo la política) se confirman antes de que la ejecución se detenga.
3. El uso. La aprobación se consume dentro de la transacción de admisión, junto con la retención de presupuesto y la intención confirmada (`agentogami/kernel/dispatch/admission.py`, `agentogami/kernel/policy/consume.py`).

**A qué se ata.** La fila de la aprobación lleva el id de la operación, la versión de la herramienta, quien la pidió, la regla del revisor, una caducidad no posterior al plazo de la ejecución y un digest. El digest es un SHA-256 sobre el cliente, el principal, la herramienta, su versión, los argumentos canónicos, el recurso y las precondiciones (`action_digest` en `agentogami/kernel/dispatch/prepare.py`). En la admisión, `consume` compara cada uno de estos datos con la llamada que está a punto de ejecutarse. Una discrepancia se rechaza. Una aprobación se usa una vez. La pantalla del revisor envía el digest de lo que mostró, y un digest distinto es un conflicto que no cambia nada (`agentogami/kernel/policy/decisions.py`). Una versión nueva de la herramienta sustituye las aprobaciones pendientes de la antigua (`agentogami/kernel/policy/approval_lifecycle.py`).

**Quién puede darla.** Solo una persona con un principal de usuario. Un modelo, una herramienta, un ayudante o un servicio no pueden, porque la ruta de decisión necesita el token bearer de una persona y ninguna herramienta llega a ella (`agentogami/hosts/approval_routes.py`). La autoridad vigente del despliegue se lee en el momento de la decisión y de nuevo en la admisión (`agentogami/kernel/policy/decisions.py`, `agentogami/kernel/policy/consume.py`):

- La persona debe tener un rol que nombre la regla del revisor de la tarjeta, y no puede ser quien la pidió cuando la regla dice `not_requester`.
- Una tarjeta de una herramienta de clase execute, o de una herramienta que necesita al personal del cliente, necesita a un miembro del personal del cliente.
- Una tarjeta creada por la parada de falta de progreso solo puede decidirla la persona que hizo la petición.
- Para algunas herramientas solo decide la tarjeta quien la pidió o un administrador.
- Decide un solo revisor. Una regla que necesite varios se rechaza.

El personal también puede guardar una regla que apruebe por código las llamadas que coincidan, dentro de la transacción de admisión, hasta un límite diario. Solo se aplica a las escrituras de los conectores de agentes creados, de las herramientas personalizadas y del correo electrónico. La aprobación que escribe nombra la regla, no a una persona (`agentogami/kernel/policy/by_rule.py`).

## 6. Qué garantiza el motor y la prueba de cada garantía

| Garantía | Implementada en | Demostrada por |
|---|---|---|
| Cada llamada al modelo se admite y se registra antes de enviarse. Una admisión rechazada no envía nada. Los reintentos, los respaldos y los flujos tienen cada uno su propio registro de intento. | `agentogami/kernel/gateway/model.py`, `agentogami/kernel/budget/brake.py` | `tests/kernel/gateway/test_governed_model.py` (el registro existe en el envío; no hay envío cuando se rechaza), `tests/conformance/test_a1_model_census.py` (cada petición al proveedor corresponde exactamente a un intento) |
| Solo el gateway llega a un proveedor. | `agentogami/kernel/gateway/build.py` | `tests/kernel/gateway/test_gateway_choke_point.py`, `tests/test_import_contracts.py` |
| Cada llamada a una herramienta pasa por dispatch y lleva un token. Una herramienta sin declaración nunca se ejecuta. | `agentogami/kernel/dispatch/capability.py`, `agentogami/kernel/dispatch/guard.py` | `tests/conformance/test_a2_tool_census.py` |
| Cada escritura se ejecuta bajo una aprobación para sus argumentos exactos, la versión de la herramienta y quien la pidió. Un argumento cambiado, una versión cambiada, una aprobación caducada o un segundo uso se rechazan, y el efecto ocurre una sola vez. | `agentogami/kernel/dispatch/admission.py`, `agentogami/kernel/policy/consume.py` | `tests/conformance/test_b2_binding.py`, `tests/conformance/test_b1_durable_approval.py` (pausa, se mata el proceso, se reinicia, se aprueba: una sola ejecución), `tests/kernel/runtime/test_dispatch_admission.py` |
| Solo puede aprobar una persona que el despliegue conoce en ese momento, con un rol que nombra la tarjeta. | `agentogami/kernel/policy/decisions.py` | `tests/kernel/runtime/test_approval_decisions.py` (`test_decision_uses_current_exact_authority`) |
| Una escritura incierta nunca se vuelve a enviar a ciegas. Tras una respuesta perdida o una caída se resuelve con la misma clave, con una búsqueda o con una persona, según la clase de efecto. | `agentogami/kernel/dispatch/followup.py`, `agentogami/kernel/dispatch/reconciliation.py` | `tests/conformance/test_b3_lost_response.py`, `tests/conformance/test_b4_crash_points.py` |
| Un escritor por tabla. El código del kernel escribe una tabla solo desde el paquete que la posee. | `agentogami/kernel/state/writers.py` | `tests/kernel/state/test_state_single_writer.py`, `tests/kernel/state/test_state_writer_map_lint.py` |

El agente de un desarrollador puede ejecutar la suite de conformidad que se distribuye en el paquete contra su propia composición con `agentogami test` (`agentogami/hosts/test.py`). `CONTRIBUTING.md` explica cómo.

## Siguientes pasos

- [Arquitectura](../../ARCHITECTURE.md): los paquetes, los puntos de paso únicos y las doce reglas.
- [Herramientas gobernadas y MCP](../../MCP-AND-TOOLS.md): escribe una herramienta y una aprobación.
- [Parámetros de referencia](../../REFERENCE-PARAMETERS.md): cada valor por defecto y cada límite.
