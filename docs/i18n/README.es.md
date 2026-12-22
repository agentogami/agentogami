<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="56">
  </picture>
</p>

> Esta traducción es un borrador; una persona nativa aún no la ha revisado. El README en inglés es la referencia.
<!-- translation: source=535f325174c3, status="draft, needs a native reader" -->

<h3 align="center">Describe el trabajo. Agentogami construye, prueba y ejecuta el agente de IA para tu negocio.</h3>

<p align="center">
  Un diseñador de IA te entrevista, crea el agente, lo prueba y lo publica como una página de chat, un widget para tu sitio web, una API y un servidor MCP.<br>
  Las aprobaciones, los límites de gasto y los secretos los hace cumplir el motor, no se dejan al modelo.
</p>

<p align="center">
  <a href="https://app.agentogami.com"><b>Prueba Agentogami Cloud</b></a> ·
  <a href="#inicio-rápido"><b>Autoalojamiento con Docker</b></a> ·
  <a href="https://agentogami.github.io/agentogami/es/"><b>Documentación</b></a>
</p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-4F46E5.svg" alt="Licencia: Apache 2.0"></a>
  <a href="https://github.com/agentogami/agentogami/actions/workflows/ci.yml"><img src="https://github.com/agentogami/agentogami/actions/workflows/ci.yml/badge.svg" alt="Estado de CI"></a>
  <a href="https://github.com/agentogami/agentogami/discussions"><img src="https://img.shields.io/badge/GitHub-Discussions-4F46E5.svg?logo=github" alt="Debates de GitHub"></a>
  <!-- owner: replace DISCORD_INVITE_URL with the server's invite link -->
  <a href="DISCORD_INVITE_URL"><img src="https://img.shields.io/badge/chat-Discord-5865F2.svg?logo=discord&logoColor=white" alt="Discord"></a>
</p>

<p align="center"><sub>
  <a href="../../README.md">English</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.fr.md">Français</a> ·
  <b>Español</b> ·
  <a href="README.ar.md">العربية</a>&lrm; ·
  <a href="README.fa.md">فارسی</a>&lrm; ·
  <a href="README.de.md">Deutsch</a>
</sub></p>

<p align="center">
  <img src="../assets/screenshots/studio-designer.png" alt="Studio: el diseñador ha creado un agente de ayuda para una floristería, 16 de 17 preguntas de prueba superadas, y está listo para publicarse" width="100%">
  <br><sub>Hablas con el diseñador a la izquierda. Crea el agente, ejecuta una autoprueba y muestra el informe a la derecha. Tú decides cuándo se publica.</sub>
</p>

## Inicio rápido

Necesitas Docker y una clave de modelo, por ejemplo de [OpenRouter](https://openrouter.ai).

**1. Descarga el código**

```bash
git clone https://github.com/agentogami/agentogami.git && cd agentogami
```

**2. Arráncalo**

```bash
docker compose up -d --wait
```

Esto arranca Studio, el diseñador, PostgreSQL y el servicio de publicación, y vuelve cuando Studio responde. Usa la imagen ya preparada, o la construye desde tu copia si no puede descargarla. ¿Has cambiado el código? Ejecuta `docker compose up --build -d --wait`.

**3. Abre Studio y añade tu clave**

Abre <http://127.0.0.1:8080> e inicia sesión con el token `agm-local-dev-token`. Abre **Operador → Modelos y claves** y añade tu clave de modelo: el diseñador la usa en el acto, sin reiniciar. Después describe en el cuadro el agente que quieres, y el diseñador se encarga del resto. Cuando esté creado, pulsa **Publicar** y Studio muestra su página de chat, por ejemplo <http://127.0.0.1:8100/chat>.

¿El puerto 8080 está ocupado? Define `STUDIO_PORT=8090` en un archivo `.env` (copia [`.env.example`](../../.env.example)) y abre el puerto 8090. Antes de compartir el servidor, define también tu propio `STUDIO_ACCESS_TOKEN` en ese archivo. Las claves, el límite de gasto del primer día y la publicación se explican en [Autoalojamiento](https://agentogami.github.io/agentogami/es/self-hosting/). Las otras configuraciones de modelos y el entorno de desarrollo están en la [guía de inicio rápido](https://agentogami.github.io/agentogami/es/quickstart/).

## Qué obtienes

| | | |
|---|---|---|
| **Un diseñador que construye por ti**<br>Te pregunta por tu negocio y después escribe el agente, su conocimiento y sus preguntas de prueba. Pídele cambios con tus propias palabras. | **Una autoprueba antes de publicar**<br>El diseñador ejecuta el agente con sus preguntas de prueba y te muestra el informe. Publicar lo decides tú, con un clic. | **Cuatro formas de llegar a un agente activo**<br>Una página de chat para compartir, un widget para tu sitio web, una API al estilo OpenAI y un servidor MCP para Claude, Cursor o VS Code. |
| **Aprobaciones para las acciones**<br>Una acción que cambia algo espera hasta que una persona aprueba los argumentos exactos. Si cambia un argumento, hace falta una nueva aprobación. | **Límites de gasto**<br>Cada llamada a un modelo se comprueba contra un presupuesto antes de enviarse. Cada agente tiene un límite diario y un límite por respuesta. | **Conocimiento de tu sitio y de tus archivos**<br>Las páginas web y los documentos (PDF, Word, texto) se convierten en conocimiento que se puede buscar, y las respuestas citan sus fuentes. |
| **Habilidades en formato abierto**<br>Enseña a un agente un trabajo con una carpeta de texto en formato Agent Skills. Una habilidad se comprueba y se fija por su hash, y nunca concede una herramienta. | **Cualquier proveedor de modelos**<br>Anthropic, OpenAI, OpenRouter, Gemini, o un modelo local con Ollama, vLLM o LM Studio. Un solo gateway gestiona los reintentos y los respaldos. | **Los secretos siguen siendo secretos**<br>Las claves se guardan cifradas. Los prompts, los registros y las exportaciones contienen una referencia a una clave, nunca su valor. |

## Míralo en acción

<table>
  <tr>
    <td width="50%"><img src="../assets/screenshots/studio-use-your-agent.png" alt="Studio: la página de chat, el widget del sitio web, la API y MCP de un agente activo, cada uno con su dirección y sus límites"></td>
    <td width="50%"><img src="../assets/screenshots/public-chat.png" alt="La página de chat pública de un agente activo respondiendo la pregunta de un cliente"></td>
  </tr>
  <tr>
    <td><sub><b>Usa tu agente.</b> Todas las formas de llegar a un agente activo, con su dirección y sus límites, en una sola página.</sub></td>
    <td><sub><b>La página de chat.</b> Lo que ven tus clientes. No necesitan cuenta.</sub></td>
  </tr>
</table>

## Cómo se compara

Cada enfoque sirve para un trabajo distinto. Así encaja Agentogami.

| | Qué haces | Encaja cuando |
|---|---|---|
| **Construirlo a mano** (un framework de agentes y tu propio código) | Escribes el bucle del agente, las herramientas, las pruebas, el alojamiento y las barreras de seguridad. | Quieres control total y tienes ingenieros para ello. Agentogami se ejecuta sobre [PydanticAI](https://ai.pydantic.dev/), y aun así puedes [escribir tus propias herramientas](https://agentogami.github.io/agentogami/es/mcp-and-tools/) en Python. |
| **Herramientas de flujos de trabajo** (al estilo n8n) | Dibujas el proceso en un lienzo, nodo a nodo, y conectas muchas apps. | Los pasos se conocen de antemano y el trabajo consiste en mover datos entre sistemas. |
| **Constructores de apps** (al estilo Dify) | Montas prompts, conocimiento y flujos en un constructor visual, y después pruebas y publicas. | Quieres dar forma tú a cada parte de la app. |
| **Agentogami** | Describes el trabajo en una conversación. El diseñador construye y prueba el agente, y el motor hace cumplir las aprobaciones, los límites de gasto y los secretos. | Quieres un agente que funcione y esté gobernado para un trabajo concreto de tu negocio, sin diseñarlo tú. |

## Cómo funciona

```mermaid
flowchart LR
    you(["Tú"]) --> brain["El diseñador<br/>te entrevista"]
    brain --> build["Crear"]
    build --> test["Autoprueba"]
    test --> live["Publicar<br/>(tu clic)"]
    live --> chat["Página de chat"]
    live --> widget["Widget del sitio web"]
    live --> api["API al estilo OpenAI"]
    live --> mcp["MCP"]

    subgraph kernel["Motor gobernado"]
        direction LR
        gw["Gateway<br/>modelos, presupuestos, reintentos"]
        dp["Dispatch<br/>herramientas, permisos, aprobaciones"]
        db[("PostgreSQL<br/>un único escritor por tabla")]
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

Cada llamada a un modelo pasa por un único gateway, y cada llamada a una herramienta, por Dispatch, que comprueba los permisos, los presupuestos y las aprobaciones, y registra la llamada. El diseñador puede crear un agente, pero no puede aprobar su propio trabajo. Más información en [Cómo funciona un agente](https://agentogami.github.io/agentogami/es/how-an-agent-works/) y [Arquitectura](https://agentogami.github.io/agentogami/es/architecture/).

## Usa tu agente desde código

Un agente activo habla el formato de chat de OpenAI, así que sirve cualquier cliente de OpenAI:

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://<your-host>/agents/<agent-slug>/v1", api_key=os.environ["AGENTOGAMI_API_KEY"])
reply = client.chat.completions.create(model="agent", messages=[{"role": "user", "content": "Where is my order 4417?"}])
print(reply.choices[0].message.content)
```

Studio muestra la dirección exacta y crea la clave. El widget, MCP, los límites y los errores están en [Usa tu agente](https://agentogami.github.io/agentogami/es/use-your-agent/).

## Formas de ejecutarlo

- **Agentogami Cloud.** El servicio alojado en [app.agentogami.com](https://app.agentogami.com). No hay nada que instalar.
- **Autoalojamiento con Docker Compose.** Studio, el diseñador y PostgreSQL en tu equipo o en tu servidor, como en el [inicio rápido](#inicio-rápido). Los ajustes de producción y el inicio de sesión de equipo están en [Autoalojamiento](https://agentogami.github.io/agentogami/es/self-hosting/).
- **Un agente, un contenedor.** Empaqueta un agente ya construido, con su página de chat, su API y su servidor MCP, como [un único contenedor](https://agentogami.github.io/agentogami/es/self-hosting/).
- **Desde código.** [Tu primer agente](https://agentogami.github.io/agentogami/es/first-agent/) crea uno desde la línea de comandos en cinco pasos, y [`examples/`](../../examples) tiene cinco agentes pequeños para leer y ejecutar.

## Documentación

La [web de documentación](https://agentogami.github.io/agentogami/es/) tiene todas las guías. Las mismas páginas están en [`docs/`](../README.md).

| Empieza aquí | Ponlo en marcha | Amplíalo | Entiéndelo |
|---|---|---|---|
| [Inicio rápido](https://agentogami.github.io/agentogami/es/quickstart/) | [Autoalojamiento](https://agentogami.github.io/agentogami/es/self-hosting/) | [Herramientas y MCP](https://agentogami.github.io/agentogami/es/mcp-and-tools/) | [Cómo funciona un agente](https://agentogami.github.io/agentogami/es/how-an-agent-works/) |
| [Tu primer agente](https://agentogami.github.io/agentogami/es/first-agent/) | [Proveedores de modelos](https://agentogami.github.io/agentogami/es/providers/) | [Añadir una conexión](https://agentogami.github.io/agentogami/es/adding-a-connection/) | [Arquitectura](https://agentogami.github.io/agentogami/es/architecture/) |
| [Usa tu agente](https://agentogami.github.io/agentogami/es/use-your-agent/) | | [Añadir una habilidad](https://agentogami.github.io/agentogami/es/adding-a-skill/) | [Parámetros de referencia](../REFERENCE-PARAMETERS.md) |

## Comunidad

- **[Debates de GitHub](https://github.com/agentogami/agentogami/discussions)**: pregunta en [Preguntas y respuestas](https://github.com/agentogami/agentogami/discussions/categories/q-a), propón algo en [Ideas](https://github.com/agentogami/agentogami/discussions/categories/ideas) y comparte el agente que creaste en [Muestra y cuenta](https://github.com/agentogami/agentogami/discussions/categories/show-and-tell).
- **[Discord](DISCORD_INVITE_URL)**: conversa con otros constructores y con los mantenedores. <!-- owner: replace DISCORD_INVITE_URL -->
- **[Issues](https://github.com/agentogami/agentogami/issues)**: un error que puedes reproducir, con los pasos.
- **Seguridad**: informa de una vulnerabilidad en privado, nunca en un issue público. Consulta [SECURITY.md](../../SECURITY.md).

Cómo hacer una buena pregunta y cómo compartir tu trabajo: [COMMUNITY.md](../../COMMUNITY.md). Todas las personas que participan siguen el [Código de conducta](../../CODE_OF_CONDUCT.md).

## Contribuir

Las contribuciones son bienvenidas, y la mayoría no necesita conocer el motor:

- **Una primera contribución.** Elige un [good first issue](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22) y di en un comentario que te encargas.
- **Una habilidad.** Una carpeta de texto que enseña a un agente un trabajo. Consulta [Añadir una habilidad](https://agentogami.github.io/agentogami/es/adding-a-skill/).
- **Una conexión.** Un pequeño archivo YAML que enseña al diseñador un sistema externo. Consulta [Añadir una conexión](https://agentogami.github.io/agentogami/es/adding-a-connection/).
- **Una traducción.** Issues con la etiqueta [`i18n`](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3Ai18n).

[CONTRIBUTING.md](../../CONTRIBUTING.md) te lleva de un clon a un pull request en cinco pasos, y [AGENTS.md](../../AGENTS.md) recoge las reglas que sigue cada cambio.

## Licencia

[Licencia Apache 2.0](../../LICENSE). Consulta también [NOTICE](../../NOTICE) y [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md).
«Agentogami» y las marcas origami de Agentogami son marcas de Alex Mofidi y no se conceden con la licencia Apache-2.0.
