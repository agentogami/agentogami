---
translation:
  source: a5dc832f660e
  status: "draft, needs a native reader"
---
# Añadir una conexión lista

Para quién: colaboradores que añaden un sistema al que el diseñador puede conectarse · 13 minutos de lectura, más para probarlo

Una persona que crea un agente dice "tiene que reservar en mi Calendly". Si Agentogami ya conoce ese sistema, el diseñador
lo busca, abre una tarjeta con un botón **Iniciar sesión** (o un campo para una clave), y la persona nunca escribe una
dirección ni lee un documento de la API. Ese conocimiento es una **conexión lista**: un pequeño archivo YAML por sistema
en `agentogami/data/connections/`. Para añadir un sistema envías un pull request que contiene ese archivo y nada más. No
hay código del motor por sistema, y todas las entradas se escriben igual.

Esta guía cubre el formato campo por campo, las reglas que sigue cada entrada, las comprobaciones sin conexión, la
comprobación en vivo y qué poner en tu pull request.

## Qué hace hoy una conexión lista

- La herramienta `find_connection` del diseñador encuentra la entrada por su nombre o por otros nombres, y le dice al
  diseñador qué ofrece, cómo la conecta la persona y qué herramientas leen y cuáles cambian datos.
- `record_connection_need` con `catalog: <slug>` abre la tarjeta. La plataforma toma la dirección, el método de inicio de
  sesión y los permisos (scopes) de tu entrada, nunca del modelo.
- Cuando se listan las herramientas, las que tu entrada marca como lecturas se ejecutan sin preguntar, siempre que el
  servidor las siga ofreciendo exactamente como las revisaste (consulta "El digest revisado"). Cualquier otra herramienta
  es una escritura, y cada escritura pregunta antes a la persona.

En esta versión, solo las entradas con `kind: mcp` (el propio servidor MCP remoto de un proveedor, con inicio de sesión o
con una clave) se abren desde el catálogo y se comprueban en vivo. Los otros tipos los acepta el formato y los muestra la
búsqueda, para que el diseñador pueda decirle a la persona qué hacer, y se conectan como se haría sin el catálogo.

## El formato, campo por campo

El esquema JSON es `agentogami/schemas/connection-entry.schema.json`. Una entrada completa:

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
# Its reviewed_digest is what the stand-in server in test_reviewed_digest.py serves; docs/ADDING-A-CONNECTION.md walks
# through it.
catalog_version: 1
slug: example_bookings
name: Example Bookings
also_called: [examplebookings.com, "booking page", scheduling]
what_it_gives: Event types, free slots and bookings.
kind: mcp
reach:
  url: https://mcp.bookings.example.com/mcp
auth:
  type: oauth
scopes:
  read: [bookings.read]
  write: [bookings.write]
tools:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
  read: [list_event_types, get_availability]
  write: [create_booking]
  personal_data: [create_booking]
steps: []
probe: list_event_types
note: >-
  A booking page. list_event_types names the kinds of meeting; get_availability gives the free slots of one kind;
  create_booking books one slot for a named person and asks the client first.
source: https://docs.bookings.example.com/mcp
reviewed: 2026-12-11
```

| Campo | Qué contiene |
|---|---|
| `catalog_version` | Siempre `1`. |
| `slug` | El nombre del archivo sin `.yaml`: letras minúsculas, dígitos y `_`, empezando por una letra, con un máximo de 32 caracteres. También pasa a ser el nombre del servidor conectado. |
| `name` | El nombre del sistema tal como lo escribe la gente. |
| `also_called` | Otros nombres que una persona puede usar: el dominio del proveedor, el nombre de un producto, palabras corrientes ("booking page"). Como máximo 12. |
| `what_it_gives` | Una línea: qué puede leer o hacer el agente con él. |
| `kind` | `mcp` (el servidor MCP remoto del propio proveedor), `http` (una API web), `database` o `email`. |
| `reach.url` | La dirección del servidor del propio proveedor. Para `mcp`, el endpoint MCP remoto. https, un nombre de host público, sin query string. |
| `auth.type` | `oauth`: la persona inicia sesión en la tarjeta; el servidor debe permitir que los clientes se registren solos. `key`: la persona pega una clave en la tarjeta. `oauth_registered`: el servidor necesita una app registrada a mano; todavía no está disponible. |
| `auth.header` | Solo para `key`: la cabecera en la que va la clave (por ejemplo `X-Api-Key`). Omítela para enviar la clave como token bearer. |
| `scopes.read`, `scopes.write` | Los permisos (scopes) del inicio de sesión. Hoy la tarjeta pide solo los de lectura; pide los más pequeños que funcionen. |
| `tools.reviewed_digest` | El digest que imprime la comprobación en vivo. Obligatorio para `mcp`. |
| `tools.read` | Las herramientas que solo leen. Cada una debe leer de verdad y nada más: respondes por ella. |
| `tools.write` | Las herramientas que cambian algo. |
| `tools.personal_data` | Las herramientas que muestran o tocan datos de otras personas (cada una figura también en `read` o en `write`). |
| `steps` | Para `key`: como máximo cinco pasos sencillos que dicen a la persona dónde encontrar la clave. |
| `probe` | Una lectura inofensiva que no recibe ningún argumento y demuestra que la conexión funciona. Debe estar en `tools.read`. |
| `note` | Unas cinco líneas para el agente: para qué sirve el sistema y cómo encajan sus herramientas. Como máximo 600 caracteres. |
| `source` | La página de documentación del proveedor para el servidor o la API. |
| `reviewed` | La fecha de tu comprobación en vivo. |

## Las reglas que sigue cada entrada

1. **El servidor o la API del propio proveedor.** Ningún relé de terceros ni servicio de "todas las apps en uno".
2. **Ningún secreto.** Ninguna clave, token, contraseña ni secreto de cliente en ninguna parte del archivo. Una prueba
   rechaza los valores con forma de secreto.
3. **Una herramienta sin marca de solo lectura es una escritura, y una escritura siempre pregunta a la persona.** Solo
   puedes listar una herramienta en `read` después de comprobar que únicamente lee, y solo mientras las herramientas del
   servidor sigan coincidiendo con tu revisión (la sección siguiente).
4. **El permiso más pequeño.** Primero los permisos de lectura; los de escritura solo cuando un agente necesite cambiar
   algo.
5. **Los datos de otras personas se nombran.** Una herramienta que muestra o cambia registros de otras personas se lista
   en `personal_data`.
6. **El texto del servidor no es fiable.** La plataforma corta cada descripción de herramienta a 1200 caracteres y quita
   las frases con forma de instrucción antes de que el modelo las lea. No copies las descripciones del servidor en
   `note`; escribe con tus propias palabras.

Cada herramienta de `tools` está en exactamente una de las dos listas, `read` o `write`. Todas las direcciones son https y
públicas: ninguna dirección IP, ningún `localhost`, ningún nombre de host privado o interno.

## El digest revisado

Un servidor puede cambiar una herramienta después de que la revisaste: un parámetro nuevo, una descripción nueva, un
comportamiento distinto bajo el mismo nombre. Por eso tu lista `read` solo vale para las herramientas tal como las viste.
La comprobación en vivo calcula el hash del nombre, la descripción y el esquema de entrada de cada herramienta de lectura,
exactamente como los sirve el servidor, e imprime un único digest para todas. Lo pegas en `tools.reviewed_digest`.

Cada vez que el agente de una persona lista las herramientas del servidor, la plataforma vuelve a calcular el hash de las
herramientas de lectura. Si el digest sigue siendo el tuyo, tus lecturas son lecturas. Si alguna herramienta de lectura
cambió o desapareció, todas las herramientas de la entrada vuelven a contar como escrituras (a menos que el propio
servidor la marque como de solo lectura), de modo que cada llamada pregunta a la persona, y se le dice al diseñador que
el servidor ha cambiado desde su revisión. Una herramienta nueva que no está en tu entrada es siempre una escritura.
Añadir herramientas de escritura en el servidor no deshace tu revisión.

Cuando eso ocurra, ejecuta de nuevo la comprobación en vivo, mira qué cambió y envía un pull request con el digest nuevo.

## Ejecutar las comprobaciones sin conexión

Se ejecutan en la suite de pruebas sobre cada entrada, sin red:

```bash
.venv/bin/python -m pytest tests/connections -q
```

Comprueban que cada entrada se interpreta según el formato, que no contiene ningún valor con forma de secreto, que nombra
solo direcciones https públicas, que lista cada herramienta en exactamente una clase y que su probe está entre las
lecturas. La preparación de la suite de pruebas está en `CONTRIBUTING.md`.

Si cambias el propio formato (`agentogami/connections.py`), vuelve a escribir el esquema y súbelo en el commit:

```bash
.venv/bin/python -c "from pathlib import Path; from agentogami.connections import schema_text; Path('agentogami/schemas/connection-entry.schema.json').write_text(schema_text())"
```

## Ejecutar la comprobación en vivo

La comprobación en vivo habla con el servidor del proveedor usando tu propia cuenta de prueba. Es un script y no una
prueba porque la suite de pruebas se mantiene sin conexión.

```bash
# a key entry: the key comes from the environment, never from an argument, and is never printed
CONNECTION_KEY='<your test account key>' .venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml

# a sign-in entry: your browser opens the vendor's sign-in page
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

Ejecuta las comprobaciones sin conexión, inicia sesión con el propio código de inicio de sesión de la plataforma (o con tu
clave), lista las herramientas del servidor, llama al probe e imprime:

- cada herramienta que lista el servidor, la clase que le asigna tu entrada y si el servidor la marca como de solo
  lectura;
- si el probe respondió;
- el `reviewed_digest` de tus herramientas de lectura. En la primera ejecución, comprueba que cada herramienta de lectura
  solo lee, pega el digest en la entrada y ejecuta la comprobación de nuevo. Pasa cuando se sirven todas las herramientas
  listadas, el probe respondió y el digest coincide.

En un inicio de sesión, el navegador vuelve a una dirección de un solo uso en tu máquina (127.0.0.1, en un puerto que
elige el sistema). El token se queda en la memoria del script y nunca se escribe ni se imprime. Usa una cuenta de prueba
sin datos reales de clientes.

## Qué poner en tu pull request

- Solo el archivo de la entrada, `agentogami/data/connections/<slug>.yaml`.
- La salida de la comprobación en vivo (no muestra ninguna clave ni token) y la fecha en que la ejecutaste.
- Una línea por cada herramienta de lectura que diga por qué solo lee, y una línea por cada herramienta de
  `personal_data` que diga de quién son los datos que toca.
- La página de documentación del proveedor para el servidor (la misma que `source`).

Un mantenedor vuelve a ejecutar la comprobación en vivo antes de fusionar.

El ejemplo resuelto de abajo termina con este texto ya rellenado.

## Un ejemplo resuelto

Aquí se recorre una entrada de principio a fin. "Example Bookings" es inventado: no existe, sus direcciones están bajo
`example.com` (reservado para ejemplos), y su archivo vive con las pruebas, en `tests/connections/example_bookings.yaml`,
nunca en `agentogami/data/connections/`. La suite de pruebas sirve sus tres herramientas desde un pequeño servidor de
sustitución en tu propia máquina, así que la salida de abajo es lo que las comprobaciones imprimen de verdad para él. Tu
propia entrada va en `agentogami/data/connections/<slug>.yaml` y se comprueba contra el servidor real del proveedor.

### Qué se puede añadir hoy

Hoy una entrada puede describir un servidor MCP remoto en el que una persona inicia sesión (`auth.type: oauth`) o que
acepta una clave que la persona pega (`auth.type: key`). El diseñador puede encontrar esas entradas y abrir su tarjeta de
conexión, y la comprobación en vivo se ejecuta contra ellas. Otros tipos de conexión (una API web sencilla, un servidor
que necesita un cliente registrado antes con el proveedor, y más) se siguen en los issues públicos del proyecto. Una
entrada de otro tipo la acepta el formato y la muestra la búsqueda del diseñador, pero su tarjeta no se abre desde el
catálogo y la comprobación en vivo no se ejecuta sobre ella.

### 1. Escribir la entrada

Lee la página de documentación del proveedor para su servidor MCP: su dirección, cómo inicia sesión una persona y qué
permisos pide. Después escribe el archivo. Deja `reviewed_digest` por ahora (la comprobación en vivo te lo da en el paso
4); el archivo completo, tal como queda tras el paso 4, es:

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
catalog_version: 1
slug: example_bookings
name: Example Bookings
also_called: [examplebookings.com, "booking page", scheduling]
what_it_gives: Event types, free slots and bookings.
kind: mcp
reach:
  url: https://mcp.bookings.example.com/mcp
auth:
  type: oauth
scopes:
  read: [bookings.read]
  write: [bookings.write]
tools:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
  read: [list_event_types, get_availability]
  write: [create_booking]
  personal_data: [create_booking]
steps: []
probe: list_event_types
note: >-
  A booking page. list_event_types names the kinds of meeting; get_availability gives the free slots of one kind;
  create_booking books one slot for a named person and asks the client first.
source: https://docs.bookings.example.com/mcp
reviewed: 2026-12-11
```

### 2. Decidir si cada herramienta es de lectura o de escritura

Lee la descripción y los parámetros de cada herramienta tal como los sirve el servidor (la comprobación en vivo los
lista). Una herramienta es de lectura solo si llamarla no puede cambiar nada en ninguna parte: no crea, no cambia, no
envía, no reserva, no paga ni borra, y no inicia nada que lo haga. Si no estás seguro, es una escritura; una escritura
solo pregunta a la persona antes de cada llamada, así que el error cuesta un clic, mientras que una lectura equivocada
cuesta un cambio que nadie aprobó.

Para Example Bookings:

- `list_event_types` es una lectura: devuelve los tipos de reunión que se pueden reservar y no recibe parámetros.
- `get_availability` es una lectura: devuelve los huecos libres de un tipo de reunión; su único parámetro solo elige cuál.
- `create_booking` es una escritura: reserva un hueco, lo que cambia el calendario y avisa a la persona reservada.
  Recibe un nombre y una dirección de correo electrónico, así que también figura en `personal_data`.

El probe es una lectura que no necesita parámetros, para que la comprobación pueda llamarla sin nada: aquí,
`list_event_types`.

### 3. Ejecutar las comprobaciones sin conexión

```bash
.venv/bin/python -m pytest tests/connections -q
```

Pasan cuando todas las entradas, la tuya incluida, cumplen el formato y las reglas:

```text
............................................                            [100%]
44 passed in 4.71s
```

(El número crece a medida que se añaden entradas y comprobaciones.) Un fallo nombra la entrada y el problema, por ejemplo
`reach.url is not an https address`.

### 4. Ejecutar la comprobación en vivo y pegar el digest

```bash
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

En la primera ejecución todavía no hay ningún digest que coincida, así que la comprobación imprime el que debes pegar y no
pasa:

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
The read tools as served now hash to the digest below. If you reviewed them (each one only reads), paste it into the entry as tools.reviewed_digest and run the check again:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
NOT PASSED: see above.
```

Comprueba que la lista coincide con tu entrada y que cada herramienta marcada como `read` solo lee de verdad (paso 2).
Después copia el valor de la línea `reviewed_digest:`, con `sha256:` incluido, en `tools.reviewed_digest`, y ejecuta la
comprobación de nuevo:

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
PASSED: paste this output into your pull request.
```

El digest es el mismo en cualquier máquina para las mismas herramientas, así que un mantenedor que ejecute la
comprobación obtiene la misma línea. Si más adelante el proveedor cambia una herramienta de lectura, el digest deja de
coincidir y esas herramientas vuelven a preguntar a la persona hasta que alguien las revise y envíe el digest nuevo.

### 5. Abrir el pull request

El pull request contiene solo el archivo de la entrada. Su texto, rellenado para Example Bookings:

```markdown
Adds the ready connection `example_bookings` (Example Bookings).

Vendor documentation: https://docs.bookings.example.com/mcp

Live check, run on 2026-12-11 with a test account:

    The server lists 3 tool(s):
      create_booking                           write                        no read-only mark
      get_availability                         read                         no read-only mark
      list_event_types                         read                         no read-only mark
    OK: the probe list_event_types answered.
    OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
    PASSED: paste this output into your pull request.

Read tools, and why each only reads:
- list_event_types: returns the kinds of meeting; no parameters, changes nothing.
- get_availability: returns free slots of one kind of meeting; its parameter only picks the kind.

Personal data:
- create_booking: takes the booked person's name and email address.
```

## Siguientes pasos

- ¿Listo para enviarla? Lee [CONTRIBUTING.md](../../../CONTRIBUTING.md) para ver los pasos del pull request.
- Mira cómo usa un agente sus herramientas: [Herramientas gobernadas y MCP](../../MCP-AND-TOOLS.md).
