---
translation:
  source: f30881f3fed2
  status: "draft, needs a native reader"
---
# Utiliser votre agent

Pour qui : toute personne dont l’agent est en ligne et qui veut que des gens ou des logiciels lui parlent · 10 minutes

Un agent en ligne a quatre portes. Vous activez chacune vous-même, et chacune fait tourner le même agent gouverné : les mêmes outils, approbations, budgets et limites.

| Porte | Qui l’utilise | Ce que vous partagez |
|---|---|---|
| [La page de chat](#1-la-page-de-chat) | Clients, collègues | Un lien |
| [Le widget de site web](#2-le-widget-de-site-web) | Les visiteurs de votre site web | Une ligne de HTML |
| [L’API](#3-lapi-format-openai) | Vos propres logiciels | Une URL de base et une clé |
| [MCP](#4-mcp) | Les applications d’IA comme Claude, Cursor et VS Code | Une URL MCP et une clé |

L’endroit où trouver chaque adresse dépend de l’endroit où l’agent tourne. Voir [Adresses, sur votre propre serveur ou sur une plateforme hébergée](#adresses-sur-votre-propre-serveur-ou-sur-une-plateforme-hébergée) à la fin.

## Avant de commencer

- L’agent est **en ligne**. Mettre en ligne est la carte qui apparaît à la fin de la construction dans Studio.
- C’est un **agent client**. Un agent interne est destiné à votre propre personnel : il n’a ni page de chat publique, ni widget, ni clés pour développeurs.
- Le serveur sert les agents sur une adresse publique. Si ce n’est pas le cas, Studio affiche « Non activé ici ». Voir [SELF-HOSTING.md](../../SELF-HOSTING.md).

## 1. La page de chat

La page de chat est une page web pour votre agent. Les visiteurs n’ont pas besoin de compte.

1. Dans Studio, ouvrez l’agent et allez dans **Paramètres → Où les gens y accèdent**.
2. Activez le **lien public**. Studio vous demande de confirmer, parce que toute personne qui a le lien peut alors utiliser l’agent, et que ses conversations dépensent votre budget.
3. Appuyez sur **Copier le lien** et partagez-le.

Le lien se termine par `/chat`. Par exemple `https://<your-host>/agents/<agent-slug>/chat` sur une plateforme hébergée, ou `http://<your-host>:8080/chat` sur une appliance d’agent.

Sur une appliance d’agent, il n’y a pas de Studio. La page de chat est activée lorsque le fichier de déploiement de l’agent déclare `public_widget`, et elle est servie à l’adresse que vous définissez dans `APPLIANCE_PUBLIC_URL`.

Les visiteurs sont limités par adresse, pour qu’un seul visiteur ne puisse pas épuiser votre budget. Une appliance autorise, depuis une même adresse, 10 nouvelles sessions, 20 messages et 30 complétions par minute. Une plateforme hébergée autorise 120 appels de widget par minute. Au-delà d’une limite, la réponse est `429` avec un en-tête `Retry-After`.

## 2. Le widget de site web

Le widget est un bouton de chat qui s’ouvre sur votre propre site web. Il se dessine dans son propre shadow root : les styles de votre site et ceux du widget ne se touchent donc pas.

1. Activez le lien public, comme ci-dessus. Le widget l’utilise.
2. Dans **Paramètres → Où les gens y accèdent**, ajoutez votre site web aux **sites web autorisés**, par exemple `https://www.example.com`. Appuyez sur **Autoriser et redémarrer**. Un site web qui ne figure pas dans la liste n’affiche pas le chat, et la console du navigateur en donne la raison. Sur une appliance, listez vos sites web dans `APPLIANCE_WIDGET_ORIGINS`, séparés par des virgules.
3. Copiez l’extrait que Studio affiche et collez-le dans vos pages. Il a cette forme :

```html
<script src="https://<your-host>/agents/<agent-slug>/widget.js" data-key="PUBLIC_KEY" data-host="https://<your-host>/agents/<agent-slug>" async></script>
```

Copiez toujours la vraie ligne depuis Studio : elle porte le `data-key` propre à votre agent. Le `data-key` est une clé publique créée pour le widget. Ce n’est pas une clé d’API, et vous pouvez la mettre sans risque dans une page. L’attribut `data-host` apparaît lorsque l’agent est servi sous un chemin, comme c’est le cas sur une plateforme hébergée.

Si votre site web connecte ses utilisateurs, le **serveur** du site peut aussi transmettre l’identité de l’utilisateur, afin que le widget le reconnaisse. Il envoie `data-user-id`, `data-user-ts` et `data-user-hmac`, signés avec un secret d’identité qui reste sur votre serveur. Ne calculez jamais ces valeurs dans le navigateur. La fonction de signature est `sign_identity` dans [`agentogami/hosts/delivery_widget.py`](../../../agentogami/hosts/delivery_widget.py).

## 3. L’API (format OpenAI)

Votre logiciel peut parler à l’agent avec n’importe quel client OpenAI. L’agent répond sur `POST /v1/chat/completions` et se liste lui-même sur `GET /v1/models`.

### Obtenir une clé

1. Dans Studio, ouvrez **Connecter vos logiciels**. Le panneau liste vos agents en ligne.
2. Choisissez l’agent et appuyez sur **Créer une clé**. Donnez-lui un nom, par exemple « Système de commandes ».
3. Copiez la clé. Elle n’est affichée qu’**une seule fois**. Gardez-la sur votre serveur, jamais dans un navigateur ni dans une application.

Une clé de plateforme commence par `alk_`. Une clé appartient à un seul agent. Vous pouvez avoir jusqu’à 50 clés actives par agent, et **Révoquer** arrête une clé immédiatement.

Le même panneau montre l’URL de base exacte, des exemples prêts à copier et un bouton **Tester la connexion**.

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

### Comment l’agent lit votre requête

- **L’agent garde la conversation.** N’envoyez que le nouveau message. L’agent détient déjà les tours précédents ; il n’utilise donc que le dernier message `user` de chaque requête.
- **Envoyez `user` pour chacun de vos clients.** Une clé représente l’ensemble de votre système. La conversation est désignée par la clé et par le champ `user` (ou l’en-tête `X-Agentogami-Session`). Sans lui, deux clients qui ouvrent tous deux par « Bonjour » partagent une seule conversation.
- **Le nom `model` est ignoré.** L’agent répond en son propre nom. `GET /v1/models` donne son nom.
- **`tools`, `functions` et `n` différent de 1 sont refusés** avec `400`. Les outils de l’agent font partie de l’agent, pas de la requête.
- **Le streaming fonctionne.** Définissez `stream: true`.
- **Sources.** Chaque réponse porte `x_agentogami.citations`, une liste de `{title, url}`.

### Réponses lentes et approbations

Une réponse n’est jamais perdue, et l’API ne répond jamais par un 5xx simplement parce qu’elle est lente.

- **Une réponse lente** renvoie `202` avec une phrase fixe « toujours en cours » et `x_agentogami: {run_id, status: "working"}`. L’exécution continue. Lisez le résultat plus tard avec `GET /agents/<agent-slug>/v1/runs/<run_id>` et la même clé.
- **Une écriture qui demande une approbation** renvoie `200` avec `x_agentogami: {run_id, status: "waiting_approval"}`. Une personne l’approuve dans Studio. L’appelant, et le modèle, ne peuvent jamais l’approuver. Lisez ensuite l’exécution par son identifiant.

### Limites

Ce sont les limites d’une plateforme hébergée. Toutes s’appliquent par clé et se comptent sur une minute glissante. Voir [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md), « Developer platform ».

| Limite | Valeur |
|---|---|
| Questions qui démarrent une exécution | 30 par minute |
| Requêtes de tout type | 120 par minute |
| Réponses en cours d’écriture en même temps | 4 |
| Clés actives par agent | 50 |
| Mauvaises clés par adresse | 10 par minute, puis `429` |

### Erreurs

Les erreurs suivent le format d’erreur d’OpenAI : `{"error": {"message", "type", "code"}}`.

| Statut | Code | Que faire |
|---|---|---|
| `401` | `invalid_api_key` | La clé est fausse, révoquée, ou appartient à un autre agent. La réponse ne dit jamais lequel. |
| `400` | `unsupported_parameter` | Retirez `tools`, `functions` ou `n`. |
| `403` | `internal_agent` | Un agent interne n’accepte aucune clé pour développeurs. |
| `409` | `session_busy` | L’agent est encore en train d’écrire la réponse à cette conversation. Attendez l’exécution nommée dans `x_agentogami.run_id`. |
| `429` | `rate_limit_exceeded`, `too_many_concurrent_runs`, `agent_busy` | Attendez le nombre de secondes indiqué dans l’en-tête `Retry-After`, puis réessayez. |
| `503` | `agent_unavailable` | L’agent ne sert pas pour le moment, par exemple pendant qu’il redémarre. `Retry-After` indique quand réessayer. |

Un `429` d’une plateforme hébergée porte aussi `X-RateLimit-Limit`, `X-RateLimit-Remaining` et `X-RateLimit-Reset`.

## 4. MCP

MCP permet à une application d’IA comme Claude, Cursor ou VS Code de poser des questions à votre agent. L’agent sert un serveur MCP **HTTP streamable** sans état.

- **Adresse :** `https://<your-host>/agents/<agent-slug>/mcp` sur une plateforme hébergée, ou `/mcp` sur un agent seul.
- **Clé :** la même clé que pour l’API, envoyée sous la forme `Authorization: Bearer <key>`.
- **Outils :** `ask(message, conversation_id?)` envoie un message et renvoie la réponse avec ses sources. `get_run(run_id, wait_s?)` vérifie une exécution qui était encore en cours.
- **Ressource :** `agent://card` décrit l’agent.
- **Gouverné :** un client MCP ne peut jamais approuver une écriture. Une écriture attend une personne dans Studio.

Le panneau Connecter affiche l’URL MCP et un exemple prêt à l’emploi pour chaque application. Si MCP n’est pas encore activé pour un agent, arrêtez puis redémarrez l’agent une fois.

### Claude Code

```bash
claude mcp add --transport http --scope project my-agent \
  'https://<your-host>/agents/<agent-slug>/mcp' \
  --header 'Authorization: Bearer ${AGENTOGAMI_API_KEY}'
```

Les guillemets simples comptent : Claude Code enregistre le nom de la variable dans `.mcp.json`, pas la clé.

### Cursor

Enregistrez ceci sous `.cursor/mcp.json` :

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

Le panneau Connecter propose aussi des exemples pour Claude Desktop, VS Code, Windsurf et Python.

### Limites de MCP

- `ask` démarre une exécution : il compte donc dans les 30 exécutions par minute de la clé.
- `ask` attend la réponse jusqu’à 50 secondes. Passé ce délai, il renvoie `status: working` avec un `run_id`. Utilisez `get_run` avec `wait_s` (0 à 60 secondes) pour l’attendre.
- Une requête de navigateur venant d’un autre site web est refusée avec `403`.

## Adresses, sur votre propre serveur ou sur une plateforme hébergée

| Où l’agent tourne | Page de chat | Widget | API et MCP | Clés |
|---|---|---|---|---|
| **Une plateforme avec Studio** (hébergée, ou la vôtre avec la mise en ligne configurée) | `https://<host>/agents/<slug>/chat` | `https://<host>/agents/<slug>/widget.js` | `https://<host>/agents/<slug>/v1` et `/mcp` | `alk_...`, créées dans **Connecter vos logiciels** |
| **Une appliance d’agent** (un agent, un conteneur) | `http://<host>:8080/chat` | `http://<host>:8080/widget.js` | `http://<host>:8080/v1` et `/mcp` | `ak_...`, créées par le propriétaire dans la console à `/console` |

- **`<slug>` est le mot d’adresse publique de l’agent.** C’est le nom de l’agent suivi de six caractères aléatoires. Studio l’affiche. Il n’est pas secret et ne donne aucun accès : chaque appel à l’API exige toujours une clé.
- **Le faire tourner vous-même.** La pile Docker Compose par défaut fait tourner Studio et le designer. Studio affiche alors « Non activé ici » pour les clés, jusqu’à ce que l’opérateur définisse `AGENTOGAMI_SECRET_DEVELOPER_GATEWAY` et `AGENTOGAMI_PUBLIC_URL` et lance le déployeur de mise en ligne. Voir [SELF-HOSTING.md](../../SELF-HOSTING.md). Pour servir un seul agent sans rien de tout cela, empaquetez-le en appliance : [`deploy/appliance/README.md`](../../../deploy/appliance/README.md).
- **Utiliser une plateforme hébergée.** Studio montre les adresses exactes dans le panneau Connecter de l’agent.
- **Derrière un reverse proxy.** Définissez `AGENTOGAMI_TRUST_PROXY=1` seulement quand le proxy écrase `X-Forwarded-For`. Sans cela, les limites par visiteur ne peuvent pas distinguer les visiteurs, et la porte de chat publique de la plateforme reste fermée.

## Fermer une porte

| Porte | Comment la fermer |
|---|---|
| Page de chat et widget | **Paramètres → Où les gens y accèdent → Désactiver le lien public.** Les deux s’arrêtent ensemble. Sur une appliance, le canal de chat vient du fichier de déploiement de l’agent (`public_widget`) : voir « The chat channel » dans [`deploy/appliance/README.md`](../../../deploy/appliance/README.md). |
| Widget sur un seul site web | Retirez le site web des sites web autorisés. |
| API et MCP | **Révoquez** la clé dans **Connecter vos logiciels**. La révocation est immédiate. Sur une appliance, le propriétaire la révoque dans la console. |
| Tout | **Arrêtez** l’agent dans Studio. Ses données sont conservées. |

## Suite

- [Auto-hébergement](../../SELF-HOSTING.md) : réglages de production, connexion de l’équipe et appliance.
- [Écrire des outils gouvernés et MCP](../../MCP-AND-TOOLS.md) : ce que l’agent peut faire une fois que les gens y accèdent.
- [Paramètres de référence](../../REFERENCE-PARAMETERS.md) : chaque limite et son origine.
