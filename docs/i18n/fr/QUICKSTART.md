---
translation:
  source: dccc93480af9
  status: "draft, needs a native reader"
---
# Démarrage rapide

Pour qui : toute personne qui veut Agentogami sur sa propre machine · 3 minutes de lecture, environ 2 minutes pour l’exécuter

Lancez **Agentogami Studio**, le **Brain** résident, **PostgreSQL (`pgvector`)**, **OCR** et le déployeur de **mise en ligne** en moins de deux minutes sur votre machine, ou préparez un espace de développement Python et TypeScript hors ligne.

---

## Option 1 : une seule clé avec OpenRouter (le plus rapide)

Si vous avez une clé d’API [OpenRouter](https://openrouter.ai), vous pouvez faire tourner toute la plateforme (Claude Opus et Sonnet pour le Brain, GPT-5.4 en repli, et les embeddings de connaissances `baai/bge-m3` à 1024 dimensions) avec **une seule clé** :

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

Modifiez `.env` et renseignez :

```dotenv
AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter
OPENROUTER_API_KEY=sk-or-v1-...
```

Lancez la pile :

```bash
docker compose up -d --wait
```

Compose télécharge l’image prête à l’emploi (`ghcr.io/agentogami/agentogami`) et la construit à partir de votre copie si elle ne peut pas la télécharger. `--wait` rend la main lorsque Studio répond, et pas avant.

Ouvrez **http://127.0.0.1:8080** et connectez-vous avec `STUDIO_ACCESS_TOKEN` de votre fichier `.env` (par défaut `agm-local-dev-token`).

- **Le port 8080 est déjà utilisé ?** Définissez `STUDIO_PORT` dans `.env` (par exemple `STUDIO_PORT=8090`), relancez `docker compose up -d --wait` et ouvrez ce port.
- **Vous avez modifié le code ?** Ajoutez `--build` : `docker compose up --build -d --wait` construit votre copie au lieu d’utiliser l’image publiée.
- **Une version figée :** définissez `AGENTOGAMI_VERSION` dans `.env` avec un numéro de version (par exemple `0.2.0` pour la version étiquetée `v0.2.0`). Sans valeur, la pile utilise `latest`, la version la plus récente de `main`. Pour mettre à jour, lancez `docker compose pull`, puis `docker compose up -d --wait`.

### Mise en ligne

La pile comprend le déployeur de mise en ligne (le service `golive`). Lorsque vous cliquez sur **Mettre en ligne** pour un agent construit, le déployeur démarre cet agent comme son propre ensemble de conteneurs sur cette machine, et Studio affiche sa page de chat, par exemple `http://127.0.0.1:8100/chat`. Chaque agent en ligne reçoit le port libre suivant, de 8100 à 8199 (`AGENTOGAMI_GOLIVE_PORTS`), sur 127.0.0.1 uniquement. Un agent en ligne utilise les clés de modèle de ce serveur (celles de `.env`, ou celles que vous saisissez dans l’espace opérateur de Studio) et continue de tourner lorsque vous arrêtez la pile (`docker compose down`). Arrêtez-le avec **Arrêter** dans Studio.

Le déployeur a accès au socket Docker : il peut donc démarrer et arrêter des conteneurs sur cette machine. [Auto-hébergement](SELF-HOSTING.md#mise-en-ligne-dans-docker-compose) explique ce qu’il en fait, ce qu’il conserve et où, et comment fonctionner sans lui.

---

## Option 2 : clés directes Anthropic et OpenAI (préréglage `prod` par défaut)

Gardez `AGENTOGAMI_ENV=prod` dans `.env` et ajoutez vos clés directes de fournisseur :

```dotenv
AGENTOGAMI_ENV=prod
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...          # optional fallback & judge models
OPENROUTER_API_KEY=sk-or-...   # used when ingesting PDF/web documents into pgvector
```

```bash
docker compose up -d --wait
```

---

## Option 3 : bac à sable isolé pour le code

Par défaut, [`docker-compose.yml`](../../../docker-compose.yml) lance `app` avec un utilisateur sans privilèges (`uid 10001`) **sans** monter `/var/run/docker.sock`.

Lorsque vous voulez que le Brain exécute du Python non fiable, ou vérifie des outils personnalisés nouvellement générés, dans des conteneurs frères isolés (`--network none`, `--read-only`, `--cap-drop ALL`, `--pull=never`), ajoutez [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml) par-dessus :

```bash
# 1. Pre-pull the pinned sandbox runtime digest once on the host
docker pull python:3.12-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# 2. Start Studio & Brain with isolated sandbox execution enabled
DOCKER_GID=$(stat -c '%g' /var/run/docker.sock) \
  docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --wait
```

---

## Option 4 : environnement de développement et tests hors ligne

La suite de tests d’Agentogami bloque tout trafic réseau hors boucle locale (`tests/conftest.py`) et utilise des faux modèles scriptés et déterministes. Vous pouvez donc développer et lancer les tests **entièrement hors ligne, sans dépense d’API**.

### Prérequis
- **Python 3.12 ou plus**
- **Node.js 20 ou 22 ou plus** (pour Studio `ui/`)
- **PostgreSQL 16 avec `pgvector`** (nécessaire pour les tests d’état et de RAG marqués `@pytest.mark.postgres`)

### Installer et vérifier

```bash
# 1. Start a disposable local pgvector test database (optional if you already run Postgres 16 + pgvector)
docker run -d --name agentogami-pg-test \
  -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=agentogami \
  -e POSTGRES_PASSWORD=agentogami \
  -e POSTGRES_DB=agentogami_test \
  pgvector/pgvector:pg16

# 2. Create virtualenv and install exact pinned dependencies
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade "pip>=25.1"
.venv/bin/python -m pip install -e ".[kernel,service,mysql]" --group dev
.venv/bin/python -m pip install --no-deps -e clients/brain

# 3. Verify architecture boundaries, single Alembic head, and generated wire schemas
.venv/bin/lint-imports
.venv/bin/alembic heads
.venv/bin/python scripts/gen_wire_types.py --check
.venv/bin/python scripts/gen_agentspec_schema.py --check

# 4. Run offline tests (database name must end in `_test`)
export AGENTOGAMI_TEST_DATABASE_URL="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test"
.venv/bin/python -m pytest tests/conformance tests/contracts -q

# 5. Build Studio and run the design-system & WCAG contrast checks
npm --prefix ui ci
npm --prefix ui run build
npm --prefix ui run check:design-system
```

### Valider un agent d’exemple depuis la ligne de commande

```bash
# Static validation of an example agent spec against its deployment config
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

---

## Suite

- [Votre premier agent](FIRST-AGENT.md) : `agentogami new`, `dev` et `run`.
- [Utiliser votre agent](USE-YOUR-AGENT.md) : la page de chat, le widget, l’API et MCP.
- [Fournisseurs de modèles](PROVIDERS.md) : d’autres modèles, et les modèles locaux avec Ollama.
- [Auto-hébergement](SELF-HOSTING.md) : réglages de production et appliances à un seul conteneur.
- [Architecture](ARCHITECTURE.md) : les règles que la conception respecte.
