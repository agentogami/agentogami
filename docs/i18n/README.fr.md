<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="56">
  </picture>
</p>

Cette traduction est un brouillon ; un locuteur natif ne l’a pas encore relue. Le README anglais fait foi.
<!-- translation: source=535f325174c3, status="draft, needs a native reader" -->

<h3 align="center">Décrivez le travail. Agentogami construit, teste et fait tourner l’agent IA de votre entreprise.</h3>

<p align="center">
  Un designer IA vous interroge, construit l’agent, le teste et le met en ligne sous forme de page de chat, de widget pour votre site web, d’API et de serveur MCP.<br>
  Les approbations, les plafonds de dépenses et les secrets sont appliqués par le moteur, et ne sont pas laissés au modèle.
</p>

<p align="center">
  <a href="https://app.agentogami.com"><b>Essayer Agentogami Cloud</b></a> ·
  <a href="#démarrage-rapide"><b>Auto-hébergement avec Docker</b></a> ·
  <a href="https://agentogami.github.io/agentogami/fr/"><b>Documentation</b></a>
</p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-4F46E5.svg" alt="Licence : Apache 2.0"></a>
  <a href="https://github.com/agentogami/agentogami/actions/workflows/ci.yml"><img src="https://github.com/agentogami/agentogami/actions/workflows/ci.yml/badge.svg" alt="État de la CI"></a>
  <a href="https://github.com/agentogami/agentogami/discussions"><img src="https://img.shields.io/badge/GitHub-Discussions-4F46E5.svg?logo=github" alt="GitHub Discussions"></a>
  <!-- owner: replace DISCORD_INVITE_URL with the server's invite link -->
  <a href="DISCORD_INVITE_URL"><img src="https://img.shields.io/badge/chat-Discord-5865F2.svg?logo=discord&logoColor=white" alt="Discord"></a>
</p>

<p align="center"><sub>
  <a href="../../README.md">English</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <b>Français</b> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.ar.md">العربية</a>&lrm; ·
  <a href="README.fa.md">فارسی</a>&lrm; ·
  <a href="README.de.md">Deutsch</a>
</sub></p>

<p align="center">
  <img src="../assets/screenshots/studio-designer.png" alt="Studio : le designer a construit l’agent d’aide d’une boutique de fleurs, 16 questions de test sur 17 réussies, et il est prêt à être mis en ligne" width="100%">
  <br><sub>Vous parlez au designer à gauche. Il construit l’agent, lance un autotest et affiche le rapport à droite. C’est vous qui décidez de la mise en ligne.</sub>
</p>

## Démarrage rapide

Il vous faut Docker et une clé de modèle, par exemple depuis [OpenRouter](https://openrouter.ai).

**1. Récupérez le code**

```bash
git clone https://github.com/agentogami/agentogami.git && cd agentogami
```

**2. Lancez-le**

```bash
docker compose up -d --wait
```

Cela lance Studio, le designer, PostgreSQL et le service de mise en ligne, et rend la main lorsque Studio répond. Il utilise l’image prête à l’emploi, ou la construit à partir de votre copie lorsqu’il ne peut pas la télécharger. Vous avez modifié le code ? Lancez `docker compose up --build -d --wait`.

**3. Ouvrez Studio et ajoutez votre clé**

Ouvrez <http://127.0.0.1:8080> et connectez-vous avec le jeton `agm-local-dev-token`. Ouvrez **Espace opérateur → Modèles et clés** et ajoutez votre clé de modèle : le designer l’utilise tout de suite, sans redémarrage. Décrivez ensuite l’agent souhaité dans la zone de texte, et le designer prend le relais. Une fois l’agent construit, cliquez sur **Mettre en ligne** : Studio affiche sa page de chat, par exemple <http://127.0.0.1:8100/chat>.

Le port 8080 est occupé ? Définissez `STUDIO_PORT=8090` dans un fichier `.env` (copiez [`.env.example`](../../.env.example)) et ouvrez le port 8090. Avant de partager le serveur, définissez aussi votre propre `STUDIO_ACCESS_TOKEN`. Les clés, le plafond de dépenses du premier jour et la mise en ligne sont expliqués dans [Auto-hébergement](https://agentogami.github.io/agentogami/fr/self-hosting/) ; les autres configurations de modèles et l’espace de développement se trouvent dans le [guide de démarrage rapide](https://agentogami.github.io/agentogami/fr/quickstart/).

## Ce que vous obtenez

| | | |
|---|---|---|
| **Un designer qui construit pour vous**<br>Il vous pose des questions sur votre activité, puis écrit l’agent, ses connaissances et ses questions de test. Demandez-lui des changements en termes simples. | **Un autotest avant la mise en ligne**<br>Le designer fait passer l’agent par ses questions de test et vous montre le rapport. La mise en ligne est votre clic. | **Quatre façons d’atteindre un agent en ligne**<br>Une page de chat à partager, un widget pour votre site web, une API au format OpenAI et un serveur MCP pour Claude, Cursor ou VS Code. |
| **Approbations des actions**<br>Une action qui modifie quelque chose attend qu’une personne approuve les arguments exacts. Un argument modifié demande une nouvelle approbation. | **Plafonds de dépenses**<br>Chaque appel de modèle est comparé à un budget avant d’être envoyé. Chaque agent a une limite par jour et une limite par réponse. | **Connaissances tirées de votre site et de vos fichiers**<br>Les pages de site web et les documents (PDF, Word, texte) deviennent des connaissances consultables, et les réponses citent leurs sources. |
| **Compétences au format ouvert**<br>Apprenez à un agent un métier à l’aide d’un dossier de textes au format Agent Skills. Une compétence est vérifiée et figée par son empreinte, et ne donne jamais un outil. | **Tout fournisseur de modèles**<br>Anthropic, OpenAI, OpenRouter, Gemini, ou un modèle local avec Ollama, vLLM ou LM Studio. Une seule passerelle gère les relances et les replis. | **Les secrets restent secrets**<br>Les clés sont stockées chiffrées. Les prompts, les journaux et les exports ne contiennent qu’une référence à une clé, jamais sa valeur. |

## En images

<table>
  <tr>
    <td width="50%"><img src="../assets/screenshots/studio-use-your-agent.png" alt="Studio : la page de chat, le widget de site web, l’API et le MCP d’un agent en ligne, chacun avec son adresse et ses limites"></td>
    <td width="50%"><img src="../assets/screenshots/public-chat.png" alt="La page de chat publique d’un agent en ligne répondant à la question d’un client"></td>
  </tr>
  <tr>
    <td><sub><b>Utiliser votre agent.</b> Chaque façon d’atteindre un agent en ligne, avec son adresse et ses limites, sur une seule page.</sub></td>
    <td><sub><b>La page de chat.</b> Ce que voient vos clients. Ils n’ont pas besoin de compte.</sub></td>
  </tr>
</table>

## Comparaison

Chaque approche convient à un travail différent. Voici la place d’Agentogami.

| | Ce que vous faites | Cela convient lorsque |
|---|---|---|
| **Construire à la main** (un framework d’agents et votre propre code) | Vous écrivez la boucle de l’agent, les outils, les tests, l’hébergement et les garde-fous. | Vous voulez un contrôle total et disposez d’ingénieurs pour cela. Agentogami tourne sur [PydanticAI](https://ai.pydantic.dev/), et vous pouvez toujours [écrire vos propres outils](https://agentogami.github.io/agentogami/fr/mcp-and-tools/) en Python. |
| **Outils de workflow** (dans l’esprit de n8n) | Vous dessinez le processus sur un canevas, nœud par nœud, et reliez de nombreuses applications. | Les étapes sont connues à l’avance et le travail consiste à déplacer des données entre des systèmes. |
| **Constructeurs d’applications** (dans l’esprit de Dify) | Vous assemblez prompts, connaissances et enchaînements dans un outil visuel, puis vous testez et publiez. | Vous voulez façonner chaque partie de l’application vous-même. |
| **Agentogami** | Vous décrivez le travail en conversation. Le designer construit et teste l’agent, et le moteur applique les approbations, les plafonds de dépenses et les secrets. | Vous voulez un agent fonctionnel et encadré pour un travail précis de votre entreprise, sans le concevoir vous-même. |

## Fonctionnement

```mermaid
flowchart LR
    you(["Vous"]) --> brain["Le designer<br/>vous interroge"]
    brain --> build["Construire"]
    build --> test["Autotest"]
    test --> live["Mettre en ligne<br/>(votre clic)"]
    live --> chat["Page de chat"]
    live --> widget["Widget de site web"]
    live --> api["API de style OpenAI"]
    live --> mcp["MCP"]

    subgraph kernel["Moteur encadré"]
        direction LR
        gw["Passerelle<br/>modèles, budgets, relances"]
        dp["Dispatch<br/>outils, permissions, approbations"]
        db[("PostgreSQL<br/>un seul écrivain par table")]
    end
    brain -.-> kernel
    live -.-> kernel

    classDef action fill:#EEF2FF,stroke:#4F46E5,color:#1E1B4B
    classDef brainNode fill:#FDF4FF,stroke:#C026D3,color:#4A044E
    classDef core fill:#F8FAFC,stroke:#94A3B8,color:#0F172A
    class build,test,live,chat,widget,api,mcp,you action
    class brain brainNode
    class gw,dp,db core
```

Chaque appel de modèle passe par une seule passerelle, et chaque appel d’outil par dispatch, qui vérifie les permissions, les budgets et les approbations, puis enregistre l’appel. Le designer peut construire un agent, mais il ne peut pas approuver son propre travail. Pour en savoir plus, lisez [Comment un agent fonctionne](https://agentogami.github.io/agentogami/fr/how-an-agent-works/) et [Architecture](https://agentogami.github.io/agentogami/fr/architecture/).

## Utiliser votre agent depuis du code

Un agent en ligne parle le format de chat d’OpenAI : n’importe quel client OpenAI fonctionne donc :

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://<your-host>/agents/<agent-slug>/v1", api_key=os.environ["AGENTOGAMI_API_KEY"])
reply = client.chat.completions.create(model="agent", messages=[{"role": "user", "content": "Where is my order 4417?"}])
print(reply.choices[0].message.content)
```

Studio affiche l’adresse exacte et crée la clé. Le widget, MCP, les limites et les erreurs sont décrits dans [Utiliser votre agent](https://agentogami.github.io/agentogami/fr/use-your-agent/).

## Les façons de le faire tourner

- **Agentogami Cloud.** Le service hébergé sur [app.agentogami.com](https://app.agentogami.com). Rien à installer.
- **Auto-hébergement avec Docker Compose.** Studio, le designer et PostgreSQL sur votre machine ou votre serveur, comme dans le [Démarrage rapide](#démarrage-rapide). Les réglages de production et la connexion d’équipe sont décrits dans [Auto-hébergement](https://agentogami.github.io/agentogami/fr/self-hosting/).
- **Un agent, un conteneur.** Empaquetez un agent construit avec sa page de chat, son API et son serveur MCP dans un [conteneur unique](https://agentogami.github.io/agentogami/fr/self-hosting/).
- **Depuis le code.** [Votre premier agent](https://agentogami.github.io/agentogami/fr/first-agent/) en construit un depuis la ligne de commande en cinq étapes, et [`examples/`](../../examples) contient cinq petits agents à lire et à lancer.

## Documentation

Le [site de documentation](https://agentogami.github.io/agentogami/) présente tous les guides. Les mêmes pages se trouvent dans [`docs/`](../README.md).

| Commencer ici | Le faire tourner | L’étendre | Le comprendre |
|---|---|---|---|
| [Démarrage rapide](https://agentogami.github.io/agentogami/fr/quickstart/) | [Auto-hébergement](https://agentogami.github.io/agentogami/fr/self-hosting/) | [Outils et MCP](https://agentogami.github.io/agentogami/fr/mcp-and-tools/) | [Comment un agent fonctionne](https://agentogami.github.io/agentogami/fr/how-an-agent-works/) |
| [Votre premier agent](https://agentogami.github.io/agentogami/fr/first-agent/) | [Fournisseurs de modèles](https://agentogami.github.io/agentogami/fr/providers/) | [Ajouter une connexion](https://agentogami.github.io/agentogami/fr/adding-a-connection/) | [Architecture](https://agentogami.github.io/agentogami/fr/architecture/) |
| [Utiliser votre agent](https://agentogami.github.io/agentogami/fr/use-your-agent/) | | [Ajouter une compétence](https://agentogami.github.io/agentogami/fr/adding-a-skill/) | [Paramètres de référence](../REFERENCE-PARAMETERS.md) |

## Communauté

- **[GitHub Discussions](https://github.com/agentogami/agentogami/discussions)** : posez vos questions dans [Q&R](https://github.com/agentogami/agentogami/discussions/categories/q-a), proposez une idée dans [Idées](https://github.com/agentogami/agentogami/discussions/categories/ideas), et montrez l’agent que vous avez construit dans [Présentations](https://github.com/agentogami/agentogami/discussions/categories/show-and-tell).
- **[Discord](DISCORD_INVITE_URL)** : échangez avec d’autres bâtisseurs et avec les mainteneurs. <!-- owner: replace DISCORD_INVITE_URL -->
- **[Issues](https://github.com/agentogami/agentogami/issues)** : un bogue que vous pouvez reproduire, avec les étapes.
- **Sécurité** : signalez une vulnérabilité en privé, jamais dans une issue publique. Voir [SECURITY.md](../../SECURITY.md).

Pour bien poser une question et partager votre travail, lisez [COMMUNITY.md](../../COMMUNITY.md). Chacun qui participe suit le [Code de conduite](../../CODE_OF_CONDUCT.md).

## Contribuer

Les contributions sont les bienvenues, et la plupart ne demandent aucune connaissance du moteur :

- **Une première contribution.** Choisissez une [bonne première issue](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22) et indiquez en commentaire que vous vous en occupez.
- **Une compétence.** Un dossier de textes qui apprend à un agent un métier. Voir [Ajouter une compétence](https://agentogami.github.io/agentogami/fr/adding-a-skill/).
- **Une connexion.** Un petit fichier YAML qui apprend au designer un système extérieur. Voir [Ajouter une connexion](https://agentogami.github.io/agentogami/fr/adding-a-connection/).
- **Une traduction.** Les issues portant l’étiquette [`i18n`](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3Ai18n).

[CONTRIBUTING.md](../../CONTRIBUTING.md) vous mène d’un clone à une pull request en cinq étapes, et [AGENTS.md](../../AGENTS.md) contient les règles que suit chaque modification.

## Licence

[Apache License 2.0](../../LICENSE). Voir aussi [NOTICE](../../NOTICE) et [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md).
« Agentogami » et les marques en origami d’Agentogami sont des marques d’Alex Mofidi, qui ne sont pas accordées sous la licence Apache-2.0.
