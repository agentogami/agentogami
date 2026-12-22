---
translation:
  source: 43283e94a90d
  status: "draft, needs a native reader"
---
# Architecture et invariants de gouvernance

Pour qui : les contributeurs et les relecteurs qui ont besoin de la carte du système · 7 minutes

Agentogami sépare l’**ingénierie conversationnelle des agents** (confiée au Brain résident, dans [`clients/brain/`](../../../clients/brain)) de la **gouvernance déterministe à l’exécution** (appliquée par [`agentogami/kernel/`](../../../agentogami/kernel) et [`agentogami/hosts/`](../../../agentogami/hosts)).

```mermaid
flowchart TB
    subgraph Surface["Interfaces utilisateur et développeur"]
        UI["Studio, interface web (ui/)"]
        API["API /v1 compatible OpenAI"]
        MCP["HTTP streamable /mcp (Claude, Cursor, VS Code)"]
        SDK["SDK TypeScript (sdk/typescript/)"]
    end

    subgraph Host["Couche hôte (agentogami/hosts/)"]
        HTTP["Hôte FastAPI HTTP / SSE et authentification"]
        EVAL["Exécuteur d’autotests et évaluateur calibré"]
        APP["Appliance et déployeur de mise en ligne"]
    end

    subgraph Clients["Agents sur un seul moteur (jamais forké)"]
        BRAIN["Le Brain (clients/brain/, profil opérateur)"]
        AGENT["Agents métier livrés (agent.yaml + tools/)"]
    end

    subgraph Kernel["Noyau gouverné (agentogami/kernel/ sur PydanticAI)"]
        COMP["Composition et ajustement du contexte"]
        GW["Gateway de modèles (réservation de budget, max_retries=0, repli, cache)"]
        DISP["Dispatch des outils (périmètres, approbations humaines liées à un hachage, intentions durables)"]
        STATE["État à écrivain unique et événements en outbox"]
    end

    subgraph Infra["Services et capacités sous-jacents"]
        PG[("PostgreSQL 16 + pgvector")]
        SBX["Bac à sable isolé voisin (--network none)"]
        EXT["Fournisseurs (Anthropic, OpenAI, OpenRouter, local, Bedrock, Foundry)"]
    end

    Surface --> Host
    Host --> Clients
    Clients --> COMP
    COMP --> GW
    COMP --> DISP
    GW --> EXT
    DISP --> SBX
    GW --> STATE
    DISP --> STATE
    STATE --> PG
```

---

## Cycle de vie d’une écriture : approbation et exécution idempotente

```mermaid
sequenceDiagram
    participant U as Relecteur humain (Studio)
    participant H as Hôte HTTP
    participant D as Dispatch du noyau
    participant DB as PostgreSQL (écrivain unique)
    participant T as Outil de destination externe

    Note over D,DB: 1. Le modèle propose un appel d’outil WRITE_RECONCILABLE
    D->>DB: Enregistre la ligne d’approbation en attente + hachage SHA-256 des arguments exacts montrés
    D-->>H: L’exécution se met en pause (status = waiting_approval)
    U->>H: Clique sur Approuver (HTTP POST authentifié avec le hachage du contenu)
    H->>DB: Enregistre l’événement user_confirmed vérifié (jamais appelable par le LLM ni par MCP)
    D->>DB: Revérifie l’autorisation actuelle + le hachage exact des arguments + la réservation de budget + l’intention durable
    D->>T: Exécute l’écriture avec une idempotency_key déterministe
    alt Délai réseau incertain / plantage
        D->>T: Réconcilie via lookup_outcome(idempotency_key), jamais de rejeu à l’aveugle
    end
    D->>DB: Valide le reçu et règle le budget
```

---

## Auxiliaires (délégation)

Un auxiliaire est une exécution enfant que le parent démarre avec l’outil `delegate`. [Comment un agent fonctionne ici](../../HOW-AN-AGENT-WORKS.md) montre où cela se place dans un tour. Cette section donne les règles.

**Déclarer des auxiliaires.** Un agent liste ses auxiliaires dans `agent.yaml`, sous `capabilities.delegation.helpers` (un nom, une description et des instructions pour chacun), et fixe `limits.max_depth: 1`. Il n’écrit ni les specs des enfants ni leurs limites. Le moteur déduit chaque spec enfant de celle du parent et l’épingle par son hachage (`agentogami/hosts/designed_delegation.py`). La règle de composition `designed-helpers` refuse une spec qui fixe à la main `allowed_specs`, `max_concurrent`, `sublimit` ou `timeout_s` (`agentogami/kernel/compose/validation.py`).

**Ce que reçoit un auxiliaire.**

- Un seul texte, l’argument `input` de l’appel, dans une nouvelle session sans historique (`agentogami/kernel/runtime/children.py`).
- Les modèles, la politique et la devise de budget du parent, ainsi que la consigne de répondre par un court rapport.
- Uniquement les capacités de recherche dans les connaissances, de web et de boutique, et seulement leurs outils de lecture. Un auxiliaire n’a ni compétences, ni serveurs MCP, ni mémoire, ni tâches, ni exécution de code, et pas d’auxiliaires à lui (`limits.max_depth: 0`). `create_schedule`, `set_auto_resume`, `memory_write` et `memory_edit` sont bloqués dans tous les enfants (`agentogami/capabilities/delegation/scope.py`).
- La même personne que le parent, et le même gateway et le même dispatch. Les appels de modèle d’un auxiliaire sont admis et enregistrés, et ses appels d’outils sont autorisés, comme ceux de toute autre exécution.

**Ce qui revient.** L’appel `delegate` du parent attend l’auxiliaire et reçoit un reçu : l’identifiant d’exécution de l’auxiliaire, son statut, sa sortie, toute sortie partielle, la limite atteinte et ses opérations non résolues (`child_outcome` dans `agentogami/kernel/runtime/children.py`). La réponse est coupée à 2 000 tokens. Le reçu est un texte non fiable. Il atteint la requête suivante du parent dans un bloc `<untrusted_tool_result>`, comme une page web (`agentogami/kernel/dispatch/children.py`, `agentogami/kernel/context/tail.py`). Un auxiliaire ne fait que lire : toute modification qu’il suggère est un nouvel appel du parent, et cet appel passe par dispatch et la politique comme n’importe quel autre.

**Profondeur et limites.**

- La profondeur est de 1. Un parent à la profondeur 0 peut démarrer un auxiliaire. Un auxiliaire ne peut pas en démarrer un (`agentogami/kernel/dispatch/children.py`, `agentogami/capabilities/delegation/scope.py`).
- Au plus 3 allocations d’auxiliaires sont ouvertes pour un même parent (`allocate_child` dans `agentogami/kernel/budget/children.py`). L’outil `delegate` est séquentiel : en pratique, le parent n’a donc qu’un auxiliaire à la fois.
- Chaque auxiliaire reçoit au plus 30 % des limites de l’exécution parente : requêtes de modèle, appels d’outils, temps actif, refus et dépenses. Les planchers sont de 3 requêtes de modèle et 1 appel d’outil. Ces valeurs sont plafonnées à ce qu’il reste à l’arbre d’exécution, et une requête de modèle est gardée pour la réponse du parent. Un auxiliaire ne prend jamais plus que ce que sa propre spec permet.
- Le parent garde une réserve de 10 % de son budget. Les dépenses d’un auxiliaire sont retenues sur l’enveloppe du parent au démarrage de l’auxiliaire. Si la retenue entamait la réserve, l’appel s’arrête avec `limit_reached(budget)` (`agentogami/kernel/budget/children.py`).
- L’échéance d’un auxiliaire n’est jamais postérieure à celle du parent.
- Annuler une exécution annule tout son arbre, auxiliaires compris (`cancel` dans `agentogami/kernel/runtime/lifecycle.py`).
- Les valeurs sont des lignes de [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md).

**Recherche approfondie.** L’outil `deep_search` est un auxiliaire fixe, doté uniquement d’outils web. Il n’est disponible que sur le profil `research`, dans un déploiement `dev` (`agentogami/hosts/deep_search.py`). Il renvoie un rapport sourcé, et le moteur n’accepte le rapport que si ses sources sont bien celles que l’exécution de l’auxiliaire a réellement citées. Son résultat est lui aussi un texte non fiable.

---

## Frontières de paquets appliquées (`.importlinter`)

[`.importlinter`](../../../.importlinter) vérifie 22 contrats d’architecture à chaque exécution de la CI :

1. **`agentogami.contracts` et `agentogami.api` :** contrats feuilles versionnés (fichiers de référence et vérifications semver dans `tests/contracts/`). Aucun import d’éléments internes du runtime, aucun framework web, aucun SDK de fournisseur.
2. **`agentogami.kernel` :** compose `AgentSpec` + `DeploySpec` sur PydanticAI (`compose`), ajuste le contexte (`context`), admet et route les requêtes de modèle (`gateway`), classe et autorise les outils (`dispatch`, `policy`, `budget`) et persiste l’état (`state`, `events`). **Seul `agentogami.kernel.gateway` peut importer les SDK de fournisseurs (`anthropic`, `openai`, `google`).**
3. **`agentogami.capabilities` et `agentogami.adapters` :** recherche hybride pgvector + BM25 lexical (avec normalisation du persan et de l’arabe, et OCR Tesseract/PDFium en option), bac à sable de code Docker isolé, adaptateurs HTTP/SQL/MCP à sortie contrôlée, et résolveurs de secrets du vault.
4. **`agentogami.hosts` :** un hôte ASGI, un worker en arrière-plan, l’exécuteur d’autotests de qualité, le superviseur d’appliance à conteneur unique, et les canaux de diffusion `/v1` + `/mcp` + widget.
5. **`clients/brain` :** paquet d’ingénieur IA résident, construit strictement au-dessus de `agentogami.api`. **Le paquet racine `agentogami` n’importe jamais `brain`.**

---

## Les 12 invariants d’ingénierie

1. **Les portes ne sont ouvertes que par des événements HTTP humains vérifiés :** ni un modèle, ni un outil, ni un client MCP, ni un auxiliaire ne peut marquer son propre travail comme confirmé ou approuvé.
2. **Le Brain n’écrit jamais la vérité machine :** l’état de construction, les taux de réussite des autotests, l’état de mise en ligne et les dépenses en tokens sont enregistrés par le moteur d’après ce qui a réellement tourné.
3. **Les confirmations sont liées à un hachage SHA-256 du contenu :** si une proposition ou un argument d’outil change d’un seul octet, l’approbation précédente est caduque.
4. **Les secrets sont des références au vault :** les prompts, specs, journaux, événements et exports portent `{secret: name}`, jamais d’identifiants en clair.
5. **Des points de passage uniques :** chaque appel de modèle traverse le **Gateway** ; chaque appel d’outil traverse **Dispatch**.
6. **Admission atomique d’une écriture et aucun rejeu à l’aveugle :** une écriture ne s’exécute qu’avec une autorisation en cours, une approbation non expirée pour les arguments exacts, une réservation de budget et une intention durable validée. Un résultat inconnu arrête l’exécution au lieu de la rejouer à l’aveugle.
7. **Une table, un écrivain :** chaque table de la base de données a un seul module écrivain, imposé par des empreintes AST dans `tests/kernel/state/`.
8. **Les particularités des fournisseurs restent dans le Gateway :** les erreurs sont classées par leur structure, jamais par une correspondance fragile de sous-chaînes en dehors du gateway.
9. **Les agents sont de la configuration et des outils métier :** on ne forke jamais le moteur pour un cas d’usage ; les préréglages et `agent.yaml` définissent le comportement.
10. **Contrats publics versionnés :** les ajouts de champs portent des valeurs par défaut ; les changements incompatibles de la couche réseau ou des contrats font échouer `tests/test_contract_semver.py`.
11. **Chaque valeur par défaut remonte à [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md) :** étiquetée `OBSERVED`, `PROPOSED` ou `NET-NEW`, et vérifiée par `tests/test_config_conformance.py`.
12. **Migrations vers l’avant seulement :** une seule tête Alembic linéaire (à vérifier avec `alembic heads`), aucun script `downgrade`, un DDL additif rétrocompatible pour des retours en arrière sans interruption.

## Suite

- [Comment un agent fonctionne ici](../../HOW-AN-AGENT-WORKS.md) : un tour, étape par étape.
- [Paramètres de référence](../../REFERENCE-PARAMETERS.md) : chaque valeur par défaut et chaque limite.
- [CONTRIBUTING.md](../../../CONTRIBUTING.md) : comment modifier le code sous ces règles.
