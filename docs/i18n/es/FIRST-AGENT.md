---
translation:
  source: c387251f5905
  status: "draft, needs a native reader"
---
# Tu primer agente: de un clon a una respuesta

Para quién: desarrolladores de Python que quieren ver cómo el motor ejecuta su propia herramienta · 5 minutos de lectura, unos 10 para seguir los pasos

Cinco pasos: instalar, crear un proyecto, escribir una herramienta, servirlo y chatear con él. Necesitas Python 3.12, una clave de API de Anthropic y Docker (o tu propia base de datos Postgres 16 con pgvector).

## 1. Instalar

Desde un clon de este repositorio:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[kernel,service]"
```

## 2. Crear un proyecto

```bash
agentogami new my-agent --dir ../my-agent
cd ../my-agent
```

El proyecto tiene un agente (`agent.yaml`), su prompt (`prompts/system.md`), una herramienta (`text.word_count`, en
`src/my_agent/tools/words.py`) y sus archivos de despliegue. Su `README.md` describe cada archivo.

## 3. Escribir una herramienta

Crea `src/my_agent/tools/units.py`:

```python
from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class Distance(BaseModel):
    km: float


@tool(ToolSpec(name="units.km_to_miles", version="1", input_model=Distance, effect=EffectClass.READ,
               scopes=frozenset({"units.read"}), approval=NEVER))
async def km_to_miles(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Convert a distance in kilometres to miles."""
    args = Distance.model_validate(action.prepared.args)
    return ToolOutcome.success(receipt=None, model_result=f"{args.km * 0.621371:.2f} miles")
```

Añade una línea a `src/my_agent/tools/__init__.py`, para que el módulo de herramientas del agente la incluya:

```python
from my_agent.tools.units import km_to_miles
```

Y una línea a `prompts/system.md`, para que el agente sepa cuándo usarla:

```text
When you are asked to convert kilometres to miles, call the units.km_to_miles tool and report its result.
```

La herramienta recibe una `AuthorizedAction`: argumentos validados y autorizados, nunca el texto en bruto del modelo. Una
herramienta que cambia algo fuera (una escritura) declara cómo se aprueba; consulta
[MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md) y el ejemplo `write_tools.py` del proyecto.

## 4. Servirlo

Pon el valor de la clave del modelo en tu entorno (nunca en un archivo) y arranca el host de desarrollo:

```bash
export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=sk-ant-...
agentogami dev
```

`agentogami dev`:

- sirve el agente en `http://127.0.0.1:8000`, solo en esta máquina (una dirección pública se rechaza), con su
  referencia de la API en `http://127.0.0.1:8000/api/docs`;
- usa la base de datos que indique `AGENTOGAMI_SECRET_POSTGRES_DSN` cuando está definida; si no, arranca un contenedor
  Postgres desechable (`pgvector/pgvector:pg16`) en `127.0.0.1`, con sus datos en memoria, y lo elimina cuando detienes
  dev;
- ejecuta las migraciones de la base de datos;
- escribe un token local nuevo en `.agentogami/dev-token`, legible solo por ti. El token solo sirve para este proceso
  dev: un host arrancado de cualquier otra forma lo rechaza, y el siguiente arranque de dev escribe uno nuevo.
  `.gitignore` incluye la carpeta.

Otras opciones: `agentogami dev --port 8010` para usar otro puerto. Se detiene con Ctrl+C. No se recarga cuando cambias un
archivo: detenlo y vuelve a arrancarlo.

## 5. Chatear con el agente

En una segunda terminal, en la carpeta del proyecto (con el mismo entorno virtual activo):

```bash
agentogami run
```

```text
you> How far is 42 km in miles?
agent> 42 km is 26.10 miles.
```

`agentogami run` usa las rutas HTTP propias del host con el token de `.agentogami/dev-token`. Cuando una acción espera
aprobación, la muestra y te pregunta; tu respuesta va a la ruta de aprobación del host, igual que la de un revisor. Escribe
`exit` para salir. Para usar otro puerto: `agentogami run --url http://127.0.0.1:8010`.

## Opcional: una respuesta tipada (JSON)

Cuando otro programa lee la respuesta del agente, define su forma en `agent.yaml` como un esquema JSON (Draft 2020-12,
con un objeto en la raíz):

```yaml
output:
  always: true
  schema:
    type: object
    properties:
      km: { type: number }
      miles: { type: number }
    required: [km, miles]
    additionalProperties: false
```

Dile al agente en `prompts/system.md` que responda con ese objeto. Detén dev, vuelve a arrancarlo y pregunta:

```text
you> How far is 10 km in miles?
agent> {"km":10,"miles":6.21}
```

- Una respuesta que es un objeto JSON se comprueba contra el esquema antes de guardarse. Si es incorrecta, vuelve al
  modelo con la lista de problemas, dentro de los tres reintentos de salida de la ejecución.
- Con `always: true`, también se vuelve a pedir una respuesta que no sea un objeto JSON. Omítelo (`false`) para un
  agente que a veces responde con palabras normales.
- Cuando se agotan los reintentos, la ejecución falla y no guarda ninguna respuesta. `agentogami run` muestra
  `the run ended failed (output_invalid)`.
- La respuesta sigue siendo una cadena de texto: el texto JSON. Analízala en tu programa.

## Siguientes pasos

- Ponerlo delante de otras personas: [USE-YOUR-AGENT.md](../../USE-YOUR-AGENT.md).
- Comprobar el proyecto como lo hace la CI: `agentogami check --env dev`.
- Elegir otro modelo u otro proveedor: [PROVIDERS.md](../../PROVIDERS.md).
- Herramientas, aprobaciones y servidores MCP: [MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md).
- Cómo funciona el motor y qué garantiza: [ARCHITECTURE.md](../../ARCHITECTURE.md).
