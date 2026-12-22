---
translation:
  source: 589589d83cc9
  status: "draft, needs a native reader"
---
# Comment un agent fonctionne ici

Pour qui : les développeurs qui connaissent les boucles d’agent dans un autre framework · 16 minutes

Ce guide suit un tour de conversation à travers le moteur. Il répond ensuite aux questions qu’un développeur se pose juste après : ce que voit le modèle, ce qu’est un auxiliaire, ce qui se passe pendant qu’une exécution attend, et qui peut approuver une écriture.

Il est écrit pour un lecteur qui sait déjà comment fonctionne une boucle d’agent dans un autre framework. Les chemins partent de la racine du dépôt. Chaque affirmation nomme le fichier qui l’implémente, et la section 6 nomme le test qui prouve chaque garantie.

## L’agent de ce guide

Un agent est un dossier avec deux types de fichiers. `agent.yaml` dit ce qu’est l’agent. Les outils Python sont ce qu’il peut faire. Le plus petit exemple est `examples/assist_minimal/` :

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

L’endroit où l’agent tourne, les fournisseurs qu’il utilise et l’emplacement de ses clés se trouvent dans `examples/assist_minimal/deploy/dev.yaml`, jamais dans `agent.yaml`. L’outil est une fonction async marquée `@tool(ToolSpec(...))` (`examples/assist_minimal/tools.py`). Pour vérifier le dossier :

```bash
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

Vous ne construisez jamais vous-même l’agent PydanticAI. `agentogami/kernel/compose/composer.py` le construit à partir de la spec. `agentogami/kernel/compose/engine.py` en fixe les pièces : la capacité de dispatch tout à l’extérieur, une protection du modèle tout à l’intérieur, et un modèle gouverné fourni par le gateway. Au démarrage d’une exécution, le runtime vérifie que l’agent qu’il a en main est bien celui que la composition a construit, et refuse tout autre (`agentogami/kernel/runtime/lifecycle.py`).

Un client démarre une exécution en HTTP. `POST /api/sessions/{session_id}/runs` avec `input` et `request_key` renvoie un identifiant d’exécution. `GET /api/runs/{run_id}` renvoie son statut et son résultat (`agentogami/hosts/api.py`).

## 1. Un tour, étape par étape

```text
message
  |
  v
démarrage : déduplication, une exécution active par session, ligne d’exécution écrite
  |
  v
+-> construire la requête : couches 1 à 8               (section 2)
|     |
|     v
|   gateway : ajuster, admettre et valider, envoyer, régler   chaque appel de modèle
|     |
|     v
|   enregistrer la réponse et ses appels d’outils       avant l’exécution d’un outil
|     |
|     v
|   chaque appel d’outil : dispatch                     chaque appel d’outil
|     valider, préparer, politique, jeton, exécuter, enregistrer
|     |
|     v
|   enregistrer les résultats et la requête suivante
+---+  le modèle a appelé des outils : on recommence un tour de boucle
    |
    v
  aucun appel d’outil : la réponse met fin au tour
  (ou une limite, une annulation, une erreur ou une attente : section 4)
```

**1. L’exécution démarre.** `Runtime.start` (`agentogami/kernel/runtime/lifecycle.py`) écrit l’exécution en une seule unité de travail. La même clé de requête avec le même corps est la même exécution : un client qui a perdu la réponse récupère donc son exécution. Une session a au plus une exécution active. La ligne d’exécution contient son périmètre : les outils qu’elle peut appeler, ses limites et son échéance. Un worker (`agentogami/hosts/worker.py`) prend l’exécution en charge avec un bail (lease) et la pilote. Il renouvelle le bail toutes les 10 secondes, et le bail dure 30 secondes (`agentogami/hosts/settings.py`).

**2. La requête est construite** à partir de la spec et de l’historique enregistré, en huit couches (section 2).

**3. Le gateway admet et enregistre la requête.** `GovernedModel.request` (`agentogami/kernel/gateway/model.py`) suit ces étapes dans l’ordre :

- Il retrouve l’exécution. Une requête sans exécution est refusée et n’est jamais envoyée.
- Il ajuste la requête à la fenêtre du modèle. Une requête qui ne peut pas tenir termine l’exécution par `limit_reached(context)` avant que quoi que ce soit ne soit réservé.
- Il admet la requête. `Budget.admit` (`agentogami/kernel/budget/brake.py`) retient le coût dans le pire des cas sur les lignes de budget de l’exécution, compte la requête de modèle, et vérifie l’échéance et le temps actif. Cela est validé dans sa propre transaction avant l’envoi. Un refus déclenche l’arrêt du noyau, jamais une erreur de fournisseur que le SDK pourrait réessayer.
- Il envoie la requête avec l’identifiant de la tentative dans un en-tête. Aucune transaction n’est ouverte pendant l’appel.
- Il règle selon l’usage que la réponse rapporte, dans une nouvelle transaction. Lorsque le résultat est inconnu, par exemple après un délai dépassé ou un flux coupé, toute la retenue reste en place.

Les nouvelles tentatives et les replis appartiennent aussi au gateway. Il y a au plus 3 tentatives par modèle, et chaque nouvelle tentative ou chaque repli est une nouvelle tentative, admise de nouveau (`agentogami/kernel/gateway/retry.py`). Les clients de fournisseurs sont construits avec `max_retries=0` (`agentogami/kernel/gateway/build.py`). Aucun autre module n’importe un SDK de fournisseur (`.importlinter`).

**4. Le modèle répond, et la réponse est d’abord enregistrée.** Le texte est diffusé en flux aux spectateurs à mesure qu’il arrive (`agentogami/kernel/runtime/execution.py`). Avant l’exécution du moindre outil, le runtime enregistre la réponse et une ligne par appel d’outil, compte les appels par rapport à la limite de l’exécution et lance la vérification d’absence de progrès, le tout en une seule validation (`_frontier` dans `agentogami/kernel/runtime/lifecycle.py`). Si le processus meurt après ce point, la réponse enregistrée est ce qui s’est passé.

**5. Chaque appel d’outil passe par dispatch.** `KernelToolCapability` (`agentogami/kernel/dispatch/capability.py`) enveloppe chaque appel d’outil. Pour chaque appel, il fait ceci :

1. Si l’exécution s’est arrêtée, l’appel est ignoré avec un avis.
2. L’outil doit figurer dans le registre (`agentogami/kernel/dispatch/registry.py`). Un outil sans déclaration est refusé, et le modèle reçoit une erreur.
3. Les arguments sont validés par rapport au modèle d’entrée de l’outil. Un échec est une nouvelle tentative comptée pour le modèle.
4. L’appel est recherché par son exécution et son identifiant d’appel : un appel rejoué retrouve ainsi son opération enregistrée.
5. L’appel est préparé : arguments canoniques, une empreinte et un identifiant d’opération (`agentogami/kernel/dispatch/prepare.py`).
6. La politique décide Allow, Ask ou Deny. La règle la plus stricte l’emporte, et une erreur vaut Deny (`agentogami/kernel/policy/evaluation.py`). Un refus est le résultat de l’appel et compte dans la limite de refus de l’exécution.
7. Une lecture est bornée par la plus petite valeur entre le délai d’expiration de l’outil et le temps restant à l’exécution. Un jeton à usage unique est émis pour exactement cet appel et ces arguments (`agentogami/kernel/dispatch/ledger.py`). Le corps de l’outil ne s’exécute que s’il détient le jeton (`agentogami/kernel/dispatch/guard.py`).
8. Une écriture passe d’abord par une transaction d’admission (`agentogami/kernel/dispatch/admission.py`). Les sections 4 à 6 la décrivent.
9. Le résultat est enregistré avant d’être montré au modèle.

**6. Le résultat revient.** Un résultat qui dépasse la limite de taille de l’outil est enregistré, et le modèle reçoit un bloc `<persisted-output>` qui le désigne (`agentogami/kernel/dispatch/spill.py`). Avant la requête suivante, le runtime valide un point de reprise : les résultats d’outils, la requête suivante, le temps utilisé et le nombre de refus (`_checkpoint` dans `agentogami/kernel/runtime/lifecycle.py`). Puis la boucle repart à l’étape 2.

**7. La boucle se termine.** L’exécution est `completed` quand le modèle répond sans appel d’outil. Elle se termine aussi quand elle atteint une limite (`LimitReason` dans `agentogami/contracts.py` : `budget`, `model_requests`, `tool_calls`, `active_time`, `deadline`, `context`, `denials`, `no_progress`), quand elle est annulée, quand une erreur la fait échouer, ou quand elle attend (section 4). Aux limites de requêtes de modèle et d’appels d’outils, le moteur envoie une dernière requête sans outils, pour que le modèle puisse écrire un résumé (`agentogami/kernel/budget/summary.py`). Les autres arrêts (argent, temps, refus et absence de progrès) n’émettent pas cette requête.

## 2. Les couches de contexte, et ce qui est mis en cache

Chaque requête est assemblée dans cet ordre, la partie stable d’abord (`agentogami/kernel/context/layers.py`) :

| Couche | Ce qu’elle contient | Où |
|---|---|---|
| 1 | Instructions de la plateforme : qui est l’agent, règles d’usage des outils, règle du contenu non fiable, honnêteté sur les limites. Une constante de la version. | `agentogami/kernel/context/layers.py` |
| 2 | Instructions du profil : un texte par profil. | `agentogami/kernel/context/layers.py` |
| 3 | Les `instructions` de `agent.yaml`, telles quelles. Viennent ensuite un bloc de consignes pour chaque capacité activée et le bloc MCP quand la spec liste un serveur. | `agentogami/capabilities/guidance.py`, `agentogami/kernel/compose/mcp.py` |
| 4 | Noms et descriptions des compétences. | `agentogami/capabilities/skills/loader.py` |
| 5 | Définitions des outils : les outils que le périmètre de l’exécution autorise, triés par nom. | `agentogami/kernel/context/tools.py` |
| 6 | Historique, détenu par le serveur. | `agentogami/kernel/context/pairs.py` |
| 7 | Résultats des outils marqués non fiables, enveloppés comme des données, et l’état volatil propre au client. | `agentogami/kernel/context/tail.py`, `agentogami/kernel/context/volatile.py` |
| 8 | L’avis d’absence de progrès tant qu’une série dure, et un bloc d’état avec ce qu’il reste des limites de l’exécution là où il est activé. | `agentogami/kernel/context/tail.py` |

La couche 5 ne fait que masquer des outils au modèle. Un appel à un outil masqué atteint tout de même dispatch, qui le refuse et le compte.

Dans la couche 6, les appels d’outils et leurs résultats sont conservés en paires entières : aucune requête ne part avec un appel dont le résultat manque (`agentogami/kernel/context/pairs.py`). Les anciens résultats d’outils sont raccourcis, et les originaux enregistrés restent intacts (`agentogami/kernel/context/shortening.py`). Un agent qui déclare un rôle de modèle `summarizer` voit aussi ses tours les plus anciens résumés quand une requête dépasse 75 % de la fenêtre du modèle, ou 50 % pour les fenêtres de 512 000 tokens ou plus (`agentogami/kernel/context/planning.py`, `agentogami/kernel/compose/compaction.py`).

La couche 7 enveloppe chaque résultat d’un outil non fiable dans un bloc `<untrusted_tool_result>` qui indique au modèle que ce sont des données, pas des instructions. L’étiquette est posée sur la copie de la requête. Le résultat enregistré n’est pas modifié.

Ce qui est mis en cache :

- Les couches 1 à 5 ne contiennent ni heure, ni identifiant, ni état propre à une étape. Une même spec donne les mêmes octets à chaque requête (`agentogami/kernel/context/layers.py`).
- Sur le protocole Anthropic, le gateway place un marqueur de cache sur le prompt système, qui couvre aussi les définitions d’outils, et sur les trois messages utilisateur les plus récents. Quatre est la limite du fournisseur (`agentogami/kernel/gateway/cache.py`). Le réglage `cache` de chaque modèle dans le fichier de déploiement vaut `auto`, `on` ou `off`. `auto` ne marque que les requêtes adressées à l’API propre à l’éditeur. Le protocole OpenAI n’a pas de marqueurs : le gateway envoie donc à la place un `prompt_cache_key` par conversation.
- Un déploiement a une seule durée de marqueur, `5m` par défaut ou `1h`. Une exécution qu’aucune personne n’attend, comme un auxiliaire, un déclencheur ou une tâche, utilise toujours `5m`. Un rôle à usage unique, comme l’évaluateur ou le résumeur, n’envoie aucun marqueur (`agentogami/kernel/gateway/cache.py`).
- Le texte que les couches 7 et 8 énoncent est enregistré avec la requête qui l’a énoncé, et chaque requête suivante le renvoie au même endroit. Il n’est énoncé de nouveau que s’il change (`agentogami/kernel/context/tail.py`, `agentogami/kernel/events/stated.py`). Les octets de l’historique ne changent donc pas d’une étape à l’autre.
- Certains changements de préfixe sont voulus : un résumé, un ancien résultat raccourci, une nouvelle liste d’outils. Le gateway n’envoie jamais un bloc de réflexion qui a été écrit sous un autre préfixe (`agentogami/kernel/gateway/thinking.py`).

## 3. Un auxiliaire

Un auxiliaire est une seconde exécution, démarrée par un appel d’outil de la première. L’outil est `delegate` (`agentogami/kernel/dispatch/children.py`). L’agent liste ses auxiliaires dans `agent.yaml` sous `capabilities.delegation.helpers`, chacun avec un nom, une description et des instructions, et fixe `limits.max_depth: 1`. Le parent appelle `delegate` avec le nom d’un auxiliaire et un seul texte, `input`.

**Ce qu’il reçoit.** Uniquement ce texte. L’auxiliaire démarre dans une nouvelle session sans historique (`agentogami/kernel/runtime/children.py`). Le moteur déduit sa spec de celle du parent : les mêmes modèles, la même politique et la même devise de budget, seulement les capacités de recherche dans les connaissances, de lecture du web et de boutique, et la consigne de répondre par un court rapport (`agentogami/hosts/designed_delegation.py`). Il s’exécute comme la même personne, avec un périmètre plus étroit : des outils de lecture seulement, une part des limites du parent, et une échéance qui n’est pas postérieure à celle du parent. Ses appels de modèle et ses appels d’outils passent par le même gateway et le même dispatch. Les limites sont décrites dans [ARCHITECTURE.md](../../ARCHITECTURE.md).

**Ce qui revient.** Le texte final de l’auxiliaire, dans un reçu avec son identifiant d’exécution, son statut, sa sortie, toute sortie partielle et la limite atteinte, le cas échéant (`child_outcome` dans `agentogami/kernel/runtime/children.py`). L’appel d’outil du parent l’attend.

**Pourquoi le rapport est un texte non fiable.** Un auxiliaire lit du contenu que le parent ne voit jamais, comme des pages web et des documents. Ce contenu peut contenir du texte qui cherche à donner des ordres. Le rapport est une donnée. Les deux outils enfants, `delegate` et `deep_search`, déclarent leur résultat `untrusted` (`agentogami/kernel/dispatch/children.py`). La requête suivante du parent enveloppe le rapport dans le même bloc `<untrusted_tool_result>` que tout texte récupéré (`agentogami/kernel/context/tail.py`). La description de l’outil `delegate` dit elle-même au parent que le rapport est le compte rendu de l’auxiliaire, à vérifier avant de le transmettre (`agentogami/hosts/designed_delegation.py`). Le test est `tests/kernel/runtime/test_child_tool.py`.

La recherche approfondie n’est aujourd’hui qu’un chemin de développement. C’est un auxiliaire fixe, avec des outils web uniquement, sur le profil `research` dans un déploiement `dev`. Son rapport n’est accepté que si ses sources sont bien celles que l’exécution de l’auxiliaire a réellement citées (`agentogami/hosts/deep_search.py`).

## 4. Ce qui se passe pendant qu’une exécution attend

**Pour une approbation.** Quand la politique dit Ask, dispatch valide une ligne d’opération et une ligne d’approbation, puis lève l’exception `ApprovalRequired` du SDK (`agentogami/kernel/dispatch/capability.py`, `agentogami/kernel/policy/requests.py`). L’exécution termine son segment en `waiting_approval` et rend son worker (`agentogami/kernel/runtime/lifecycle.py`). Rien n’attend en mémoire. Une personne liste les cartes avec `GET /api/approvals` et en décide une avec `POST /api/approvals/{approval_id}` (`agentogami/hosts/approval_routes.py`). Quand la dernière approbation en attente de l’exécution est décidée, l’exécution est marquée à reprendre et un worker la prend en charge (`approvals_decided` dans `agentogami/kernel/runtime/lifecycle.py`). Les décisions reviennent depuis des lignes enregistrées, jamais depuis le texte du modèle (`agentogami/kernel/runtime/approval_resume.py`). Chaque appel approuvé passe ensuite par l’admission. Une approbation que personne ne décide expire, et une exécution qui dépasse son échéance se termine par `limit_reached(deadline)` (`sweep_approvals` et `sweep_deadlines` dans le même fichier).

**Pour une personne.** Un agent qui a besoin d’une réponse termine son tour par une question comme sortie : jusqu’à cinq questions, avec jusqu’à quatre choix chacune (`agentogami/kernel/compose/questions.py`). Le tour se termine. La réponse de la personne démarre une nouvelle exécution dans la même session. Un transfert au personnel (`agentogami/capabilities/handoff/descriptor.py`) fonctionne comme une approbation : l’exécution attend que le personnel prenne le dossier en charge ou le clôture.

**Après un plantage.** Un worker maintient son bail en vie pendant qu’il tourne. Quand le processus meurt, le bail expire et le scanner reprend l’exécution : la génération augmente de un, de sorte que les écritures ultérieures de l’ancien worker sont refusées, et le statut devient `interrupted` (`recover` dans `agentogami/kernel/runtime/lifecycle.py`, `agentogami/kernel/runtime/lease.py`).

Le scanner examine ensuite chaque écriture qui a été admise mais n’a aucun résultat enregistré (`agentogami/kernel/dispatch/reconciliation.py`). Il ne renvoie jamais une telle écriture à l’aveugle. Ce qu’il fait dépend de la classe d’effet de l’outil (`EffectClass` dans `agentogami/contracts.py`, `agentogami/kernel/dispatch/followup.py`) :

| Classe d’effet | Une écriture dont le résultat est inconnu |
|---|---|
| `WRITE_IDEMPOTENT` | Le même appel est renvoyé avec la même clé d’idempotence, seulement dans la fenêtre que l’outil déclare. |
| `WRITE_RECONCILABLE` | Le `lookup_outcome` de l’outil s’exécute d’abord. Un nouvel envoi ne suit que si la recherche montre que l’écriture n’a pas eu lieu. |
| `WRITE_UNSAFE` | L’opération devient `unknown`. Rien n’est renvoyé. |

Une écriture qui reste inconnue place l’exécution en `needs_reconciliation`, et elle ne reprend pas toute seule. Une personne autorisée à agir sur l’espace de travail de l’exécution enregistre `applied` ou `not_applied` (`POST /api/operations/{op_id}/resolve`, `agentogami/hosts/unknown_routes.py`). Un opérateur peut faire de même avec `agentogami reconcile`. Cet enregistrement n’est qu’une preuve : rien n’est envoyé.

La reprise est une demande explicite, `POST /api/runs/{run_id}/resume` (`agentogami/hosts/api.py`). La prise en charge suivante charge les messages enregistrés de l’exécution et continue. Un appel que le modèle a fait et auquel dispatch n’a jamais répondu repasse par dispatch comme un nouvel appel. Une lecture s’exécute de nouveau. Une écriture est évaluée comme un nouvel appel. Une opération déjà validée renvoie son résultat enregistré. Aucun résultat n’est jamais inventé.

## 5. Les approbations : où elles se placent, à quoi elles sont liées, qui les donne

**Où elles se placent.** Une approbation n’est pas un drapeau dans la boucle du modèle ni du code à l’intérieur d’un outil. Elle se place dans dispatch et dans la politique, entre l’appel du modèle et le corps de l’outil. Le corps de l’outil ne voit jamais un appel qui n’a pas été admis. Le moteur n’utilise pas les interrupteurs d’approbation propres au SDK, parce qu’ils différeraient un appel avant que dispatch puisse l’examiner (`AGENTS.md`). Il y a trois parties :

1. La décision. `evaluate` renvoie Ask quand la règle `approval` de l’outil le demande (`ApprovalAlways`, ou `ApprovalWhen` avec un prédicat sur les arguments), ou quand la classe d’effet de l’outil est inconnue (`agentogami/kernel/policy/evaluation.py`).
2. La carte. La ligne d’opération (écrite uniquement par dispatch) et la ligne d’approbation (écrite uniquement par la politique) sont validées avant la pause de l’exécution.
3. L’usage. L’approbation est consommée à l’intérieur de la transaction d’admission, avec la retenue de budget et l’intention validée (`agentogami/kernel/dispatch/admission.py`, `agentogami/kernel/policy/consume.py`).

**À quoi elle est liée.** La ligne d’approbation contient l’identifiant d’opération, la version de l’outil, le demandeur, la règle de relecteur, une expiration qui n’est pas postérieure à l’échéance de l’exécution, et une empreinte. L’empreinte est un SHA-256 calculé sur le client, le principal, l’outil, sa version, les arguments canoniques, la ressource et les préconditions (`action_digest` dans `agentogami/kernel/dispatch/prepare.py`). À l’admission, `consume` compare chacun de ces éléments à l’appel sur le point de s’exécuter. Une différence est refusée. Une approbation sert une seule fois. L’écran du relecteur envoie l’empreinte de ce qu’il a montré, et une empreinte différente est un conflit qui ne change rien (`agentogami/kernel/policy/decisions.py`). Une nouvelle version d’un outil remplace les approbations en attente de l’ancienne (`agentogami/kernel/policy/approval_lifecycle.py`).

**Qui peut en donner une.** Seulement une personne dotée d’un principal utilisateur. Un modèle, un outil, un auxiliaire ou un service ne le peut pas, parce que la route de décision exige le jeton Bearer d’une personne et qu’aucun outil ne l’atteint (`agentogami/hosts/approval_routes.py`). L’autorité en cours du déploiement est lue au moment de la décision, puis de nouveau à l’admission (`agentogami/kernel/policy/decisions.py`, `agentogami/kernel/policy/consume.py`) :

- La personne doit avoir un rôle que nomme la règle de relecteur de la carte, et ne peut pas être le demandeur quand la règle dit `not_requester`.
- Une carte pour un outil de classe exécution, ou pour un outil qui exige le personnel du client, exige un membre du personnel du client.
- Une carte créée par l’arrêt pour absence de progrès ne peut être décidée que par la personne qui l’a demandée.
- Pour certains outils, seul le demandeur ou un administrateur décide de la carte.
- Un seul relecteur décide. Une règle qui en exige plusieurs est refusée.

Le personnel peut aussi enregistrer une règle qui approuve par code les appels correspondants, à l’intérieur de la transaction d’admission, jusqu’à une limite quotidienne. Elle ne s’applique qu’aux écritures des connecteurs des agents construits, des outils personnalisés et des e-mails. L’approbation qu’elle écrit nomme la règle, pas une personne (`agentogami/kernel/policy/by_rule.py`).

## 6. Ce que le moteur garantit, et le test de chaque garantie

| Garantie | Implémentée dans | Prouvée par |
|---|---|---|
| Chaque appel de modèle est admis et enregistré avant d’être envoyé. Une admission refusée n’envoie rien. Les nouvelles tentatives, les replis et les flux ont chacun leur propre enregistrement de tentative. | `agentogami/kernel/gateway/model.py`, `agentogami/kernel/budget/brake.py` | `tests/kernel/gateway/test_governed_model.py` (l’enregistrement existe à l’envoi ; aucun envoi en cas de refus), `tests/conformance/test_a1_model_census.py` (chaque requête au fournisseur correspond à exactement une tentative) |
| Seul le gateway atteint un fournisseur. | `agentogami/kernel/gateway/build.py` | `tests/kernel/gateway/test_gateway_choke_point.py`, `tests/test_import_contracts.py` |
| Chaque appel d’outil passe par dispatch et détient un jeton. Un outil sans déclaration ne s’exécute jamais. | `agentogami/kernel/dispatch/capability.py`, `agentogami/kernel/dispatch/guard.py` | `tests/conformance/test_a2_tool_census.py` |
| Chaque écriture s’exécute sous une approbation pour ses arguments exacts, la version de l’outil et le demandeur. Un argument modifié, une version modifiée, une approbation expirée ou une seconde utilisation est refusé, et l’effet n’a lieu qu’une fois. | `agentogami/kernel/dispatch/admission.py`, `agentogami/kernel/policy/consume.py` | `tests/conformance/test_b2_binding.py`, `tests/conformance/test_b1_durable_approval.py` (pause, arrêt brutal du processus, redémarrage, approbation : une seule exécution), `tests/kernel/runtime/test_dispatch_admission.py` |
| Seule une personne que le déploiement connaît actuellement, avec un rôle que nomme la carte, peut approuver. | `agentogami/kernel/policy/decisions.py` | `tests/kernel/runtime/test_approval_decisions.py` (`test_decision_uses_current_exact_authority`) |
| Une écriture incertaine n’est jamais renvoyée à l’aveugle. Après une réponse perdue ou un plantage, elle est résolue par la même clé, par une recherche ou par une personne, selon la classe d’effet. | `agentogami/kernel/dispatch/followup.py`, `agentogami/kernel/dispatch/reconciliation.py` | `tests/conformance/test_b3_lost_response.py`, `tests/conformance/test_b4_crash_points.py` |
| Un écrivain par table. Le code du noyau n’écrit une table que depuis le paquet qui la possède. | `agentogami/kernel/state/writers.py` | `tests/kernel/state/test_state_single_writer.py`, `tests/kernel/state/test_state_writer_map_lint.py` |

L’agent d’un développeur peut lancer la suite de conformité livrée dans le paquet contre sa propre composition avec `agentogami test` (`agentogami/hosts/test.py`). `CONTRIBUTING.md` explique comment.

## Suite

- [Architecture](../../ARCHITECTURE.md) : les paquets, les points de passage obligés et les douze règles.
- [Outils gouvernés et MCP](../../MCP-AND-TOOLS.md) : écrire un outil et une approbation.
- [Paramètres de référence](../../REFERENCE-PARAMETERS.md) : chaque valeur par défaut et chaque limite.
