---
translation:
  source: c387251f5905
  status: "draft, needs a native reader"
---
# Votre premier agent : d’un clone à une réponse

Pour qui : les développeurs Python qui veulent voir le moteur exécuter leur propre outil · 5 minutes de lecture, une dizaine pour suivre les étapes

Cinq étapes : installer, créer un projet, écrire un outil, le servir, discuter avec l’agent. Il vous faut Python 3.12, une clé d’API Anthropic et Docker (ou votre propre base Postgres 16 avec pgvector).

## 1. Installer

Depuis un clone de ce dépôt :

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[kernel,service]"
```

## 2. Créer un projet

```bash
agentogami new my-agent --dir ../my-agent
cd ../my-agent
```

Le projet contient un agent (`agent.yaml`), son prompt (`prompts/system.md`), un outil (`text.word_count`, dans
`src/my_agent/tools/words.py`) et ses fichiers de déploiement. Son `README.md` décrit chaque fichier.

## 3. Écrire un outil

Créez `src/my_agent/tools/units.py` :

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

Ajoutez une ligne à `src/my_agent/tools/__init__.py`, pour que le module d’outils de l’agent la contienne :

```python
from my_agent.tools.units import km_to_miles
```

Et une ligne à `prompts/system.md`, pour que l’agent sache quand l’utiliser :

```text
When you are asked to convert kilometres to miles, call the units.km_to_miles tool and report its result.
```

L’outil reçoit une `AuthorizedAction` : des arguments validés et autorisés, jamais le texte brut du modèle. Un
outil qui modifie quelque chose à l’extérieur (une écriture) déclare comment il est approuvé ; voir
[MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md) et l’exemple `write_tools.py` du projet.

## 4. Le servir

Mettez la valeur de la clé du modèle dans votre environnement (jamais dans un fichier), puis démarrez l’hôte de développement :

```bash
export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=sk-ant-...
agentogami dev
```

`agentogami dev` :

- sert l’agent sur `http://127.0.0.1:8000`, sur cette machine uniquement (une adresse publique est refusée), avec sa
  documentation d’API sur `http://127.0.0.1:8000/api/docs` ;
- utilise la base de données que nomme `AGENTOGAMI_SECRET_POSTGRES_DSN` lorsqu’elle est définie ; sinon il démarre un
  conteneur Postgres jetable (`pgvector/pgvector:pg16`) sur `127.0.0.1`, avec ses données en mémoire, et le supprime
  quand vous arrêtez dev ;
- exécute les migrations de la base de données ;
- écrit un nouveau jeton local dans `.agentogami/dev-token`, lisible par vous seul. Le jeton ne vaut que pour ce
  processus dev : un hôte démarré autrement le refuse, et le prochain démarrage de dev écrit un nouveau jeton.
  `.gitignore` liste le dossier.

Autres options : `agentogami dev --port 8010` pour un autre port. Arrêtez-le avec Ctrl+C. Il ne se recharge pas quand
vous modifiez un fichier : arrêtez-le et redémarrez-le.

## 5. Discuter avec l’agent

Dans un second terminal, dans le dossier du projet (avec le même environnement virtuel actif) :

```bash
agentogami run
```

```text
you> How far is 42 km in miles?
agent> 42 km is 26.10 miles.
```

`agentogami run` utilise les routes HTTP propres à l’hôte, avec le jeton de `.agentogami/dev-token`. Lorsqu’une action
attend une approbation, il l’affiche et vous la demande ; votre réponse part vers la route d’approbation de l’hôte,
comme celle d’un relecteur. Tapez `exit` pour arrêter. Pour un autre port : `agentogami run --url http://127.0.0.1:8010`.

## Facultatif : une réponse typée (JSON)

Quand un autre programme lit la réponse de l’agent, décrivez sa forme dans `agent.yaml` sous la forme d’un schéma JSON
(Draft 2020-12, avec un objet à la racine) :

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

Dites à l’agent, dans `prompts/system.md`, de répondre avec cet objet. Arrêtez dev, redémarrez-le, puis demandez :

```text
you> How far is 10 km in miles?
agent> {"km":10,"miles":6.21}
```

- Une réponse qui est un objet JSON est vérifiée par rapport au schéma avant d’être enregistrée. Une réponse erronée
  retourne au modèle avec la liste des problèmes, dans la limite des trois nouvelles tentatives de sortie de l’exécution.
- Avec `always: true`, une réponse qui n’est pas un objet JSON est elle aussi redemandée. Omettez-le (`false`) pour un
  agent qui répond parfois en langage courant.
- Quand les tentatives sont épuisées, l’exécution échoue et n’enregistre aucune réponse. `agentogami run` affiche
  `the run ended failed (output_invalid)`.
- La réponse reste une chaîne de caractères : le texte JSON. Analysez-la dans votre programme.

## Suite

- Le mettre devant des utilisateurs : [USE-YOUR-AGENT.md](../../USE-YOUR-AGENT.md).
- Vérifier le projet comme le fait la CI : `agentogami check --env dev`.
- Choisir un autre modèle ou un autre fournisseur : [PROVIDERS.md](../../PROVIDERS.md).
- Outils, approbations et serveurs MCP : [MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md).
- Comment le moteur fonctionne et ce qu’il garantit : [ARCHITECTURE.md](../../ARCHITECTURE.md).
