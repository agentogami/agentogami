---
translation:
  source: a5dc832f660e
  status: "draft, needs a native reader"
---
# Ajouter une connexion prête à l’emploi

Pour qui : les contributeurs qui ajoutent un système auquel le designer peut se connecter · 13 minutes de lecture, plus pour tester

Une personne qui construit un agent dit « il doit réserver dans mon Calendly ». Si Agentogami connaît déjà ce système, le designer
le recherche, ouvre une carte avec un bouton **Se connecter** (ou un champ pour une clé), et la personne ne tape jamais d’adresse et
ne lit jamais de documentation d’API. Cette connaissance est une **connexion prête à l’emploi** : un petit fichier YAML par système dans
`agentogami/data/connections/`. Vous ajoutez un système avec une pull request qui contient ce fichier et rien d’autre. Il n’y a pas de
code du moteur par système, et chaque entrée est écrite de la même façon.

Ce guide couvre le format champ par champ, les règles que suit chaque entrée, les vérifications hors ligne, la vérification en direct et ce qu’il faut
mettre dans votre pull request.

## Ce que fait aujourd’hui une connexion prête à l’emploi

- L’outil `find_connection` du designer trouve l’entrée par son nom ou ses autres noms, et dit au designer ce qu’elle apporte,
  comment la personne la connecte, et quels outils lisent et lesquels modifient des données.
- `record_connection_need` avec `catalog: <slug>` ouvre la carte. La plateforme prend l’adresse, la méthode de connexion et les
  périmètres (scopes) dans votre entrée, jamais dans le modèle.
- Quand les outils sont listés, ceux que votre entrée marque comme des lectures s’exécutent sans demander, tant que le serveur les sert encore
  exactement tels que vous les avez examinés (voir « L’empreinte examinée »). Tous les autres outils sont des écritures, et chaque écriture demande d’abord
  l’accord de la personne.

Dans cette version, seules les entrées `kind: mcp` (le serveur MCP distant propre à un éditeur, avec une connexion ou une clé) sont ouvertes depuis le
catalogue et vérifiées en direct. Les autres types sont acceptés par le format et montrés par la recherche, afin que le designer puisse dire à la
personne quoi faire, et ils se connectent comme ils le feraient sans le catalogue.

## Le format, champ par champ

Le schéma JSON est `agentogami/schemas/connection-entry.schema.json`. Une entrée complète :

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

| Champ | Ce qu’il contient |
|---|---|
| `catalog_version` | Toujours `1`. |
| `slug` | Le nom du fichier sans `.yaml` : lettres minuscules, chiffres et `_`, en commençant par une lettre, au plus 32 caractères. Il devient aussi le nom du serveur connecté. |
| `name` | Le nom du système tel que les gens l’écrivent. |
| `also_called` | D’autres noms qu’une personne peut employer : le domaine de l’éditeur, un nom de produit, des mots simples (« booking page »). Au plus 12. |
| `what_it_gives` | Une ligne : ce que l’agent peut lire ou faire avec. |
| `kind` | `mcp` (le serveur MCP distant propre à l’éditeur), `http` (une API web), `database` ou `email`. |
| `reach.url` | L’adresse du serveur propre à l’éditeur. Pour `mcp`, le point d’accès MCP distant. https, un nom d’hôte public, pas de chaîne de requête. |
| `auth.type` | `oauth` : la personne se connecte sur la carte ; le serveur doit permettre aux clients de s’enregistrer eux-mêmes. `key` : la personne colle une clé sur la carte. `oauth_registered` : le serveur exige une application enregistrée à la main ; pas encore disponible. |
| `auth.header` | Pour `key` seulement : l’en-tête dans lequel va la clé (par exemple `X-Api-Key`). Omettez-le pour envoyer la clé comme jeton Bearer. |
| `scopes.read`, `scopes.write` | Les périmètres de la connexion. Aujourd’hui, la carte ne demande que les périmètres de lecture ; demandez les plus petits qui suffisent. |
| `tools.reviewed_digest` | L’empreinte qu’affiche la vérification en direct. Obligatoire pour `mcp`. |
| `tools.read` | Les outils qui ne font que lire. Chacun doit vraiment ne faire que lire : vous vous en portez garant. |
| `tools.write` | Les outils qui changent quelque chose. |
| `tools.personal_data` | Les outils qui montrent ou touchent les données d’autres personnes (chacun aussi listé dans `read` ou `write`). |
| `steps` | Pour `key` : au plus cinq étapes simples qui disent à la personne où trouver la clé. |
| `probe` | Une lecture inoffensive qui ne prend aucun argument et prouve que la connexion fonctionne. Elle doit figurer dans `tools.read`. |
| `note` | Environ cinq lignes pour l’agent : à quoi sert le système et comment ses outils s’articulent. Au plus 600 caractères. |
| `source` | La page de documentation de l’éditeur pour le serveur ou l’API. |
| `reviewed` | La date de votre vérification en direct. |

## Les règles que suit chaque entrée

1. **Le serveur ou l’API propre à l’éditeur.** Aucun relais tiers, aucun service « toutes les applications en un ».
2. **Aucun secret.** Aucune clé, aucun jeton, aucun mot de passe ni secret client nulle part dans le fichier. Un test refuse les valeurs qui ressemblent à un secret.
3. **Un outil sans marque de lecture seule est une écriture, et une écriture demande toujours l’accord de la personne.** Vous ne pouvez lister un outil sous `read`
   qu’après avoir vérifié qu’il ne fait que lire, et seulement tant que les outils du serveur correspondent encore à votre examen (section suivante).
4. **Le plus petit périmètre.** D’abord les périmètres de lecture ; les périmètres d’écriture seulement quand un agent doit modifier quelque chose.
5. **Les données d’autres personnes sont nommées.** Un outil qui montre ou modifie les dossiers d’autres personnes est listé sous `personal_data`.
6. **Le texte venant du serveur n’est pas fiable.** La plateforme coupe chaque description d’outil à 1 200 caractères et retire les
   formules qui ressemblent à des instructions avant que le modèle ne la lise. Ne copiez pas les descriptions du serveur dans `note` ; écrivez vos propres mots.

Chaque outil de `tools` figure dans exactement une des deux listes, `read` ou `write`. Chaque adresse est en https et publique : pas d’adresse IP, pas de
`localhost`, pas de nom d’hôte privé ou interne.

## L’empreinte examinée

Un serveur peut modifier un outil après votre examen : un nouveau paramètre, une nouvelle description, un comportement différent derrière le même
nom. Votre liste `read` n’est donc valable que pour les outils tels que vous les avez vus. La vérification en direct calcule le hachage du nom, de la description
et du schéma d’entrée de chaque outil de lecture, exactement comme le serveur les sert, et affiche une seule empreinte pour l’ensemble. Vous la collez dans
`tools.reviewed_digest`.

Chaque fois que l’agent d’une personne liste les outils du serveur, la plateforme recalcule le hachage des outils de lecture. Si l’empreinte est toujours la vôtre,
vos lectures sont des lectures. Si un outil de lecture a changé ou a disparu, chaque outil de l’entrée compte de nouveau comme une écriture (sauf si le
serveur le marque lui-même en lecture seule) : chaque appel demande donc l’accord de la personne, et le designer est averti que le serveur a changé depuis son
examen. Un nouvel outil qui ne figure pas dans votre entrée est toujours une écriture. Ajouter des outils d’écriture sur le serveur n’annule pas votre examen.

Quand cela arrive, relancez la vérification en direct, regardez ce qui a changé, et envoyez une pull request avec la nouvelle empreinte.

## Lancer les vérifications hors ligne

Elles s’exécutent dans la suite de tests pour chaque entrée, sans réseau :

```bash
.venv/bin/python -m pytest tests/connections -q
```

Elles vérifient que chaque entrée est conforme au format, ne contient aucune valeur qui ressemble à un secret, ne nomme que des adresses https publiques,
liste chaque outil dans exactement une classe, et a son sondage (`probe`) parmi les lectures. La préparation de la suite de tests est décrite dans
`CONTRIBUTING.md`.

Si vous modifiez le format lui-même (`agentogami/connections.py`), réécrivez le schéma et validez-le (commit) :

```bash
.venv/bin/python -c "from pathlib import Path; from agentogami.connections import schema_text; Path('agentogami/schemas/connection-entry.schema.json').write_text(schema_text())"
```

## Lancer la vérification en direct

La vérification en direct parle au serveur de l’éditeur avec votre propre compte de test. C’est un script et non un test, parce que la suite de tests
reste hors ligne.

```bash
# a key entry: the key comes from the environment, never from an argument, and is never printed
CONNECTION_KEY='<your test account key>' .venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml

# a sign-in entry: your browser opens the vendor's sign-in page
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

Elle lance les vérifications hors ligne, se connecte avec le code de connexion propre à la plateforme (ou votre clé), liste les outils du serveur, appelle
le sondage, et affiche :

- chaque outil que le serveur liste, la classe que lui donne votre entrée, et si le serveur le marque en lecture seule ;
- si le sondage a répondu ;
- le `reviewed_digest` de vos outils de lecture. Au premier passage, vérifiez que chaque outil de lecture ne fait que lire, collez l’empreinte dans
  l’entrée, et relancez la vérification. Elle réussit quand chaque outil listé est servi, que le sondage a répondu et que l’empreinte correspond.

Pour une connexion, le navigateur revient vers une adresse à usage unique sur votre machine (127.0.0.1, sur un port que choisit le système). Le
jeton reste dans la mémoire du script et n’est jamais écrit ni affiché. Utilisez un compte de test sans données réelles de clients.

## Ce qu’il faut mettre dans votre pull request

- Seulement le fichier d’entrée `agentogami/data/connections/<slug>.yaml`.
- Le résultat de la vérification en direct (il ne montre aucune clé ni aucun jeton), et la date à laquelle vous l’avez lancée.
- Une ligne par outil de lecture disant pourquoi il ne fait que lire, et une ligne par outil `personal_data` disant les données de qui il touche.
- La page de documentation de l’éditeur pour le serveur (la même que `source`).

Un mainteneur relance la vérification en direct avant de fusionner.

L’exemple détaillé ci-dessous se termine par ce texte rempli.

## Un exemple détaillé

Cet exemple suit une entrée du début à la fin. « Example Bookings » est inventé : il n’existe pas, ses adresses sont
sous `example.com` (réservé aux exemples), et son fichier se trouve avec les tests, dans
`tests/connections/example_bookings.yaml`, jamais dans `agentogami/data/connections/`. La suite de tests sert ses trois outils
depuis un petit serveur de remplacement sur votre propre machine ; le résultat ci-dessous est donc ce que les vérifications affichent réellement pour lui. Votre propre
entrée va dans `agentogami/data/connections/<slug>.yaml` et est vérifiée contre le vrai serveur de l’éditeur.

### Ce qui peut être ajouté aujourd’hui

Aujourd’hui, une entrée peut décrire un serveur MCP distant auquel une personne se connecte (`auth.type: oauth`) ou qui prend une clé que la
personne colle (`auth.type: key`). Le designer peut trouver ces entrées et ouvrir leur carte de connexion, et la vérification en direct
s’exécute sur elles. Les autres types de connexion (une simple API web, un serveur qui exige d’abord un client enregistré chez l’éditeur, et d’autres) sont suivis dans les issues publiques du projet. Une entrée d’un autre type est acceptée par le format et
montrée par la recherche du designer, mais sa carte n’est pas ouverte depuis le catalogue et la vérification en direct ne s’exécute pas sur elle.

### 1. Écrire l’entrée

Lisez la page de documentation de l’éditeur pour son serveur MCP : son adresse, comment une personne se connecte, et les périmètres qu’il demande.
Écrivez ensuite le fichier. Laissez `reviewed_digest` de côté pour le moment (la vérification en direct vous le donne à l’étape 4) ; le fichier complet, tel qu’il est
après l’étape 4, est :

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

### 2. Décider lecture ou écriture pour chaque outil

Lisez la description et les paramètres de chaque outil tels que le serveur les sert (la vérification en direct les liste). Un outil est une lecture
seulement si l’appeler ne peut rien changer nulle part : il ne crée pas, ne modifie pas, n’envoie pas, ne réserve pas, ne paie pas et ne supprime pas, et il ne déclenche pas
quelque chose qui le fait. Si vous avez un doute, c’est une écriture ; une écriture demande seulement l’accord de la personne avant chaque appel, donc l’erreur
coûte un clic, alors qu’une lecture à tort coûte un changement que personne n’a approuvé.

Pour Example Bookings :

- `list_event_types` est une lecture : il renvoie les types de rendez-vous qui peuvent être réservés et ne prend aucun paramètre.
- `get_availability` est une lecture : il renvoie les créneaux libres d’un type de rendez-vous ; son seul paramètre ne fait que choisir lequel.
- `create_booking` est une écriture : il réserve un créneau, ce qui modifie le calendrier et prévient la personne réservée. Il prend un nom
  et une adresse e-mail ; il figure donc aussi dans `personal_data`.

Le sondage est une lecture qui n’a besoin d’aucun paramètre, pour que la vérification puisse l’appeler sans rien : ici `list_event_types`.

### 3. Lancer les vérifications hors ligne

```bash
.venv/bin/python -m pytest tests/connections -q
```

Elles réussissent quand chaque entrée, la vôtre comprise, suit le format et les règles :

```text
............................................                            [100%]
44 passed in 4.71s
```

(Le nombre augmente à mesure que des entrées et des vérifications sont ajoutées.) Un échec nomme l’entrée et le problème, par exemple
`reach.url is not an https address`.

### 4. Lancer la vérification en direct et coller l’empreinte

```bash
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

Au premier passage, aucune empreinte ne correspond encore : la vérification affiche donc celle à coller et ne réussit pas :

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

Vérifiez que la liste correspond à votre entrée et que chaque outil marqué `read` ne fait vraiment que lire (étape 2). Copiez ensuite la valeur
de la ligne `reviewed_digest:`, `sha256:` compris, dans `tools.reviewed_digest`, et relancez la vérification :

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
PASSED: paste this output into your pull request.
```

L’empreinte est la même sur toutes les machines pour les mêmes outils : un mainteneur qui lance la vérification obtient donc la même ligne. Si
l’éditeur modifie plus tard un outil de lecture, l’empreinte ne correspond plus et ces outils redemandent l’accord de la personne jusqu’à ce que quelqu’un les examine
et envoie la nouvelle empreinte.

### 5. Ouvrir la pull request

La pull request ne contient que le fichier d’entrée. Son texte, rempli pour Example Bookings :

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

## Suite

- Prêt à l’envoyer ? Lisez [CONTRIBUTING.md](../../../CONTRIBUTING.md) pour les étapes de la pull request.
- Voir comment un agent utilise ses outils : [Outils gouvernés et MCP](../../MCP-AND-TOOLS.md).
