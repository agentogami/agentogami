---
translation:
  source: f30881f3fed2
  status: "draft, needs a native reader"
---
# Usa tu agente

Para quién: cualquiera cuyo agente esté activo y quiera que personas o software hablen con él · 10 minutos

Un agente activo tiene cuatro puertas. Tú activas cada una, y todas ejecutan el mismo agente gobernado: las mismas herramientas, aprobaciones, presupuestos y límites.

| Puerta | Quién la usa | Qué compartes |
|---|---|---|
| [La página de chat](#1-la-página-de-chat) | Clientes, compañeros | Un enlace |
| [El widget del sitio web](#2-el-widget-del-sitio-web) | Visitantes de tu sitio web | Una línea de HTML |
| [La API](#3-la-api-formato-openai) | Tu propio software | Una URL base y una clave |
| [MCP](#4-mcp) | Apps de IA como Claude, Cursor y VS Code | Una URL de MCP y una clave |

Dónde encuentras cada dirección depende de dónde se ejecuta el agente. Consulta [Direcciones: tu propio servidor o una plataforma alojada](#direcciones-tu-propio-servidor-o-una-plataforma-alojada) al final.

## Antes de empezar

- El agente está **activo**. Publicar es la tarjeta que aparece al final de la creación en Studio.
- Es un **agente de cliente**. Un agente interno es para tu propio personal: no tiene página de chat pública, ni widget, ni claves para desarrolladores.
- El servidor sirve agentes en una dirección pública. Si no lo hace, Studio dice "No está habilitado aquí". Consulta [SELF-HOSTING.md](../../SELF-HOSTING.md).

## 1. La página de chat

La página de chat es una página web para tu agente. Los visitantes no necesitan cuenta.

1. En Studio, abre el agente y ve a **Ajustes → Dónde llega la gente**.
2. Activa el **enlace público**. Studio te pide que lo confirmes, porque cualquiera que tenga el enlace podrá usar el agente y sus chats gastarán tu presupuesto.
3. Pulsa **Copiar enlace** y compártelo.

El enlace termina en `/chat`. Por ejemplo, `https://<your-host>/agents/<agent-slug>/chat` en una plataforma alojada, o `http://<your-host>:8080/chat` en un appliance de agente.

En un appliance de agente no hay Studio. La página de chat está activada cuando el archivo de despliegue del agente declara `public_widget`, y se sirve en la dirección que fijes en `APPLIANCE_PUBLIC_URL`.

Los visitantes tienen un límite por dirección, para que un solo visitante no pueda agotar tu presupuesto. Un appliance permite, desde una misma dirección, 10 sesiones nuevas, 20 mensajes y 30 respuestas completas por minuto. Una plataforma alojada permite 120 llamadas al widget por minuto. Al pasar un límite, la respuesta es `429` con una cabecera `Retry-After`.

## 2. El widget del sitio web

El widget es un botón de chat que se abre en tu propio sitio web. Se dibuja dentro de su propio shadow root, así que los estilos de tu sitio y los del widget no se afectan entre sí.

1. Activa el enlace público, como antes. El widget lo usa.
2. En **Ajustes → Dónde llega la gente**, añade tu sitio web a los **sitios web permitidos**, por ejemplo `https://www.example.com`. Pulsa **Permitir y reiniciar**. Un sitio web que no está en la lista no muestra el chat, y la consola del navegador explica por qué. En un appliance, enumera tus sitios web en `APPLIANCE_WIDGET_ORIGINS`, separados por comas.
3. Copia el fragmento que muestra Studio y pégalo en tus páginas. Tiene esta forma:

```html
<script src="https://<your-host>/agents/<agent-slug>/widget.js" data-key="PUBLIC_KEY" data-host="https://<your-host>/agents/<agent-slug>" async></script>
```

Copia siempre la línea real desde Studio: lleva el `data-key` propio de tu agente. El `data-key` es una clave pública creada para el widget. No es una clave de API y es seguro ponerla en una página. El atributo `data-host` aparece cuando el agente se sirve bajo una ruta, como ocurre en una plataforma alojada.

Si tu sitio web identifica a sus usuarios, el **servidor** del sitio también puede indicar quién es el usuario, para que el widget lo reconozca. Envía `data-user-id`, `data-user-ts` y `data-user-hmac`, firmados con un secreto de identidad que se queda en tu servidor. Nunca calcules esto en el navegador. La función de firma es `sign_identity` en [`agentogami/hosts/delivery_widget.py`](../../../agentogami/hosts/delivery_widget.py).

## 3. La API (formato OpenAI)

Tu software puede hablar con el agente con cualquier cliente de OpenAI. El agente responde en `POST /v1/chat/completions` y se lista a sí mismo en `GET /v1/models`.

### Obtener una clave

1. En Studio, abre **Conecta tu software**. Muestra la lista de tus agentes activos.
2. Elige el agente y pulsa **Crear clave**. Ponle un nombre, como "Sistema de pedidos".
3. Copia la clave. Se muestra **una sola vez**. Guárdala en tu servidor, nunca en un navegador ni en una app.

Una clave de plataforma empieza por `alk_`. Una clave pertenece a un agente. Puedes tener hasta 50 claves activas por agente, y **Revocar** detiene una clave al instante.

El mismo panel muestra la URL base exacta, ejemplos listos para copiar y un botón **Probar conexión**.

### curl

```bash
curl "https://<your-host>/agents/<agent-slug>/v1/chat/completions" \
  -H "Authorization: Bearer $AGENTOGAMI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "agent", "user": "customer-1042",
       "messages": [{"role": "user", "content": "Where is my order 4417?"}]}'
```

### Python

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="https://<your-host>/agents/<agent-slug>/v1",
    api_key=os.environ["AGENTOGAMI_API_KEY"],
)

answer = client.chat.completions.create(
    model="agent",
    user="customer-1042",  # one id per customer
    messages=[{"role": "user", "content": "Where is my order 4417?"}],
)
print(answer.choices[0].message.content)
```

### JavaScript

```javascript
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "https://<your-host>/agents/<agent-slug>/v1",
  apiKey: process.env.AGENTOGAMI_API_KEY,
});

const answer = await client.chat.completions.create({
  model: "agent",
  user: "customer-1042", // one id per customer
  messages: [{ role: "user", content: "Where is my order 4417?" }],
});
console.log(answer.choices[0].message.content);
```

### Cómo lee el agente tu petición

- **El agente guarda la conversación.** Envía solo el mensaje nuevo. El agente ya tiene los turnos anteriores, así que usa únicamente el último mensaje `user` de cada petición.
- **Envía `user` para cada uno de tus clientes.** Una clave representa a todo tu sistema. La conversación se identifica con la clave y el campo `user` (o la cabecera `X-Agentogami-Session`). Sin él, dos clientes que empiezan ambos con "Hola" comparten una misma conversación.
- **El nombre de `model` se ignora.** El agente responde como él mismo. `GET /v1/models` muestra su nombre.
- **`tools`, `functions` y un `n` distinto de 1 se rechazan** con `400`. Las herramientas del agente forman parte del agente, no de la petición.
- **El streaming funciona.** Pon `stream: true`.
- **Fuentes.** Cada respuesta lleva `x_agentogami.citations`, una lista de `{title, url}`.

### Respuestas lentas y aprobaciones

Una respuesta nunca se pierde, y la API nunca responde con un 5xx solo porque sea lenta.

- **Una respuesta lenta** devuelve `202` con una frase fija de "sigue trabajando" y `x_agentogami: {run_id, status: "working"}`. La ejecución continúa. Lee el resultado más tarde con `GET /agents/<agent-slug>/v1/runs/<run_id>` y la misma clave.
- **Una escritura que necesita aprobación** devuelve `200` con `x_agentogami: {run_id, status: "waiting_approval"}`. Una persona la aprueba en Studio. Quien llama, y el modelo, nunca pueden aprobarla. Después, lee la ejecución por su id.

### Límites

Estos son los límites de una plataforma alojada. Todos son por clave y se cuentan en una ventana deslizante de un minuto. Consulta [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md), "Developer platform".

| Límite | Valor |
|---|---|
| Preguntas que inician una ejecución | 30 por minuto |
| Peticiones de cualquier tipo | 120 por minuto |
| Respuestas que se escriben a la vez | 4 |
| Claves activas por agente | 50 |
| Claves incorrectas por dirección | 10 por minuto, luego `429` |

### Errores

Los errores usan el formato de error de OpenAI: `{"error": {"message", "type", "code"}}`.

| Estado | Código | Qué hacer |
|---|---|---|
| `401` | `invalid_api_key` | La clave es incorrecta, está revocada o pertenece a otro agente. La respuesta nunca dice cuál de los tres. |
| `400` | `unsupported_parameter` | Quita `tools`, `functions` o `n`. |
| `403` | `internal_agent` | Un agente interno no admite claves de desarrollador. |
| `409` | `session_busy` | El agente todavía está escribiendo la respuesta a esta conversación. Espera a la ejecución indicada en `x_agentogami.run_id`. |
| `429` | `rate_limit_exceeded`, `too_many_concurrent_runs`, `agent_busy` | Espera el número de segundos de la cabecera `Retry-After` y vuelve a intentarlo. |
| `503` | `agent_unavailable` | El agente no está sirviendo ahora, por ejemplo mientras se reinicia. `Retry-After` indica cuándo volver a intentarlo. |

Un `429` de una plataforma alojada también lleva `X-RateLimit-Limit`, `X-RateLimit-Remaining` y `X-RateLimit-Reset`.

## 4. MCP

MCP permite que una app de IA como Claude, Cursor o VS Code haga preguntas a tu agente. El agente sirve un servidor MCP **HTTP streamable** sin estado.

- **Dirección:** `https://<your-host>/agents/<agent-slug>/mcp` en una plataforma alojada, o `/mcp` en un agente individual.
- **Clave:** la misma que la de la API, enviada como `Authorization: Bearer <key>`.
- **Herramientas:** `ask(message, conversation_id?)` envía un mensaje y devuelve la respuesta con sus fuentes. `get_run(run_id, wait_s?)` consulta una ejecución que seguía en curso.
- **Recurso:** `agent://card` describe el agente.
- **Gobernado:** un cliente MCP nunca puede aprobar una escritura. Una escritura espera a una persona en Studio.

El panel Conecta muestra la URL de MCP y un ejemplo listo para cada app. Si MCP todavía no está activado para un agente, detén el agente y vuelve a iniciarlo una vez.

### Claude Code

```bash
claude mcp add --transport http --scope project my-agent \
  'https://<your-host>/agents/<agent-slug>/mcp' \
  --header 'Authorization: Bearer ${AGENTOGAMI_API_KEY}'
```

Las comillas simples son importantes: Claude Code guarda en `.mcp.json` el nombre de la variable, no la clave.

### Cursor

Guarda esto como `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "my-agent": {
      "url": "https://<your-host>/agents/<agent-slug>/mcp",
      "headers": { "Authorization": "Bearer ${env:AGENTOGAMI_API_KEY}" }
    }
  }
}
```

El panel Conecta también tiene ejemplos para Claude Desktop, VS Code, Windsurf y Python.

### Límites de MCP

- `ask` inicia una ejecución, así que cuenta para las 30 ejecuciones por minuto de la clave.
- `ask` espera hasta 50 segundos la respuesta. Pasado ese tiempo devuelve `status: working` con un `run_id`. Usa `get_run` con `wait_s` (de 0 a 60 segundos) para esperarla.
- Una petición del navegador desde otro sitio web se rechaza con `403`.

## Direcciones: tu propio servidor o una plataforma alojada

| Dónde se ejecuta el agente | Página de chat | Widget | API y MCP | Claves |
|---|---|---|---|---|
| **Una plataforma con Studio** (alojada, o la tuya con Publicar configurado) | `https://<host>/agents/<slug>/chat` | `https://<host>/agents/<slug>/widget.js` | `https://<host>/agents/<slug>/v1` y `/mcp` | `alk_...`, creadas en **Conecta tu software** |
| **Un appliance de agente** (un agente, un contenedor) | `http://<host>:8080/chat` | `http://<host>:8080/widget.js` | `http://<host>:8080/v1` y `/mcp` | `ak_...`, creadas por el propietario en la consola, en `/console` |

- **`<slug>` es la palabra que forma la dirección pública del agente.** Es el nombre del agente más seis caracteres aleatorios. Studio la muestra. No es secreta y no da acceso: cada llamada a la API sigue necesitando una clave.
- **Ejecútalo tú mismo.** El stack de Docker Compose por defecto ejecuta Studio y el diseñador. Studio dice entonces "No está habilitado aquí" para las claves hasta que el operador fija `AGENTOGAMI_SECRET_DEVELOPER_GATEWAY` y `AGENTOGAMI_PUBLIC_URL` y ejecuta el desplegador de Publicar. Consulta [SELF-HOSTING.md](../../SELF-HOSTING.md). Para servir un solo agente sin nada de eso, empaquétalo como appliance: [`deploy/appliance/README.md`](../../../deploy/appliance/README.md).
- **Usa una plataforma alojada.** Studio muestra las direcciones exactas en el panel Conecta del agente.
- **Detrás de un proxy inverso.** Pon `AGENTOGAMI_TRUST_PROXY=1` solo cuando el proxy sobrescriba `X-Forwarded-For`. Sin eso, los límites de los visitantes no pueden distinguir unos visitantes de otros, y la puerta de chat público de la plataforma se queda cerrada.

## Cerrar una puerta

| Puerta | Cómo cerrarla |
|---|---|
| Página de chat y widget | **Ajustes → Dónde llega la gente → Desactivar el enlace público.** Se detienen las dos a la vez. En un appliance, el canal de chat viene del archivo de despliegue del agente (`public_widget`): consulta "The chat channel" en [`deploy/appliance/README.md`](../../../deploy/appliance/README.md). |
| Widget en un sitio web | Quita el sitio web de los sitios web permitidos. |
| API y MCP | **Revoca** la clave en **Conecta tu software**. La revocación es inmediata. En un appliance, el propietario la revoca en la consola. |
| Todo | **Detén** el agente en Studio. Sus datos se conservan. |

## Siguientes pasos

- [Autoalojamiento](../../SELF-HOSTING.md): ajustes de producción, inicio de sesión del equipo y el appliance.
- [Escribir herramientas gobernadas y MCP](../../MCP-AND-TOOLS.md): qué puede hacer el agente cuando la gente llega a él.
- [Parámetros de referencia](../../REFERENCE-PARAMETERS.md): cada límite y de dónde sale.
