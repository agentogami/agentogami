---
translation:
  source: 53cb84fcc381
  status: "draft, needs a native reader"
---
# Auto-hébergement

Pour qui : les personnes qui font tourner Agentogami sur leur propre serveur · 12 minutes

Agentogami prend en charge deux topologies d’auto-hébergement :

1. **Pile complète Studio + Brain (`docker-compose.yml`) :** fait tourner PostgreSQL (`pgvector`), OCR, les migrations de base de données, l’interface Studio, le Brain résident et le déployeur de mise en ligne, pour que votre équipe puisse concevoir, tester, approuver, mettre en ligne et gérer les agents dans le navigateur.
2. **Appliance d’agent en un seul conteneur (`deploy/appliance/`) :** empaquette **un** agent construit et approuvé (`agent.yaml` + outils personnalisés + index de connaissances intégré + interface de chat web + API `/v1` + point de terminaison `/mcp`) dans un seul conteneur autonome, pour un déploiement isolé du réseau ou par service.

---

## 1. Faire tourner toute la plateforme en production

**Version de Docker.** Avec Docker Engine 25 ou plus récent, un agent servi démarre plus vite, car ses contrôles de santé sont vérifiés chaque seconde pendant le démarrage. Les moteurs plus anciens fonctionnent comme avant, avec une attente plus longue : le déployeur de mise en ligne lit la version de son serveur Docker et n’utilise les contrôles plus rapides qu’à partir de la version 25.

### Architecture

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

### Image prête à l’emploi

`docker compose up -d --wait` télécharge `ghcr.io/agentogami/agentogami` (l’application, qui lance aussi les migrations et le déployeur de mise en ligne) et `ghcr.io/agentogami/agentogami-ocr`. Lorsqu’il ne peut pas télécharger une image, il la construit à partir de votre copie. Les images sont construites par [`.github/workflows/image.yml`](../../../.github/workflows/image.yml) pour `linux/amd64` : `latest` à partir de `main`, et `1.2.3` et `1.2` à partir de la version étiquetée `v1.2.3`. Sur une autre plateforme, Compose les construit sur votre machine.

| Vous voulez | Faites |
|---|---|
| Une version figée | `AGENTOGAMI_VERSION=1.2.3` dans `.env` |
| La dernière image | `docker compose pull`, puis `docker compose up -d --wait` |
| Vos propres modifications du code | `docker compose up --build -d --wait` (construit votre copie et l’étiquette sous le même nom) |

Les images ne contiennent aucun secret. Les clés n’arrivent dans un conteneur que lorsqu’il tourne, depuis `.env` ou depuis l’espace opérateur de Studio.

### Liste de contrôle pour la production

| Réglage | Valeur recommandée | Pourquoi |
|---|---|---|
| **Adresse d’écoute** | `STUDIO_BIND=127.0.0.1` derrière un reverse proxy TLS | N’exposez jamais HTTP en clair directement sur `0.0.0.0` sur une interface publique. |
| **Confiance au reverse proxy** | `AGENTOGAMI_TRUST_PROXY=1` (seulement derrière un proxy qui retire les `X-Forwarded-For` falsifiés) | Garantit que les limites par adresse IP sur la connexion et le chat public voient la vraie adresse du client, et non celle du proxy. |
| **Jeton d’accès** | `STUDIO_ACCESS_TOKEN` d’au moins 32 caractères hexadécimaux ou base64 aléatoires | La validation au démarrage refuse les jetons courts ou factices (`MIN_TOKEN_CHARS = 16`). |
| **Connexion Google (facultatif)** | Configurez `identity.google` dans `deploy/prod.yaml` avec `public_origin: https://...`, et définissez `GOOGLE_CLIENT_ID` et `GOOGLE_CLIENT_SECRET` (les deux vides : désactivée) | Utilise un flux OIDC à usage unique, signé en HMAC, avec des cookies `__Host-`, et des contrôles stricts de `azp`, `iat` et `nonce`. |
| **Sauvegardes et mises à niveau de la base** | `pg_dump -Fc` avant `agentogami migrate` | Les migrations ne vont **que vers l’avant** (pas de `alembic downgrade`) : les anciens conteneurs de l’application restent compatibles avec les schémas additifs, ce qui permet un retour arrière sûr. |
| **Modules générés lors des mises à niveau** | Conservez chaque dossier `src/agentogami_*` du dossier client lorsque vous remplacez celui-ci par la copie d’une nouvelle version | Le moteur y écrit les requêtes approuvées, les connecteurs, les outils conçus et les serveurs MCP connectés d’un agent construit ; chacun est nommé par son empreinte de contenu et vérifié à chaque démarrage. Un module manquant après une mise à niveau refuse l’agent (le journal indique le module et la vérification). |
| **Isolation du socket du bac à sable** | Activez [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml) seulement sur des machines de construction dédiées | Garde `/var/run/docker.sock` non monté sur les machines qui ne font tourner que des agents de lecture et d’API, sans exécution de code. |
| **Plafond de dépenses journalier des agents conçus** | `AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT` non défini (5 par jour dans la devise de budget du fichier de déploiement), ou un montant positif, par exemple `20.00` | Le plafond de dépenses journalier qu’un agent reçoit lorsque sa conception n’en nomme aucun. Il est contraint par `budget.per_deployment_day` du fichier de déploiement, qui reste le maximum que quiconque peut fixer ; une valeur inutilisable refuse le démarrage. Une fois qu’un agent en ligne a dépensé son plafond dans une journée (UTC), il ne répond plus jusqu’au lendemain. |

### Clés de modèle et budget du premier jour

Une clé de fournisseur laissée vide dans `.env` arrive au serveur sous la forme de la valeur factice du fichier Compose (`local-compose-set-<provider>-api-key`), qu’aucun fournisseur n’accepte. L’hôte écrit alors une ligne par clé de ce type au démarrage, en nommant sa variable ; la page Modèles de Studio indique que les modèles de ce serveur ne sont pas configurés ; et un tour qui échoue à cause de cette clé nomme aussi la variable. Définissez la clé de l’une des deux façons suivantes : dans Studio, sous **Espace opérateur → Modèles et clés** (le jeton d’accès est l’opérateur du déploiement ; la clé s’applique à partir de la prochaine requête de modèle, sans redémarrage), ou dans `.env`, puis lancez `docker compose up -d`. Les clés ajoutées sous **Modèles → Vos propres clés** appartiennent à votre espace de travail et servent aux propres modèles de vos agents : le designer tourne avec la clé du serveur. Dans le préréglage OpenRouter, le compte du jeton d’accès (`brain`) est sur le forfait payant, à 50 USD par jour ; le propriétaire du serveur n’est donc pas soumis au plafond d’essai de 2 USD prévu pour les autres connexions.

### Connexion d’équipe : constructeurs et membres

Par défaut, un seul jeton d’accès partagé ouvre Studio. Pour que vos collègues se connectent avec leur propre identité, activez la connexion Google pour le propriétaire et laissez le propriétaire inviter des personnes. Deux rôles peuvent être invités :

- **Constructeur :** travaille sur les agents du compte comme le fait le propriétaire : il conçoit, construit, teste, connecte des outils, gère les webhooks, change le modèle d’un agent, le met en ligne ou l’arrête. Un constructeur voit tout dans les agents du compte (leurs fichiers, leur spécification, leurs connaissances et leurs conversations), mais ne peut pas supprimer un agent, exporter ou télécharger son paquet pour l’exécuter ailleurs, créer des clés de développeur, changer les clés de fournisseur ou les valeurs par défaut des fournisseurs, inviter ou retirer des personnes, ni utiliser la facturation. Toute autre route répond à un constructeur `403 owner_only`, y compris les routes ajoutées plus tard et les routes de plugins d’hôte qui ne le permettent pas explicitement.
- **Membre :** parle aux agents d’équipe en ligne du compte, et rien d’autre.

La connexion Google n’est active que lorsque `GOOGLE_CLIENT_ID` et `GOOGLE_CLIENT_SECRET` sont tous deux définis. Lorsque les deux sont vides (valeur par défaut), elle est désactivée, même si le fichier de déploiement livré contient une section `identity.google` : l’hôte écrit une ligne qui le signale, Studio affiche la connexion par jeton sans bouton Google, et le jeton est la seule connexion. Le jeton fait alors aussi ce qu’un administrateur Google seul peut faire lorsque Google est activé, par exemple enregistrer les clés de fournisseur dans l’espace opérateur. Si une seule des deux valeurs est définie, ou si une valeur est factice ou trop courte, l’hôte refuse de démarrer : une production à moitié configurée ou mal saisie ne perd donc jamais discrètement la connexion Google.

Étapes :

1. Créez un client OAuth Google (type « Application Web ») avec l’adresse de redirection `https://<votre adresse>/api/auth/google/callback`. Placez son identifiant et son secret dans `.env` sous `GOOGLE_CLIENT_ID` et `GOOGLE_CLIENT_SECRET`.
2. Dans votre fichier de déploiement (`prod.yaml` dans `AGENTOGAMI_DEPLOY_DIR`), définissez `identity.google.public_origin` avec votre adresse, exactement telle que le navigateur l’affiche (`https://studio.example.com`). Donnez à `identity.google.allow` une seule entrée, le propriétaire, avec **le même `account`, `user`, `scopes`, `roles` et `client_staff` que le jeton dans `identity.tokens`**. Le propriétaire se connecte alors au compte que le jeton a créé, et conserve tous les agents créés avec le jeton jusqu’ici.
3. Supprimez `identity.google.invite_grant`, sauf si le panneau d’administration doit aussi inviter des personnes dans des comptes distincts.
4. Laissez l’inscription ouverte désactivée (`AGENTOGAMI_GOOGLE_OPEN_SIGNUP` non défini).
5. Dans `.env`, définissez `AGENTOGAMI_TEAM_INVITES=1`. Derrière nginx, Caddy ou un autre proxy qui réécrit `X-Forwarded-For`, définissez aussi `AGENTOGAMI_TRUST_PROXY=1`.
6. Redémarrez (`docker compose up -d`), connectez-vous avec l’adresse Google du propriétaire, et invitez des personnes sous **Paramètres → Équipe**, comme constructeur ou comme membre.

Le jeton continue de fonctionner et agit comme le propriétaire.

Limites de cette version :

- **Une seule conversation Home par compte.** Le propriétaire et les constructeurs partagent la conversation Home avec le designer ; des conversations séparées par personne ne font pas partie de cette version.
- **Les enregistrements désignent le compte.** Les agents, les exécutions et les modifications appartiennent au compte. La personne qui a fait une modification se trouve dans le journal de l’hôte (`team: request account=... person=... role=... <METHOD> <route>`), et non dans les enregistrements.
- **Lorsqu’un constructeur est retiré,** tout ce qu’il a créé reste au compte, et ses onglets Studio ouverts s’arrêtent dans les 15 secondes. Il peut toutefois garder ce qu’on lui a montré ou ce qu’il a créé hors de Studio : un secret de signature de webhook (faites-le tourner), un lien qui invite quelqu’un à saisir un identifiant (il expire après 24 heures), et les connexions auxquelles il s’est connecté avec son propre compte (retirez-les sous Connexions).
- **Un compte dont le propriétaire se connecte sous plusieurs identités** ne peut pas avoir de constructeurs.

### Connexion QA pour les contrôles automatiques des rôles d’équipe

Ceci sert à un seul objectif : permettre aux contrôles automatiques de l’opérateur (un script, une exécution Playwright) de se connecter en tant que propriétaire, constructeur et membre, pour tester les rôles d’équipe sans comptes Google réels. **Ne l’ajoutez pas à un déploiement qui n’en a pas besoin.** Sans `qa_people` dans le fichier de déploiement, la route ci-dessous n’existe pas.

Une personne QA n’est pas un nouveau type de compte. Le chemin QA remplace seulement la réponse de Google : le secret désigne une adresse, et cette adresse passe ensuite par la même admission qu’une connexion Google (la liste d’autorisation, une invitation du propriétaire du compte, sinon refus) et reçoit la même session Studio. Son rôle vient des enregistrements de l’équipe, jamais de la requête, et la règle de constructeur s’applique à elle exactement comme à un constructeur Google.

1. Ajoutez `qa_people` au fichier de déploiement seulement une fois qu’une version qui le prend en charge est déployée et stable, jamais dans le même déploiement que la mise à niveau : la version précédente refuse un fichier de déploiement contenant un champ qu’elle ne connaît pas, et un retour arrière ne démarrerait donc pas.
2. Choisissez des adresses dans un domaine de premier niveau réservé (`.test`, `.example`, `.invalid` ou `.localhost`). Aucun compte Google ne peut avoir une telle adresse : un secret QA ne peut donc jamais agir comme une vraie personne. Toute autre adresse est refusée au chargement du fichier de déploiement. Rendez-les imprévisibles, par exemple `builder-k3v9q2@x7m4p1.test` (`openssl rand -hex 3` pour chaque partie) : une adresse QA ne rejoint qu’un compte appartenant à une autre adresse QA, mais ne copiez pas celles qui figurent ci-dessous.
3. Créez un secret aléatoire par adresse (`openssl rand -hex 32`). Un secret de moins de 32 caractères, comportant moins de 8 caractères différents, formé d’un seul motif répété, factice, ou identique à un autre secret du fichier de déploiement, est refusé au démarrage, sans que la valeur apparaisse dans le message. Transmettez chacun à l’hôte comme un secret, comme tous les autres : dans un fichier Compose de surcharge, `AGENTOGAMI_SECRET_QA_OWNER_TOKEN: ${QA_OWNER_TOKEN}` sous `environment` du service `app`, avec la valeur dans `.env`.
4. Dans le fichier de déploiement, listez-les sous `identity.google`, et donnez au propriétaire QA une entrée `allow` sur le compte que les contrôles utilisent (et non sur votre compte réel) :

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

   Une copie de test sans client Google réel a toujours besoin de `identity.google` et de ses deux secrets : donnez à `client_id` et `client_secret` de longues valeurs aléatoires. La connexion Google échoue alors, et le chemin QA fonctionne. Vides, la connexion Google est désactivée, et la route QA avec elle.
5. Redémarrez. L’hôte écrit un avertissement indiquant que la connexion QA est active, avec l’environnement du déploiement.
6. Connectez-vous en tant que propriétaire QA, et invitez le constructeur et le membre comme vous inviteriez n’importe qui (**Paramètres → Équipe**, ou l’API d’équipe avec la session du propriétaire). Ils rejoignent le compte à leur première connexion QA. Une adresse QA ne rejoint qu’un compte appartenant à un autre compte QA (ici, celui du propriétaire QA) ; une invitation venant de tout autre compte, le vôtre compris, est ignorée, et une adresse QA n’obtient jamais de compte propre par l’inscription ouverte.
7. Chaque contrôle se connecte avec :

   ```bash
   curl -sS -c cookies.txt -X POST https://studio.example.com/api/auth/qa \
     -H "Origin: https://studio.example.com" \
     -H "Authorization: Bearer $QA_BUILDER_TOKEN"
   ```

   La réponse est `{"signed_in": true}` avec le cookie de session Studio ; utilisez ce cookie pour les requêtes suivantes. Une nouvelle connexion QA met fin à la session précédente de cette adresse, de sorte que chaque adresse n’a qu’une session à la fois. Un mauvais secret répond `401 not_a_qa_secret`, une adresse que personne n’a admise `403 not_invited`, et une requête venant d’une autre origine `403`. Les connexions QA partagent la limite du rappel Google : 30 par 15 minutes depuis une même adresse client (son /64 pour IPv6), puis `429 rate_limited`.

Sur un déploiement de production (`environment: prod`), une adresse QA n’agit jamais comme opérateur : un fichier de déploiement dont l’entrée `allow` d’une adresse QA définit `admin: true`, le scope ou le rôle `operator`, ou `client_staff: true`, est refusé ; la page Personnes refuse de faire d’une adresse QA un administrateur ; et un indicateur d’administrateur déjà enregistré pour une telle adresse n’accorde rien (l’hôte écrit un avertissement qui nomme le compte). Connectez l’opérateur avec Google pour les tâches d’administration. Ni les secrets ni leurs empreintes ne sont écrits dans le journal, les événements, les enregistrements de session ou l’export ; l’hôte ne garde que leurs empreintes, en mémoire.

### Mise en ligne dans Docker Compose

Le service `golive` de [`docker-compose.yml`](../../../docker-compose.yml) est le déployeur de mise en ligne
([`agentogami/hosts/golive_service.py`](../../../agentogami/hosts/golive_service.py) le prépare, puis lance
`python -m agentogami.hosts.golive_deployer`). Lorsqu’une personne clique sur **Mettre en ligne**, **Démarrer** ou **Arrêter** dans Studio, l’application écrit la demande dans une file d’attente (spool) que les deux conteneurs partagent, et le déployeur l’exécute :

- Il démarre chaque agent en ligne comme son propre projet Docker Compose (`agentogami-live-<workspace>`) : l’application de l’agent, sa propre base Postgres et sa page de chat, sur deux réseaux qui lui sont propres. Seule la page de chat est publiée, sur `127.0.0.1` au prochain port libre de `AGENTOGAMI_GOLIVE_PORTS` (par défaut `8100-8199`). Studio indique l’adresse à l’opérateur du serveur, c’est-à-dire la personne qui détient le jeton Studio.
- Il vérifie d’abord l’export de l’agent et refuse, en le nommant, ce que ce serveur ne peut pas servir (par exemple un agent qui a besoin du bac à sable de code, ou une connexion dont il ne peut pas transporter les identifiants).
- Un agent en ligne reçoit les clés de modèle de ce serveur : pour chaque fournisseur de votre fichier de déploiement, la clé que contient l’espace opérateur de Studio, sinon celle de `.env`. Il ne reçoit rien d’autre de l’environnement : ni l’adresse de la base, ni le jeton Studio. Ses appels de modèle vont directement au fournisseur, à la `base_url` de votre fichier de déploiement. Après avoir changé une clé, lancez `docker compose restart golive` et appuyez sur **Démarrer** pour chaque agent en ligne.
- Un agent en ligne continue de tourner lorsque vous arrêtez la pile, et il repart après un redémarrage de la machine (ses conteneurs ont `restart: unless-stopped`). **Arrêter** dans Studio supprime ses conteneurs et conserve ses données.

**Ce que signifie le socket Docker.** Le déployeur monte le socket Docker (`/var/run/docker.sock`, ou `DOCKER_SOCKET`). Qui contrôle ce socket contrôle cette machine en root. C’est pourquoi seul le déployeur l’a : l’application, qui fait tourner le Brain et lit l’entrée de chaque client, ne l’a jamais (`tests/hosts/test_golive_compose_service.py` le vérifie). Le déployeur ne reçoit les demandes que comme des données (identifiants, une version, le public, les origines des sites web et l’export de l’agent), génère le fichier Compose de chaque agent à partir d’un modèle fixe, et n’exécute jamais une commande, une image, un port ou un volume qu’une demande nomme. Il tourne sous l’utilisateur sans privilèges `golive` (uid 10002), avec le groupe du socket, après avoir préparé ses dossiers en root. Il utilise le réseau de la machine, parce qu’il relit chaque agent sur `127.0.0.1`.

**Où se trouve chaque élément.**

| Réglage (`.env`) | Par défaut | Ce que c’est |
|---|---|---|
| `AGENTOGAMI_GOLIVE_HOME` | `.golive` dans le dossier où vous lancez `docker compose` | Les dossiers des agents en ligne, les secrets générés (`0600`) et la configuration propre du déployeur. Un chemin absolu, monté au même chemin à l’intérieur, car le démon Docker lit les dossiers des agents sur la machine hôte. Sauvegardez-le avec les volumes Docker. Ses fichiers appartiennent à l’uid 10002 : une fois les agents arrêtés, supprimez-le avec `docker run --rm -v "$PWD:/x" alpine rm -rf /x/.golive` |
| `AGENTOGAMI_GOLIVE_PORTS` | `8100-8199` | Les ports des pages de chat, sur `127.0.0.1` |
| `AGENTOGAMI_GOLIVE_SUBNETS` | vide : `10.231.0.0/16` | La plage privée dont sont tirés les réseaux des agents. Indiquez-en une autre si celle-ci est déjà utilisée sur cette machine (deux piles sur une même machine ont besoin de deux plages) |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | Votre socket Docker, par exemple `$XDG_RUNTIME_DIR/docker.sock` avec Docker sans root |

Lancez `docker compose` depuis le même dossier à chaque fois, ou définissez `AGENTOGAMI_GOLIVE_HOME` avec un chemin absolu : le déployeur retrouve ses agents en ligne dans ce dossier.

**Sans lui.** `docker compose up -d --wait --scale golive=0` fait tourner la pile sans le déployeur. Studio indique alors que le déployeur ne tourne pas, une mise en ligne attend qu’il tourne, et les agents déjà en ligne continuent de répondre. L’export (**Paramètres → Exporter / Télécharger le paquet**) fonctionne toujours.

`docker compose logs golive` montre ce que le déployeur a fait, une ligne par étape, et pourquoi une mise en ligne a été refusée. Il ne journalise jamais une clé.

### Mise en ligne : où vont les appels de modèle d’un agent en ligne

Lorsque la mise en ligne sert des agents sur votre serveur (le déployeur de mise en ligne : le service `golive` ci-dessus, ou
`python -m agentogami.hosts.golive_deployer --config <golive.yaml>` sur une machine que vous installez vous-même),
chaque agent, interne ou destiné aux clients, tourne par défaut sur **les services de modèle de votre serveur** : la passerelle et les clés de fournisseur avec lesquelles le déployeur est configuré. Une personne qui a construit un agent peut le mettre en ligne sans aucune étape de votre part. Studio, la route de l’agent et son export le disent clairement : « services de modèle gérés de ce serveur », sans région nommée.

Pour exiger, au contraire, que chaque agent destiné aux clients tourne chez un fournisseur dans une région nommée (par exemple lorsqu’un contrat promet où les données d’un client sont traitées), écrivez `golive.routes.yaml` dans le même dossier que la configuration du déployeur (dans la pile Compose, `AGENTOGAMI_GOLIVE_HOME`) :

```yaml
policy: client        # managed (the default when there is no file) | client | test
```

Avec `policy: client`, un agent client n’est mis en ligne que si son espace de travail est affecté à une route directe dans `golive.deployments.yaml` (même dossier), ou figure sous `exceptions:` ; sinon la mise en ligne est refusée avec la phrase « Cet agent sert des clients, il a donc besoin d’une route de modèle dans une région nommée… ». Les agents internes gardent les services de modèle de votre serveur. `policy: test` sert tout et est refusé avec `env: prod`. Le déployeur relit les deux fichiers chaque minute et à chaque service : aucun redémarrage n’est nécessaire.

Le déployeur ferme les accès en cas de doute chaque fois qu’un fichier que vous avez écrit ne peut pas être suivi : un `golive.routes.yaml` illisible, qui contient une clé ou un mot de politique inconnu, ou qui ne nomme aucune politique, est lu comme `policy: client` ; un `golive.deployments.yaml` présent mais inutilisable refuse chaque agent client ; et un espace de travail affecté à une route qui échoue à ses contrôles est refusé, et jamais servi à la place sur les services de modèle de votre serveur. Rien de ce qu’un agent, son export ou Studio envoie ne peut modifier la politique : seuls ces fichiers, sur le serveur, le peuvent.

### Mise en ligne : après un redémarrage du serveur

Un agent en ligne repart tout seul lorsque le serveur redémarre. Ses conteneurs de longue durée (l’application, sa base, la page de chat et, pour un agent interne, le bac à sable de code) portent `restart: unless-stopped` : Docker les relance au démarrage. Les étapes ponctuelles (la migration de base et le chargement des connaissances) ne redémarrent jamais. Un agent que quelqu’un a arrêté reste arrêté : Arrêter supprime ses conteneurs (ses données sont conservées), il n’y a donc plus rien que Docker puisse relancer. Deux choses vous incombent : Docker doit démarrer au boot (`systemctl enable docker`), et le déployeur lui-même doit rester en marche : le service `golive` de la pile Compose a `restart: unless-stopped` ; un déployeur que vous lancez sur la machine a besoin d’une unité systemd avec `Restart=always` ou équivalent. Pendant que le déployeur est arrêté, les agents déjà en ligne continuent de répondre ; une mise en ligne ou un arrêt demandé entre-temps attend dans la file et s’exécute au retour du déployeur.

---

## 2. Empaqueter un agent construit en appliance à un seul conteneur

Une fois qu’un agent réussit son autotest de référence dans Studio, exportez son paquet depuis Studio (**Paramètres → Exporter / Télécharger le paquet**), ou assemblez un dossier d’agent (`agent.yaml`, `tools/`, `knowledge/`) et construisez-le avec [`deploy/appliance/Dockerfile`](../../../deploy/appliance/Dockerfile).

Consultez le guide d’exploitation complet de l’appliance dans [`deploy/appliance/README.md`](../../../deploy/appliance/README.md) pour :
- les modes avec PostgreSQL intégré ou externe
- le chargement automatique de l’index vectoriel des connaissances au premier démarrage
- la création et la rotation des clés `ak_` (jeton porteur) pour `/v1/chat/completions` et `/mcp`
- la console du propriétaire intégrée (`/console`) pour changer de fournisseur de modèle ou faire tourner les clés d’API sans reconstruire l’image

## Suite

- [Utiliser votre agent](USE-YOUR-AGENT.md) : adresses, clés et limites pour la page de chat, le widget, l’API et MCP.
- [Fournisseurs de modèles](PROVIDERS.md) : choisir et configurer les modèles.
- [Paramètres de référence](../../REFERENCE-PARAMETERS.md) : chaque limite et chaque valeur par défaut.
