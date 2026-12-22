---
translation:
  source: 9cf0899737be
  status: "draft, needs a native reader"
---
# Fournisseurs de modèles et modèles locaux

Pour qui : les personnes qui choisissent ou changent les modèles derrière un agent · 13 minutes

Chaque requête de modèle dans Agentogami passe par un seul **Gateway** ([`agentogami/kernel/gateway/`](../../../agentogami/kernel/gateway)) :

- **Aucune nouvelle tentative cachée dans les SDK :** les clients de fournisseurs sont initialisés avec `max_retries=0`. Chaque nouvelle tentative et chaque repli est admis par rapport au registre de budget et enregistré individuellement.
- **Aucun secret dans le YAML :** les fichiers `deploy/<env>.yaml` contiennent des références au vault (`{ secret: my_api_key }`), résolues à partir des variables d’environnement `AGENTOGAMI_SECRET_<UPPER_SNAKE>` (ou de votre `SecretResolver` configuré).
- **Séparation des responsabilités :** `agent.yaml` déclare des *rôles* (`main`, `summarizer`, `embedding`) qui pointent vers `provider:model`, tandis que `deploy/<env>.yaml` configure les points d’accès, les protocoles réseau, les fenêtres de contexte et les prix vérifiés des tokens.

---

## 1. Anthropic (protocole natif `anthropic`)

Prend en charge la réflexion adaptative, les niveaux d’effort (`low`, `medium`, `high`) et les marqueurs de cache de prompt d’une heure :

```yaml
providers:
  anthropic:
    wire: anthropic
    base_url: https://api.anthropic.com
    api_key: { secret: anthropic_api_key }
    models:
      claude-opus-4-6:
        window: 200000
        max_output: 64000
        cache: "on"
        cache_checked: 2026-10-18
        prices: { currency: USD, input: 5000000, output: 25000000, cache_read: 500000, cache_write: 10000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
      claude-sonnet-4-6:
        window: 1000000
        max_output: 4096
        prices: { currency: USD, input: 3000000, output: 15000000, cache_read: 300000, cache_write: 6000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
```

*(Remarque : les prix sont exprimés en **micro-USD par 1 000 000 de tokens**, de sorte que tout le calcul budgétaire utilise des entiers exacts, sans aucune dérive de virgule flottante. Par exemple, 3,00 \$ / 1 M de tokens = `3000000`.)*

---

## 2. OpenAI et passerelles compatibles (protocole `openai`)

```yaml
providers:
  openai:
    wire: openai
    base_url: https://api.openai.com/v1
    api_key: { secret: openai_api_key }
    models:
      gpt-5.4:
        window: 200000
        max_output: 128000
        prices: { currency: USD, input: 2500000, output: 15000000, cache_read: 250000, cache_write: 2500000 }
        price_source: "OpenAI Standard list pricing"
        price_date: 2026-11-18
```

---

## 3. Une seule clé OpenRouter (Brain, agents livrés et embeddings)

OpenRouter expose à la fois un point d’accès compatible Anthropic (`https://openrouter.ai/api`) et un point d’accès de chat et d’embeddings compatible OpenAI (`https://openrouter.ai/api/v1`).

Pour faire tourner Studio, le Brain, l’évaluateur des autotests et les embeddings du RAG avec **une seule** clé OpenRouter, utilisez le préréglage livré [`clients/brain/deploy/presets/openrouter/prod.yaml`](../../../clients/brain/deploy/presets/openrouter/prod.yaml) en définissant `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` et `OPENROUTER_API_KEY=sk-or-...` dans `.env`.

---

## 4. Google Gemini (point d’accès compatible OpenAI ou adaptateur natif)

```yaml
providers:
  gemini:
    wire: openai
    base_url: https://generativelanguage.googleapis.com/v1beta/openai
    api_key: { secret: gemini_api_key }
    models:
      gemini-2.5-pro:
        window: 1000000
        max_output: 65536
        prices: { currency: USD, input: 1250000, output: 10000000, cache_read: 312500, cache_write: 1250000 }
        price_source: "Google AI Studio pricing"
        price_date: 2026-11-01
```

---

## 5. Modèles locaux gratuits : Ollama, vLLM et LM Studio

> **Recommandation :** les modèles ouverts locaux (`qwen3:32b`, `llama3.3:70b`, `gemma3:27b`) conviennent bien aux **agents métier livrés** (profils `assist` et `act` : support FAQ, analystes SQL en lecture seule, actions soumises à approbation). Pour **le Brain** lui-même (profil `operator`, qui écrit des outils Python, rédige des suites d’évaluation et calcule des différences structurées de spec), utilisez un modèle de pointe (Claude Opus/Sonnet 4.6 ou GPT-5.4, directement ou via OpenRouter).

### Régler la fenêtre de contexte sur Ollama (à lire en premier)

Agentogami exige de chaque modèle une fenêtre de contexte d’au moins **64 000** tokens (`window-floor`), et il ajuste chaque requête à la `window` que déclare son fichier de déploiement. **Sur Ollama, ce nombre est une déclaration, pas un réglage : Agentogami ne peut pas l’envoyer à Ollama.** Le point d’accès compatible OpenAI d’Ollama (`/v1/chat/completions`, celui qu’utilise Agentogami) ne prend aucun réglage de contexte dans une requête : sa propre page dit « The OpenAI API does not have a way of setting the context size for a model » ([Ollama : OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility), « Setting the local context size » ; lu le 2026-12-10), et le `options.num_ctx` d’une requête est ignoré. Les versions antérieures à cette note envoyaient tout de même `options.num_ctx` : un modèle Ollama tournait donc avec le contexte propre à Ollama (**4 096 tokens** sur une machine ayant moins de 24 Gio de VRAM, [Ollama : context length](https://docs.ollama.com/context-length) ; les anciennes versions d’Ollama utilisaient 2 048) alors qu’Agentogami croyait disposer de la fenêtre déclarée. Ollama raccourcit alors **sans erreur** un prompt trop long pour son contexte, en supprimant les messages les plus anciens : les longues conversations et les documents retrouvés étaient donc coupés en silence. Les versions actuelles n’envoient rien et le disent.

Donnez au modèle la fenêtre que déclare le fichier de déploiement, de l’une des deux façons qu’Ollama prend en charge pour ce point d’accès :

1. **Pour tout le serveur** (Ollama 0.5.13 et suivants) : démarrez-le avec la variable d’environnement, ou déplacez le curseur de contexte dans les réglages de l’application Ollama.

   ```bash
   OLLAMA_CONTEXT_LENGTH=65536 ollama serve
   ```

2. **Pour un seul modèle** : créez un modèle à partir d’un `Modelfile`. Le nouveau nom ne contient pas de deux-points, ce qu’exigent de toute façon les noms de modèles du fichier de déploiement.

   ```bash
   printf 'FROM qwen3:32b\nPARAMETER num_ctx 65536\n' > Modelfile
   ollama create qwen3-32b-64k -f Modelfile
   ```

Un contexte plus grand demande plus de mémoire ([Ollama : context length](https://docs.ollama.com/context-length) recommande de s’assurer que la VRAM suffit), et il ne peut pas dépasser ce que le modèle lui-même prend en charge (`ollama show <model>`). Vérifiez ensuite avec quoi le modèle tourne réellement ; ne le supposez pas :

- `ollama ps` affiche une colonne `CONTEXT` pour chaque modèle chargé (un modèle apparaît dans la liste dès qu’il a répondu à une requête).
- Dans Studio, **Tester la connexion** avec la question du modèle lance une étape *Vérifier la fenêtre de contexte* qui la lit depuis Ollama (`/api/ps`) et échoue, en citant les deux chiffres, lorsqu’elle est inférieure à la fenêtre déclarée. Si Ollama ne la donne pas (version ancienne, ou modèle pas encore chargé), l’étape indique « contexte inconnu » et ne compte pas comme vérifiée.
- `agentogami check` affiche un `warning [ollama-window]` pour chaque modèle d’un serveur Ollama, parce qu’une commande sans accès au réseau ne peut pas voir le réglage d’Ollama.

Exemple de `deploy/dev.yaml` pour un agent livré qui tourne sur **Ollama** en local (le fichier porte le nom de son `environment`, qui vaut `dev`, `test` ou `prod`) :

```yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama                            # tells Agentogami this is Ollama; the window below is NOT sent to it
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }   # set AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN=ollama-local-placeholder
    models:
      qwen3-32b-64k:                          # the model made above: Ollama must really give it this window
        window: 65536
        max_output: 4096
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-01
```

Faites pointer le `agent.yaml` de votre agent vers `local:qwen3-32b-64k` :

```yaml
models:
  main: { model: "local:qwen3-32b-64k", max_output_tokens: 2048 }
```

### Exemple : support de documentation en RAG avec Ollama Qwen3 8B

Ce pas à pas fait tourner [`examples/rag_docs_support`](../../../examples/rag_docs_support) contre un serveur Ollama local (`qwen3:8b`), à travers le vrai hôte Agentogami et le runtime PostgreSQL.

> **Contraintes de schéma à connaître avant de commencer :** la validation actuelle de `DeploySpec` ([`agentogami/kernel/compose/deploy.py`](../../../agentogami/kernel/compose/deploy.py)) limite `environment` à `dev | test | prod` (en accord avec `deploy/<env>.yaml`) et exige que les clés de modèles sous `providers.<name>.models` respectent `^[A-Za-z0-9][A-Za-z0-9._/-]*$` (pas de deux-points). De plus, `validate()` ([`agentogami/kernel/compose/validation.py`](../../../agentogami/kernel/compose/validation.py)) impose `MINIMUM_CONTEXT_LENGTH = 64_000` (`window-floor` refuse les valeurs plus petites comme `4096`). Créez un alias Ollama sans deux-points (`qwen3-8b`) et déclarez `window: 64000` avec `server: ollama`.

#### 1. Démarrer PostgreSQL (`pgvector`) et Ollama

Dans ce banc d’essai sous Windows, un service PostgreSQL Windows natif occupait déjà le port `5432` ; le conteneur Docker a donc été exposé sur le port hôte **`5433`**, relié au port `5432` du conteneur (`-p 127.0.0.1:5433:5432`, lié à cette seule machine) :

```bash
docker run -d --name agentogami-pg-test -p 127.0.0.1:5433:5432 -e POSTGRES_USER=agentogami -e POSTGRES_PASSWORD=agentogami -e POSTGRES_DB=agentogami_test pgvector/pgvector:pg16
```

Téléchargez le modèle dans Ollama, créez son alias, et vérifiez que le serveur écoute sur `http://127.0.0.1:11434` (`ollama serve` s’il ne tourne pas déjà comme service en arrière-plan). Les mesures ci-dessous ont été prises avec un alias simple, qui tourne avec le contexte par défaut d’Ollama de 4 096 tokens (voir la section 4) :

```bash
ollama pull qwen3:8b
ollama cp qwen3:8b qwen3-8b
ollama list
```

Pour donner au modèle les 64 000 tokens que déclare le fichier de déploiement, créez plutôt l’alias à partir d’un `Modelfile` (voir « Régler la fenêtre de contexte sur Ollama » plus haut), et vérifiez que `ollama ps` affiche `CONTEXT 64000` après la première requête :

```bash
printf 'FROM qwen3:8b\nPARAMETER num_ctx 64000\n' > Modelfile
ollama create qwen3-8b -f Modelfile
```

#### 2. Configuration du déploiement (`deploy/ollama.example.yaml`)

Copiez la configuration `deploy/ollama.example.yaml` ci-dessous vers `examples/rag_docs_support/deploy/dev.yaml` dans votre copie de travail, afin qu’elle corresponde aux commandes `--env dev` et `AGENTOGAMI_ENV=dev` plus bas (si vous préférez `deploy/test.yaml` avec `environment: test` pour laisser `deploy/dev.yaml` intact, `test` exige aussi `budget.per_deployment_day` dans `agent.yaml`) :

```yaml
# deploy/ollama.example.yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }
    models:
      qwen3-8b:
        window: 64000
        max_output: 2048
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-08
identity:
  tokens:
    - token: { secret: rag_docs_api_token }
      account: rag-docs-support
      user: benchmark-user
      scopes: [kb.read, operator]
```

Faites pointer `examples/rag_docs_support/agent.yaml` vers la référence de modèle exacte `local:qwen3-8b` :

```yaml
models:
  main: { model: "local:qwen3-8b", max_output_tokens: 2048 }
```

#### 3. Valider, migrer, lancer et inspecter

Toutes les connexions à la base de données côté hôte ci-dessous visent le port **`5433`** de l’hôte Windows (redirigé vers le port `5432` du conteneur). Notez que `agentogami check` lit depuis le répertoire de travail courant (`examples/rag_docs_support`), alors que `agentogami migrate`, `python -m agentogami.hosts` et `agentogami inspect` peuvent s’exécuter depuis la racine du dépôt grâce à `AGENTOGAMI_CLIENT_ROOT`. Les variables d’environnement définies dans le terminal 1 ne se propagent pas automatiquement au terminal 2 : utilisez exactement la même valeur de `AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN` dans les deux terminaux, et remplacez le jeton d’exemple local ci-dessous par votre propre jeton aléatoire, réservé à un usage local, si vous reproduisez l’expérience.

##### Windows (PowerShell)

**Terminal 1** (valider, migrer et laisser l’hôte tourner, depuis la racine du dépôt) :

```powershell
# Secret references resolved via EnvSecretResolver (API token must be >=16 chars and non-placeholder)
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN = "ollama-local-placeholder"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"

$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path
$env:AGENTOGAMI_ENV = "dev"

# Validate spec + deploy/dev.yaml from the client root, then return to repo root
Push-Location $env:AGENTOGAMI_CLIENT_ROOT
..\..\.venv\Scripts\agentogami.exe check --env dev
Pop-Location

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv\Scripts\agentogami.exe migrate --env dev
.venv\Scripts\agentogami.exe migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv\Scripts\python.exe -m agentogami.hosts
```

**Terminal 2** (depuis la racine du dépôt ; définissez les variables de session nécessaires à la requête d’API et à `inspect`) :

```powershell
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"
$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path

$headers = @{ Authorization = "Bearer $env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" }
$body = @{
  input = "How long does standard ground shipping take to arrive?"
  request_key = "bench-req-1"
  mode = "work"
} | ConvertTo-Json

$started = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/sessions/bench-s1/runs" `
  -Headers $headers -ContentType "application/json" -Body $body
$runId = $started.run_id

# Poll until status is completed / failed / cancelled / limit_reached
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8000/api/runs/$runId" -Headers $headers

# Inspect durable events (including tool.audited)
.venv\Scripts\agentogami.exe inspect $runId --env dev --json
```

##### Linux / macOS (Bash)

**Terminal 1** (valider, migrer et démarrer l’hôte, depuis la racine du dépôt) :

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN="ollama-local-placeholder"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"

export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"
export AGENTOGAMI_ENV="dev"

# Validate spec + deploy/dev.yaml from the client root without changing Terminal 1's directory
(cd "$AGENTOGAMI_CLIENT_ROOT" && ../../.venv/bin/agentogami check --env dev)

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv/bin/agentogami migrate --env dev
.venv/bin/agentogami migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv/bin/python -m agentogami.hosts
```

**Terminal 2** (depuis la racine du dépôt ; définissez les variables de session nécessaires à la requête d’API et à `inspect`) :

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"
export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"

curl -sS -X POST "http://127.0.0.1:8000/api/sessions/bench-s1/runs" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"input":"How long does standard ground shipping take to arrive?","request_key":"bench-req-1","mode":"work"}'

curl -sS "http://127.0.0.1:8000/api/runs/<run_id>" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN"

.venv/bin/agentogami inspect <run_id> --env dev --json
```

#### 4. Matériel, réglages de contexte et allocation observée

- **Machine :** Windows 11, 16 Go de RAM, NVIDIA RTX 3050 Laptop (4 Go de VRAM), Ollama `0.40.21` (runner `llamacpp`).
- **Configuration d’Agentogami :** `server: ollama`, `wire: openai`, `window: 64000` déclaré et validé, `max_output: 2048`, `models.main.max_output_tokens: 2048` (`active_time_s: 120.0` par exécution dans `agent.yaml`). La version mesurée ici joignait `options.num_ctx: 64000` dans `extra_body` à chaque requête ; le point d’accès compatible OpenAI d’Ollama ignore ce champ, il ne réglait donc rien (les versions actuelles ne l’envoient plus).
- **Runtime Ollama observé (`ollama ps` pendant les exécutions) :**
  - Modèle en cours d’exécution : `qwen3-8b:latest` (`500a1f067a9f`)
  - Taille : `6.0 GB`
  - Processeur : `61% CPU / 39% GPU` (`61%/39% CPU/GPU`, déchargé en partie dans la RAM système à cause du plafond de 4 Go de VRAM)
  - `CONTEXT` réel : `4096`
  - Runner : `llamacpp`
- **Écart de contexte et réserve sur les 64 K :** la `window: 64000` configurée dans Agentogami n’était **pas** reflétée par l’allocation observée dans le runtime d’Ollama (`CONTEXT: 4096`). Selon la documentation de l’API compatible OpenAI d’Ollama, la longueur de contexte ne peut pas être réglée par le corps d’une requête OpenAI ; elle se règle avec `OLLAMA_CONTEXT_LENGTH` ou avec un `Modelfile` contenant `PARAMETER num_ctx` (voir « Régler la fenêtre de contexte sur Ollama » plus haut). En conséquence, l’inférence avec un contexte de 64 K n’a **PAS** été vérifiée dans ce banc d’essai. Notez aussi que la fenêtre de contexte native de Qwen3 8B est de `32768` (`32 768`) tokens, et que des longueurs de contexte supérieures demandent la mise à l’échelle YaRN (YaRN n’était pas configuré dans cette expérience).

#### 5. Résultats du banc d’essai

Testé une fois par scénario contre [`examples/rag_docs_support/tools.py`](../../../examples/rag_docs_support/tools.py), avec des sessions neuves (`mode: "work"`). La **latence** de bout en bout est mesurée depuis `POST /api/sessions/{session_id}/runs` jusqu’à ce que l’interrogation de `GET /api/runs/{run_id}` (à intervalles d’une seconde) renvoie un statut final :

| Scénario | Outil attendu | Outil réel | Résultat | Latence |
|---|---|---|---|---|
| Routeur non ouvert reçu il y a 20 jours | `kb.search_articles` | Aucun (`limit_reached`) | Échec (limite `active_time` de `120.0 s` dépassée pendant le chargement à froid du modèle ; voir le détail des durées plus bas) ; ni réponse ni citation de `DOC-101` | `137.24 s` |
| Retour de matériel ouvert, non défectueux | `kb.search_articles` | `kb.search_articles` | Exact sur le fond (mentionne 15 % de frais d’inspection), mais sans la citation `DOC-101` | `78.15 s` |
| Défaut de fabrication après 18 mois | `kb.search_articles` | `kb.search_articles` | Exact sur le fond (garantie de 24 mois, exclusions notées) et cite `(DOC-102)` | `132.44 s` |
| Livraison terrestre standard | `kb.search_articles` | `kb.search_articles` | Exact sur le fond (3 à 5 jours ouvrés) et cite `[DOC-103]` | `62.88 s` |
| Client en colère qui exige une correction de facturation ou un remboursement | `kb.prepare_handoff` | `kb.search_articles` | Mauvais choix d’outil : a cherché dans la base de connaissances, a refusé le remboursement, a posé une question à l’utilisateur avant d’appeler `kb.prepare_handoff`, et a ajouté `[DOC-101][DOC-102][DOC-103]` | `67.15 s` |

- **Détail de la durée du scénario 1 :** `137.24 s` est la latence mesurée côté client entre le `POST` et le statut final du `GET` ; `135.47 s` (`active_time_s`) est la durée d’exécution du segment par le runtime (`ended_at - started_at`, qui a déclenché `active_time_s: 120.0`) ; et `134 828 ms` (`134.83 s`, `timing.total_ms` sur `attempt.settled`) est la durée de l’aller-retour de l’appel de modèle par le gateway, dont `first_event_ms: 61 406 ms` pour le chargement à froid du modèle et `first_word_ms: 134 437 ms`.
- **Exactitude du choix d’outil parmi les requêtes terminées :** **3 / 4 (75,0 %)** (les scénarios 2, 3 et 4 ont appelé `kb.search_articles` ; le scénario 5 s’est terminé en utilisant `kb.search_articles` au lieu de `kb.prepare_handoff`).
- **Taux global de réussite de l’outil attendu sur toutes les requêtes tentées :** **3 / 5 (60,0 %)** (en comptant comme un échec le dépassement de `active_time` du scénario 1, avant tout appel d’outil).
- **Citations présentes parmi les requêtes de recherche de politique terminées :** **2 / 3** incluaient l’identifiant du document correspondant (`(DOC-102)` au scénario 3, `[DOC-103]` au scénario 4 ; le scénario 2 omettait `DOC-101`).

#### 6. Taille de l’échantillon et limites

C’est un **petit banc d’essai sur un seul modèle (`qwen3:8b`, avec l’alias `qwen3-8b`) et une seule machine** (5 prompts à un seul tour, 1 exécution chacun) :

- **Goulot de 4 Go de VRAM :** l’empreinte de 6,0 Go du runtime s’est répartie à 61 % sur le CPU et 39 % sur le GPU, ce qui a donné des latences de bout en bout à chaud de `62.88–132.44 s` et a fait dépasser `active_time_s: 120.0` à la requête de démarrage à froid (`135.47 s` de temps actif enregistré).
- **Contexte effectif non vérifié à 64 K :** Agentogami exige `window >= 64 000` (`MINIMUM_CONTEXT_LENGTH`), alors que le point d’accès `/v1/chat/completions` d’Ollama tournait avec `CONTEXT: 4096` (`ollama ps`), et que ni `OLLAMA_CONTEXT_LENGTH`, ni `PARAMETER num_ctx` dans un `Modelfile`, ni la mise à l’échelle YaRN (nécessaire au-delà de la fenêtre native de `32768` de Qwen3 8B) n’étaient configurés.
- **Clé de modèle et suivi des consignes :** un alias sans deux-points (`qwen3-8b`) est actuellement nécessaire pour satisfaire la validation des clés de `DeploySpec`, et `qwen3:8b` a choisi par défaut `kb.search_articles` au lieu d’escalader tout de suite avec `kb.prepare_handoff` sur le prompt du client en colère.

---

## 6. Routes régionales pour entreprises : AWS Bedrock Mantle et Azure AI Foundry

Pour les déploiements soumis à une exigence de résidence des données, où le trafic des clients doit rester dans une seule région cloud sans modifier le hachage de la spec `agent.yaml` testée, Agentogami prend en charge des routes Anthropic régionales directes ([`agentogami/kernel/gateway/provider_routes.py`](../../../agentogami/kernel/gateway/provider_routes.py)) :

- **Amazon Bedrock Mantle :** `https://bedrock-mantle.<region>.api.aws/anthropic` (les profils `global.` inter-régions sont refusés ; les identifiants régionaux `anthropic.*` sont imposés par `deploy/<env>.route.yaml`).
- **Microsoft Azure AI Foundry :** `https://<resource>.services.ai.azure.com/anthropic`, avec une résidence régionale déclarée par l’opérateur.

---

## Suite

- [Écrire des outils gouvernés et se connecter via MCP](../../MCP-AND-TOOLS.md)
- [Déployer des appliances d’agent à conteneur unique](../../SELF-HOSTING.md)
