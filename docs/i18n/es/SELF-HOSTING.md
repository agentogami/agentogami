---
translation:
  source: 53cb84fcc381
  status: "draft, needs a native reader"
---
# Autoalojamiento

Para quién: personas que ejecutan Agentogami en su propio servidor · 12 minutos

Agentogami admite dos formas de autoalojamiento:

1. **Conjunto completo de Studio y Brain ([`docker-compose.yml`](../../../docker-compose.yml)):** ejecuta PostgreSQL (`pgvector`), OCR, las migraciones de la base de datos, la interfaz de Studio, el Brain residente y el servicio de publicación, para que tu equipo pueda diseñar, probar, aprobar, publicar y gestionar agentes desde el navegador.
2. **Appliance de agente en un solo contenedor ([`deploy/appliance/`](../../../deploy/appliance/README.md)):** empaqueta **un** agente creado y aprobado (`agent.yaml` + herramientas personalizadas + índice de conocimiento incrustado + interfaz de chat web + API `/v1` + endpoint `/mcp`) en un único contenedor autocontenido, para entornos sin conexión o despliegues por departamento.

---

## 1. Ejecutar la plataforma completa en producción

**Versión de Docker.** Con Docker Engine 25 o posterior, un agente servido arranca más rápido, porque sus comprobaciones de estado se sondean cada segundo mientras arranca. Las versiones anteriores funcionan igual, con una espera más larga: el servicio de publicación lee la versión de su servidor Docker y usa las comprobaciones más rápidas solo desde la 25.

### Arquitectura

```text
Internet / Tailscale / Corporate VPN
          │
   Reverse Proxy (TLS: Caddy / Nginx / Cloudflare Tunnel)
          │  (forwards X-Forwarded-For when AGENTOGAMI_TRUST_PROXY=1)
          ▼
   ┌─────────────────────────────────────────────────────┐
   │  app (Agentogami Host + Studio UI, port 8000,       │
   │       non-root uid 10001)                           │
   └──────────┬──────────────────────────┬───────────────┘
              │                          │
              ▼                          ▼
   ┌──────────────────────┐   ┌──────────────────────────┐
   │ postgres             │   │ ocr                      │
   │ (pgvector:pg16)      │   │ (Tesseract + PDFium,     │
   │ forward-only schema  │   │  no outbound network)    │
   └──────────────────────┘   └──────────────────────────┘

   app ──(spool: requests, state)──> golive (Go live deployer, Docker socket)
                                        │ docker compose, one project per live agent
                                        ▼
                          live agent: app + postgres + chat page on 127.0.0.1:81xx
```

### Imagen preparada

`docker compose up -d --wait` descarga `ghcr.io/agentogami/agentogami` (la aplicación, que también ejecuta las migraciones y el servicio de publicación) y `ghcr.io/agentogami/agentogami-ocr`. Si no puede descargar una imagen, la construye desde tu copia. Las imágenes las construye [`.github/workflows/image.yml`](../../../.github/workflows/image.yml) para `linux/amd64`: `latest` desde `main`, y `1.2.3` y `1.2` desde la versión etiquetada `v1.2.3`. En otra plataforma, Compose las construye en tu equipo.

| Quieres | Haz esto |
|---|---|
| Una versión fija | `AGENTOGAMI_VERSION=1.2.3` en `.env` |
| La imagen más reciente | `docker compose pull`, y después `docker compose up -d --wait` |
| Tus propios cambios en el código | `docker compose up --build -d --wait` (construye y etiqueta tu copia con el mismo nombre) |

Las imágenes no contienen ningún secreto. Las claves llegan a un contenedor solo cuando se ejecuta, desde `.env` o desde el área de Operador de Studio.

### Lista de comprobación de endurecimiento para producción

| Ajuste | Valor recomendado | Por qué |
|---|---|---|
| **Dirección de escucha** | `STUDIO_BIND=127.0.0.1` detrás de un proxy inverso con TLS | Nunca expongas HTTP sin cifrar directamente en `0.0.0.0` sobre una interfaz pública. |
| **Confianza en el proxy** | `AGENTOGAMI_TRUST_PROXY=1` (solo detrás de un proxy que elimine el `X-Forwarded-For` falsificado) | Hace que los límites por IP del inicio de sesión y del chat público lean la IP real del cliente, y no la del proxy. |
| **Token de acceso** | `STUDIO_ACCESS_TOKEN` con 32 o más caracteres aleatorios hex o base64 | La validación al arrancar rechaza los tokens cortos o de marcador de posición (`MIN_TOKEN_CHARS = 16`). |
| **Inicio de sesión con Google (opcional)** | Configura `identity.google` en `deploy/prod.yaml` con `public_origin: https://...`, y define `GOOGLE_CLIENT_ID` y `GOOGLE_CLIENT_SECRET` (si ambos están vacíos, está desactivado) | Usa cookies de flujo OIDC firmadas con HMAC, de un solo uso y con prefijo `__Host-`, con comprobaciones estrictas de `azp`, `iat` y `nonce`. |
| **Copias de seguridad y actualizaciones de la base de datos** | `pg_dump -Fc` antes de `agentogami migrate` | Las migraciones solo avanzan (nada de `alembic downgrade`): las aplicaciones antiguas siguen siendo compatibles con los esquemas aditivos, así que volver atrás es seguro. |
| **Módulos generados entre actualizaciones** | Conserva cada carpeta `src/agentogami_*` de la carpeta del cliente cuando la reemplaces por la copia de una versión nueva | El motor guarda allí las consultas aprobadas, los conectores, las herramientas diseñadas y los servidores MCP conectados de un agente construido. Cada uno lleva el nombre de su hash de contenido y se comprueba en cada arranque, así que si falta uno tras una actualización, el agente se rechaza (el registro indica el módulo y la comprobación). |
| **Aislamiento del socket del sandbox** | Activa [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml) solo en servidores de compilación dedicados | Mantiene `/var/run/docker.sock` sin montar en los servidores que solo ejecutan agentes de lectura o de API, sin ejecución de código. |
| **Límite diario de los agentes diseñados** | `AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT` sin definir (5 al día, en la moneda de presupuesto del archivo de despliegue), o una cantidad positiva como `20.00` | El límite de gasto diario que recibe un agente cuyo diseño no indica ninguno. Está sujeto a `budget.per_deployment_day` del archivo de despliegue, que sigue siendo el máximo que cualquiera puede fijar; un valor no válido impide el arranque. Cuando un agente activo gasta su límite en un día (UTC), deja de responder hasta el día siguiente. |


### Claves de modelo y presupuesto del primer día

Una clave de proveedor que dejas vacía en `.env` llega al servidor como el marcador de posición del archivo de Compose (`local-compose-set-<provider>-api-key`), que ningún proveedor acepta. El host escribe entonces una línea por cada una de esas claves al arrancar, con el nombre de su variable; la página de Modelos de Studio indica que los modelos de este servidor no están configurados, y un turno que falla por ello también nombra la variable. Define la clave de una de estas dos formas: en Studio, en Operador > Modelos y claves (el token de acceso es el operador del despliegue; la clave se aplica desde la siguiente petición al modelo, sin reiniciar), o en `.env`, y después ejecuta `docker compose up -d`. Las claves que añades en Modelos > Tus propias claves pertenecen a tu espacio de trabajo y son para los modelos de tus propios agentes: el diseñador usa la clave del servidor. En el preajuste de OpenRouter, la cuenta del token de acceso (`brain`) tiene el plan de pago, de 50 USD al día, así que el propietario del servidor no está sujeto al límite de prueba de 2 USD que se aplica a otros inicios de sesión.

### Inicio de sesión en equipo: colaboradores y miembros

Por defecto, un token de acceso compartido inicia sesión en Studio. Para que tus compañeros inicien sesión con su propia cuenta, activa el inicio de sesión con Google para el propietario y deja que el propietario invite a personas. Se pueden invitar dos roles:

- **Colaborador:** trabaja con los agentes de la cuenta como lo hace el propietario: los diseña, crea, prueba, conecta herramientas, gestiona webhooks, cambia el modelo de un agente, lo publica o lo detiene. Un colaborador ve todo en los agentes de la cuenta (sus archivos, especificación, conocimiento y conversaciones), pero no puede eliminar un agente, exportar o descargar su paquete para ejecutarlo en otro lugar, crear claves de desarrollador, cambiar claves de proveedores o valores predeterminados de proveedores, invitar o eliminar personas, ni usar la facturación. Cualquier otra ruta responde 403 `owner_only` a un colaborador, incluidas las rutas añadidas más tarde y las rutas de plugins del host que no lo indiquen.
- **Miembro:** conversa con los agentes activos del equipo de la cuenta y con nada más.

El inicio de sesión con Google solo está activo cuando `GOOGLE_CLIENT_ID` y `GOOGLE_CLIENT_SECRET` están definidos los dos. Si ambos están vacíos (el valor por defecto), está desactivado, aunque el archivo de despliegue incluido tenga una sección `identity.google`: el host escribe una línea que lo indica, Studio muestra el inicio de sesión con token y no muestra ningún botón de Google, y el token es el único inicio de sesión. El token hace entonces también lo que, con Google activo, solo puede hacer un administrador de Google, como guardar claves de proveedores en el área de Operador. Si solo se define una de las dos, o un valor es un marcador de posición o es demasiado corto, el host se niega a arrancar, para que un entorno de producción a medio configurar o con una errata nunca pierda en silencio el inicio de sesión con Google.

Pasos:

1. Crea un cliente OAuth de Google (tipo «Aplicación web») con la dirección de redirección `https://<tu dirección>/api/auth/google/callback`. Pon su id y su secreto en `.env` como `GOOGLE_CLIENT_ID` y `GOOGLE_CLIENT_SECRET`.
2. En tu archivo de despliegue (`prod.yaml` en `AGENTOGAMI_DEPLOY_DIR`), define `identity.google.public_origin` con tu dirección, tal como la muestra el navegador (`https://studio.example.com`). Deja en `identity.google.allow` una sola entrada, la del propietario, con **el mismo `account`, `user`, `scopes`, `roles` y `client_staff` que el token de `identity.tokens`**. Así, el propietario inicia sesión en la cuenta que creó el token y conserva todos los agentes creados con el token hasta ese momento.
3. Elimina `identity.google.invite_grant`, salvo que el panel de administración también deba invitar a personas a cuentas separadas propias.
4. No actives el registro abierto (deja `AGENTOGAMI_GOOGLE_OPEN_SIGNUP` sin definir).
5. En `.env`, define `AGENTOGAMI_TEAM_INVITES=1`. Si estás detrás de nginx, Caddy u otro proxy que sobrescriba `X-Forwarded-For`, define también `AGENTOGAMI_TRUST_PROXY=1`.
6. Reinicia (`docker compose up -d`), inicia sesión con la dirección de Google del propietario e invita a personas en **Ajustes → Equipo**, como colaboradores o como miembros.

El token sigue funcionando y actúa como el propietario.

Límites de esta versión:

- **Una conversación de Inicio por cuenta.** El propietario y los colaboradores comparten la conversación de Inicio con el diseñador; las conversaciones separadas por persona no están en esta versión.
- **Los registros indican la cuenta.** Los agentes, las ejecuciones y los cambios pertenecen a la cuenta. Qué persona hizo un cambio consta en el registro del host (`team: request account=... person=... role=... <METHOD> <route>`), no en los registros de la cuenta.
- **Cuando se elimina un colaborador**, todo lo que creó sigue siendo de la cuenta, y sus pestañas abiertas de Studio se detienen en 15 segundos. Podría conservar lo que se le mostró o lo que creó fuera de Studio: un secreto de firma de un webhook (rótalo), un enlace que invita a alguien a introducir una credencial (caduca a las 24 horas) y las conexiones en las que inició sesión con su propia cuenta (elimínalas en Conexiones).
- Una cuenta cuyo propietario inicia sesión con más de una identidad no puede tener colaboradores.

### Acceso QA para las comprobaciones automáticas de los roles del equipo

Esto sirve para una sola cosa: permitir que las comprobaciones automáticas del operador (un script, una ejecución de Playwright) inicien sesión como propietario, colaborador y miembro, para probar los roles del equipo sin cuentas reales de Google. **No lo incluyas en un despliegue que no lo necesite.** Sin `qa_people` en el archivo de despliegue, la ruta de abajo no existe.

Una persona QA no es un tipo nuevo de cuenta. La vía QA solo sustituye la respuesta de Google: el secreto indica una dirección, y esa dirección pasa después por la misma admisión que un inicio de sesión con Google (la lista de permitidos, una invitación del propietario de la cuenta, o se rechaza), y recibe la misma sesión de Studio. Su rol viene de los registros del equipo, nunca de la petición, y la puerta de colaborador se aplica a ella exactamente igual que a un colaborador de Google.

1. Añade `qa_people` al archivo de despliegue solo cuando una versión que lo admita esté desplegada y estable, nunca en el mismo despliegue que la actualización: la versión anterior rechaza un archivo de despliegue con un campo que no conoce, así que volver atrás no arrancaría.
2. Elige direcciones de un dominio de nivel superior reservado (`.test`, `.example`, `.invalid` o `.localhost`). Ninguna cuenta de Google puede tener esas direcciones, así que un secreto QA nunca puede actuar como una persona real. Cualquier otra dirección se rechaza al cargar el archivo de despliegue. Hazlas imposibles de adivinar, por ejemplo `builder-k3v9q2@x7m4p1.test` (`openssl rand -hex 3` para cada parte): una dirección QA solo entra en una cuenta propiedad de otra dirección QA, pero no copies las de abajo.
3. Crea un secreto aleatorio por dirección (`openssl rand -hex 32`). Un secreto de menos de 32 caracteres, con menos de 8 caracteres distintos, formado por una sola pieza repetida, un marcador de posición, o que repite otro secreto del archivo de despliegue, se rechaza al arrancar, sin mostrar el valor en el mensaje. Pásalo al host como secreto, como cualquier otro: en un override de Compose, `AGENTOGAMI_SECRET_QA_OWNER_TOKEN: ${QA_OWNER_TOKEN}` bajo `environment` del servicio `app`, con el valor en `.env`.
4. En el archivo de despliegue, enuméralas bajo `identity.google`, y da al propietario QA una entrada `allow` en la cuenta que usan las comprobaciones (no tu cuenta real):

   ```yaml
   identity:
     google:
       public_origin: https://studio.example.com
       allow:
         - {email: owner-<random>@<random>.test, account: qa-account, user: qa-owner}   # plus the scopes and roles your checks need
       qa_people:
         - {email: owner-<random>@<random>.test,   token: {secret: QA_OWNER_TOKEN}}
         - {email: builder-<random>@<random>.test, token: {secret: QA_BUILDER_TOKEN}}
         - {email: member-<random>@<random>.test,  token: {secret: QA_MEMBER_TOKEN}}
   ```

   Una copia de pruebas sin cliente real de Google aún necesita `identity.google` y sus dos secretos: pon `client_id` y `client_secret` con valores aleatorios largos. Así el inicio de sesión con Google falla, pero la vía QA funciona. Si están vacíos, el inicio de sesión con Google está desactivado, y la ruta QA con él.
5. Reinicia. El host registra una advertencia de que el inicio de sesión QA está activo, junto con el entorno del despliegue.
6. Inicia sesión como propietario QA e invita al colaborador y al miembro como invitarías a cualquiera (**Ajustes → Equipo**, o la API de equipo con la sesión del propietario). Se unen en su primer inicio de sesión QA. Una dirección QA solo se une a una cuenta propiedad de otra dirección QA (aquí, la del propietario QA); una invitación de cualquier otra cuenta, incluida la tuya, se ignora, y una dirección QA nunca obtiene una cuenta propia mediante el registro abierto.
7. Cada comprobación inicia sesión con:

   ```bash
   curl -sS -c cookies.txt -X POST https://studio.example.com/api/auth/qa \
     -H "Origin: https://studio.example.com" \
     -H "Authorization: Bearer $QA_BUILDER_TOKEN"
   ```

   La respuesta es `{"signed_in": true}` con la cookie de sesión de Studio; usa la cookie en las peticiones siguientes. Un nuevo inicio de sesión QA termina la sesión anterior de esa dirección, así que cada dirección tiene una sola sesión a la vez. Un secreto incorrecto responde 401 `not_a_qa_secret`, una dirección que nadie admitió responde 403 `not_invited`, y una petición desde otro origen responde 403. Los inicios de sesión QA comparten el límite de la devolución de llamada de Google: 30 cada 15 minutos desde una dirección de cliente (su /64 en IPv6); después, 429 `rate_limited`.

En un despliegue de producción (`environment: prod`), una dirección QA nunca actúa como operador: un archivo de despliegue cuya entrada `allow` para una dirección QA define `admin: true`, el ámbito o rol `operator`, o `client_staff: true`, se rechaza; la página de Personas se niega a convertir una dirección QA en administrador; y una marca de administrador ya guardada para una de ellas no concede nada (el host registra una advertencia con el nombre de la cuenta). Inicia sesión como operador con Google para las tareas de administración. Ni los secretos ni sus hashes se escriben en el registro, en los eventos, en los registros de sesión ni en la exportación; el host solo guarda sus hashes, en memoria.

### Publicar en Docker Compose

El servicio `golive` de [`docker-compose.yml`](../../../docker-compose.yml) es el servicio de publicación ([`agentogami/hosts/golive_service.py`](../../../agentogami/hosts/golive_service.py) lo prepara, y después ejecuta `python -m agentogami.hosts.golive_deployer`). Cuando alguien pulsa **Publicar**, **Iniciar** o **Detener** en Studio, la aplicación escribe la petición en una cola compartida por los dos contenedores, y el servicio de publicación la lleva a cabo:

- Arranca cada agente publicado como su propio proyecto de Docker Compose (`agentogami-live-<workspace>`): la aplicación del agente, su propia base de datos Postgres y su página de chat, en dos redes propias. Solo se publica la página de chat, en `127.0.0.1` y en el siguiente puerto libre de `AGENTOGAMI_GOLIVE_PORTS` (por defecto `8100-8199`). Studio muestra la dirección al operador del servidor, que es el titular del token de Studio.
- Antes de nada comprueba la exportación del agente y rechaza, nombrándolo, lo que este servidor no puede servir (por ejemplo, un agente que necesita el sandbox de código, o una conexión cuyas credenciales no puede transportar).
- Un agente publicado recibe las claves de modelo de este servidor: para cada proveedor de tu archivo de despliegue, la clave que guarda el área de Operador de Studio o, si no existe, la de `.env`. No recibe nada más del entorno: ni la dirección de la base de datos ni el token de Studio. Sus llamadas a los modelos van directamente al proveedor, a la `base_url` de tu archivo de despliegue. Después de cambiar una clave, ejecuta `docker compose restart golive` y pulsa **Iniciar** en cada agente publicado.
- Un agente publicado sigue funcionando cuando detienes el conjunto de servicios, y vuelve tras un reinicio del equipo (sus contenedores tienen `restart: unless-stopped`). **Detener** en Studio elimina sus contenedores y conserva sus datos.

**Qué significa el socket de Docker.** El servicio de publicación monta el socket de Docker (`/var/run/docker.sock`, o `DOCKER_SOCKET`). Quien controla ese socket controla este equipo como root. Por eso solo el servicio de publicación lo tiene: la aplicación, que ejecuta el Brain y lee la entrada de cada cliente, nunca lo tiene (`tests/hosts/test_golive_compose_service.py` lo comprueba). El servicio de publicación recibe las peticiones solo como datos (identificadores, una versión, el público, los orígenes de sitios web y la exportación del agente), genera el archivo Compose de cada agente a partir de una plantilla fija y nunca ejecuta un comando, una imagen, un puerto o un volumen que indique una petición. Se ejecuta como el usuario sin privilegios `golive` (uid 10002) con el grupo del socket, después de preparar sus carpetas como root. Usa la red del host, porque lee cada agente de vuelta en `127.0.0.1`.

**Dónde está cada cosa.**

| Ajuste (`.env`) | Valor por defecto | Qué es |
|---|---|---|
| `AGENTOGAMI_GOLIVE_HOME` | `.golive` en la carpeta desde la que ejecutas `docker compose` | Las carpetas de los agentes publicados, los secretos generados (`0600`) y la configuración propia del servicio. Una ruta absoluta, montada en la misma ruta dentro del contenedor, porque el demonio de Docker lee en el host las carpetas de los agentes. Haz copia de seguridad junto con los volúmenes de Docker. Sus archivos pertenecen al uid 10002: después de detener los agentes, elimínala con `docker run --rm -v "$PWD:/x" alpine rm -rf /x/.golive` |
| `AGENTOGAMI_GOLIVE_PORTS` | `8100-8199` | Los puertos de las páginas de chat, en `127.0.0.1` |
| `AGENTOGAMI_GOLIVE_SUBNETS` | vacío: `10.231.0.0/16` | El rango privado del que se toman las redes de los agentes. Define otro si ese ya está en uso en este equipo (dos conjuntos de servicios en un mismo equipo necesitan dos rangos) |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | Tu socket de Docker, por ejemplo `$XDG_RUNTIME_DIR/docker.sock` con Docker sin root |

Ejecuta `docker compose` desde la misma carpeta cada vez, o define `AGENTOGAMI_GOLIVE_HOME` como una ruta absoluta: el servicio encuentra a sus agentes publicados en esa carpeta.

**Sin él.** `docker compose up -d --wait --scale golive=0` ejecuta el conjunto de servicios sin el servicio de publicación. Studio indica entonces que el servicio no está en marcha, una publicación espera a que lo esté, y los agentes ya publicados siguen sirviendo. La exportación (**Ajustes → Exportar / Descargar paquete**) sigue funcionando.

`docker compose logs golive` muestra lo que hizo el servicio de publicación, una línea por paso, y por qué se rechazó una publicación. Nunca escribe una clave en el registro.

### Publicar: dónde van las llamadas a los modelos de un agente publicado

Cuando la publicación sirve agentes en tu servidor (el servicio de publicación: el servicio `golive` de arriba, o `python -m agentogami.hosts.golive_deployer --config <golive.yaml>` en un host que configuras tú), cada agente, interno o para clientes, se ejecuta por defecto sobre **los servicios de modelos propios de tu servidor**: la pasarela y las claves de proveedor con las que está configurado el servicio de publicación. Una persona que creó un agente puede publicarlo sin que tú des ningún paso. Studio, la ruta del agente y su exportación lo dicen claramente: «los servicios de modelos gestionados de este servidor», sin nombrar ninguna región.

Para exigir, en cambio, que cada agente para clientes se ejecute con una cuenta de proveedor en una región concreta (por ejemplo, cuando un contrato promete dónde se procesan los datos de un cliente), escribe `golive.routes.yaml` en la misma carpeta que la configuración del servicio de publicación (en el conjunto de Compose, `AGENTOGAMI_GOLIVE_HOME`):

```yaml
policy: client        # managed (the default when there is no file) | client | test
```

Con `policy: client`, un agente para clientes solo se publica cuando su espacio de trabajo está asignado a una ruta directa en `golive.deployments.yaml` (en la misma carpeta) o aparece en `exceptions:`; si no, la publicación se rechaza con la frase «Este agente atiende a clientes, así que necesita una ruta de modelo en una región concreta…». Los agentes internos siguen usando los servicios de modelos de tu servidor. `policy: test` sirve todo, y se rechaza con `env: prod`. El servicio de publicación vuelve a leer los dos archivos cada minuto y en cada servicio: no hace falta reiniciar.

El servicio de publicación se detiene de forma segura siempre que no puede seguir un archivo que escribiste: un `golive.routes.yaml` que no se puede leer, que tiene una clave o una política desconocidas, o que no indica ninguna política, se lee como `policy: client`; un `golive.deployments.yaml` que existe pero no es utilizable rechaza a cada agente para clientes; y un espacio de trabajo asignado a una ruta que no supera sus comprobaciones se rechaza, nunca se sirve con los servicios de modelos de tu servidor. Nada de lo que envían un agente, su exportación o Studio puede cambiar la política: solo estos archivos del servidor pueden hacerlo.

### Publicar: después de reiniciar el servidor

Un agente publicado vuelve solo cuando el servidor se reinicia. Sus contenedores de larga duración (la aplicación, su base de datos, la página de chat y, en un agente interno, el sandbox de código) tienen `restart: unless-stopped` de Docker, así que Docker los vuelve a arrancar al iniciarse; los pasos de una sola ejecución (la migración de la base de datos y la carga del conocimiento) nunca se reinician. Un agente que alguien detuvo sigue detenido: Detener elimina sus contenedores (sus datos se conservan), así que no queda nada que Docker pueda arrancar. Hay dos cosas que te corresponden: Docker debe arrancar con el equipo (`systemctl enable docker`), y el propio servicio de publicación debe mantenerse en marcha: el servicio `golive` del conjunto de Compose tiene `restart: unless-stopped`; un servicio de publicación que ejecutes en el host necesita una unidad de systemd con `Restart=always` o similar. Mientras el servicio de publicación está caído, los agentes ya publicados siguen sirviendo; una publicación o una detención que alguien pida mientras tanto espera en la cola y se ejecuta cuando el servicio vuelve.

---

## 2. Empaquetar un agente creado como appliance de un solo contenedor

Cuando un agente supera su autoprueba de referencia en Studio, exporta su paquete desde Studio (**Ajustes → Exportar / Descargar paquete**), o arma una carpeta de agente (`agent.yaml`, `tools/`, `knowledge/`) y constrúyela con [`deploy/appliance/Dockerfile`](../../../deploy/appliance/Dockerfile).

Consulta el manual completo del operador del appliance en [`deploy/appliance/README.md`](../../../deploy/appliance/README.md) para:
- Los modos de PostgreSQL incrustado y externo
- La carga automática de los vectores de conocimiento en el primer arranque
- Emitir y rotar las claves `ak_` de autenticación para `/v1/chat/completions` y `/mcp`
- La consola de propietario integrada (`/console`) para cambiar de proveedor de modelos o rotar claves de API sin reconstruir la imagen

## Siguientes pasos

- [Usa tu agente](USE-YOUR-AGENT.md): direcciones, claves y límites de la página de chat, el widget, la API y MCP.
- [Proveedores de modelos](PROVIDERS.md): elige y configura modelos.
- [Parámetros de referencia](../../REFERENCE-PARAMETERS.md): cada límite y valor por defecto.
