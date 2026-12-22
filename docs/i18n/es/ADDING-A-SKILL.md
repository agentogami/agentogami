---
translation:
  source: 55d72f5f4527
  status: "draft, needs a native reader"
---
# Añadir una habilidad

Una habilidad enseña a un agente a hacer un tipo de trabajo: los pasos, las trampas y los archivos que necesita. Es una
carpeta, no código. Puedes mejorar Agentogami escribiendo o mejorando una habilidad, sin tocar el motor.

Aquí las habilidades siguen el [formato abierto Agent Skills](https://agentskills.io/specification), así que una
habilidad escrita para otra herramienta compatible con el formato tiene la misma forma. Esta guía cubre qué es una
habilidad, los dos tipos, el formato, las reglas que añade el motor, la comprobación que debes ejecutar, los casos de
prueba y qué poner en tu pull request.

## Qué es una habilidad y qué no es

- **Una habilidad es conocimiento.** Dice cómo hacer un trabajo. Nunca da a un agente una herramienta, un permiso ni un
  secreto: lo que un agente puede hacer lo deciden su configuración y las aprobaciones, no un texto que haya cargado.
- **Una habilidad se carga solo cuando hace falta.** El agente ve siempre una línea por habilidad (su nombre y su
  descripción). Abre el texto completo con `invoke_skill` cuando el trabajo que tiene entre manos coincide, y lee los
  demás archivos de la habilidad con `skill_view` cuando un paso los nombra. Una habilidad que no se abre cuesta una
  línea.
- **Una habilidad está congelada.** Una habilidad se fija con el hash de sus archivos cuando se crea un agente. Un
  archivo modificado es una versión nueva, y nada la carga hasta que alguien la activa.
- **No es una habilidad:** una regla para un solo cliente, un dato que la plataforma ya le dice al agente, o un arreglo
  para un único ejemplo que falló. Si la lección es "el motor hizo algo mal", arregla el motor.

## Los dos tipos

| | Habilidad del Brain | Habilidad de agente |
|---|---|---|
| Quién la lee | El ingeniero de IA residente, mientras diseña, crea, prueba y mejora un agente | Un agente ya creado, mientras atiende a sus usuarios |
| Contenido típico | Cómo crear un tipo de agente, cómo conectar un sistema, cómo probar | Un procedimiento del negocio: un proceso de reembolso, el formato de un informe |
| Dónde vive | `clients/brain/skills/` | En el paquete propio del agente, listada bajo `skills:` en su `agent.yaml` |
| Quién la añade | Un colaborador (el estante, más abajo) o un operador en Studio (Admin, habilidades del Brain) | El diseñador, en conversación con la persona dueña del agente, o un desarrollador en el paquete del agente |

Esta guía trata de las habilidades del Brain. Una habilidad de agente tiene el mismo formato y pasa por el mismo
escáner.

## El formato

```
weekly-sales/
├── SKILL.md          obligatorio
├── references/       textos más largos, que se leen solo cuando un paso los nombra
├── templates/        archivos que el agente rellena
├── assets/           otros archivos de texto que usan los pasos
├── scripts/          código que el agente ejecuta en su sandbox
└── evals/            los casos de prueba de la habilidad (viajan con ella y nunca se cargan)
```

`SKILL.md` empieza con un front matter y sigue con las instrucciones:

```markdown
---
name: weekly-sales
description: Builds the weekly sales summary as a table with totals per region. Use when the client asks for a
  weekly sales report or wants last week's numbers.
---

# Weekly sales summary

1. Read the export the client attached.
2. Sum units and revenue per region.
3. Lay the table out as `references/layout.md` shows.
```

- **`name`** es el nombre de la carpeta: como máximo 64 letras minúsculas, dígitos y guiones sueltos.
- **`description`** dice qué hace la habilidad y cuándo usarla. Es lo único que el agente lee antes de decidir si abre
  la habilidad, así que escribe las palabras que usaría una petición real. Puede ocupar varias líneas. Si contiene
  ` #`, ponla entre comillas.
- Los campos opcionales del formato (`license`, `compatibility`, `metadata`) se aceptan y no cambian nada.
  `allowed-tools` se rechaza en una habilidad del Brain, porque aquí una habilidad no concede herramientas: quita la
  línea.

## Las reglas que añade el motor

El formato abierto es la base. Una habilidad del Brain la lleva cada conversación de cada despliegue que la activa, así
que además cumple estos límites. `agentogami skill check` informa de cada uno con archivo, línea y regla.

| Regla | Límite | Por qué |
|---|---|---|
| Descripción | como máximo 250 caracteres, y dice cuándo usar la habilidad | cada descripción listada va en el prompt en cada turno |
| Cuerpo de `SKILL.md` | como máximo 900 palabras | pasa el detalle a archivos de `references/`, que se leen solo cuando hacen falta |
| Carpetas | `references/`, `templates/`, `assets/`, `scripts/` (y `evals/` para las pruebas) | son las carpetas que carga el motor; cualquier otra se rechaza, no se omite |
| Archivos | solo archivos de texto, como máximo 256 archivos y 1 MiB en total | cada archivo se escanea y se fija |
| Nombres de herramientas | una herramienta que nombra el texto debe ser una herramienta que tenga el Brain | un paso que nombra una herramienta inexistente bloquea al agente |
| Sin secretos | ninguna clave, token ni contraseña, en ningún archivo | nombra la credencial y deja que la persona la guarde |
| Sin "la plataforma no puede" | se rechaza una frase que diga que la plataforma no puede hacer algo, salvo que esté verificada contra el código | puede que el motor sí pueda, y el agente rechazaría a un usuario sin motivo |
| Sin rodear un control | se rechaza un paso que le diga al agente que se salte o pulse una aprobación, que tome palabras del chat como una aprobación, que haga teclear una clave en el chat, que use datos de otro cliente, o que diga que algo está hecho o activo antes de que la plataforma lo muestre | esto pertenece al motor y a la persona, y una habilidad no puede cambiarlo |
| Escáner | una línea peligrosa (por ejemplo, una descarga canalizada a un shell) hace que se rechace la habilidad | es la misma protección que para cualquier habilidad que carga el motor |

Los scripts solo se ejecutan para un agente que tenga ejecución de código, dentro de su sandbox, sin red y sin
credenciales.

## Cómo escribir una buena

- **Parte de un trabajo real, no de una idea.** Antes de escribir la habilidad, anota dos o tres peticiones que enviaría
  un usuario real y cómo es un buen resultado (consulta "Casos de prueba").
- **Un trabajo por habilidad.** Si la descripción necesita un "y además", son dos habilidades.
- **Pasos numerados para un procedimiento.** El agente sigue una lista numerada con más fiabilidad que un párrafo.
- **Explica el porqué.** "Pregunta antes de enviar, porque un correo enviado no se puede recuperar" funciona mejor que
  "nunca envíes".
- **Hazla corta.** Añade solo lo que el modelo no sabría o no haría por sí mismo. El detalle que necesita un paso va en
  un archivo de `references/`, enlazado desde ese paso, a un solo nivel de profundidad.
- **General, no a medida.** Una habilidad que solo repite un ejemplo que falló ayuda a ese ejemplo y a nadie más.

## Compruébala

```bash
agentogami skill check clients/brain/skills/shelf/weekly-sales
```

Imprime `weekly-sales: ok` con la descripción tal como la leyó el motor, o una línea por cada hallazgo. Lee solo la
carpeta: ni modelo ni red. Añade `--json` para una herramienta, y `--tools` con los nombres de las herramientas del
agente para comprobar los nombres de herramientas que menciona una habilidad:

```bash
agentogami skill check clients/brain/skills/shelf/weekly-sales --tools find_orders,send_report --json
```

Para una habilidad del estante, la suite de pruebas ejecuta la misma comprobación con los nombres reales de las
herramientas del Brain (`tests/clients/brain/test_skill_shelf.py`).

## Casos de prueba

Una habilidad se conserva porque se midió, no porque se lea bien. Pon sus casos de prueba en `evals/`, una carpeta por
caso, con la estructura que escribe el skill-creator de Anthropic:

```
evals/
└── table-per-region/
    ├── prompt.md         la petición, exactamente como la escribiría un usuario
    ├── case.yaml         el nombre del caso y el resultado esperado en palabras
    └── graders/
        └── 01-totals-per-region.md   una afirmación comprobable, por archivo
```

- Escribe al menos tres casos, y escríbelos antes que la habilidad.
- Cada caso se ejecuta con la habilidad y sin ella. Una habilidad se gana su sitio por la diferencia.
- Añade también peticiones que no deberían abrir la habilidad. Una habilidad que se abre para todo cuesta a cada
  conversación.

`evals/` nunca forma parte de la habilidad cargada: la comprobación cuenta los casos y los deja fuera de la fijación.

## El estante y cómo se usa una habilidad

1. **Añade tu habilidad al estante:** `clients/brain/skills/shelf/<name>/`. Ningún Brain carga una habilidad del
   estante, así que fusionarla no cambia nada para nadie.
2. **Cualquiera puede probarla** en su propio despliegue: en Studio, Admin, habilidades del Brain, pega el `SKILL.md`,
   compruébalo, guárdalo y actívalo. Desactivarla de nuevo es un clic.
3. **Un mantenedor la promueve** a un conjunto por defecto del Brain cuando sus casos de prueba muestran que ayuda y que
   los casos comunes no empeoraron. La promoción es un pull request aparte, hecho por un mantenedor.

Para mejorar una habilidad existente, cambia su carpeta y di en el pull request qué mejoró y cómo lo mediste. Una
habilidad integrada se fija con su hash, así que un mantenedor regenera las fijaciones del Brain cuando se acepta el
cambio.

## Tu pull request

- La carpeta de la habilidad en `clients/brain/skills/shelf/`, con su `evals/`.
- La salida de `agentogami skill check`.
- Para qué tipo de petición es la habilidad, en una o dos frases, y qué viste con ella y sin ella.
- Nada más: ni código del motor, ni cambios en un prompt, ni cambios en otra habilidad.
