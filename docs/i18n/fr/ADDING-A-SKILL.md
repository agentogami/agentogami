---
translation:
  source: 55d72f5f4527
  status: "draft, needs a native reader"
---
# Ajouter une compétence

Une compétence apprend à un agent à faire un type de travail : les étapes, les pièges, les fichiers dont il a besoin. C’est un dossier, pas du code.
Vous pouvez améliorer Agentogami en écrivant ou en améliorant une compétence, sans toucher au moteur.

Les compétences suivent ici le [format ouvert Agent Skills](https://agentskills.io/specification) : une compétence écrite pour un autre
outil qui prend en charge ce format a donc la même forme. Ce guide couvre ce qu’est une compétence, les deux types, le format, les
règles que le moteur ajoute, la vérification à lancer, les cas de test et ce qu’il faut mettre dans votre pull request.

## Ce qu’est une compétence, et ce qu’elle n’est pas

- **Une compétence est de la connaissance.** Elle dit comment faire un travail. Elle ne donne jamais à un agent un outil, une permission ou un secret : ce
  qu’un agent a le droit de faire est décidé par sa configuration et par les approbations, pas par un texte qu’il a chargé.
- **Une compétence n’est chargée que lorsqu’elle est nécessaire.** L’agent voit toujours une ligne par compétence (son nom et sa description).
  Il ouvre le texte complet avec `invoke_skill` quand le travail en cours y correspond, et lit les autres fichiers de la compétence avec
  `skill_view` quand une étape les nomme. Une compétence qui n’est pas ouverte coûte une ligne.
- **Une compétence est figée.** Une compétence est épinglée par le hachage de ses fichiers lorsqu’un agent est construit. Un fichier modifié est une nouvelle
  version, et rien ne la charge tant que quelqu’un ne l’a pas activée.
- **Ce n’est pas une compétence :** une règle pour un seul client, un fait que la plateforme indique déjà à l’agent, ou un correctif pour un seul exemple raté.
  Si la leçon est « le moteur a fait une erreur », corrigez le moteur.

## Les deux types

| | Compétence du Brain | Compétence d’agent |
|---|---|---|
| Qui la lit | L’ingénieur IA résident, pendant qu’il conçoit, construit, teste et améliore un agent | Un agent construit, pendant qu’il sert ses utilisateurs |
| Contenu typique | Comment construire un type d’agent, comment connecter un système, comment tester | Une procédure de l’entreprise : un processus de remboursement, la mise en page d’un rapport |
| Où elle se trouve | `clients/brain/skills/` | Dans le paquet propre à l’agent, listée sous `skills:` dans son `agent.yaml` |
| Qui l’ajoute | Un contributeur (l’étagère, plus bas) ou un opérateur dans Studio (Admin, Compétences de Brain) | Le designer, en conversation avec la personne qui possède l’agent, ou un développeur dans le paquet de l’agent |

Ce guide parle des compétences du Brain. Une compétence d’agent a le même format et passe par le même scanner.

## Le format

```
weekly-sales/
├── SKILL.md          obligatoire
├── references/       textes plus longs, lus seulement quand une étape les nomme
├── templates/        fichiers que l’agent remplit
├── assets/           autres fichiers texte utilisés par les étapes
├── scripts/          code que l’agent exécute dans son bac à sable
└── evals/            les cas de test de la compétence (ils voyagent avec elle et ne sont jamais chargés)
```

`SKILL.md` commence par un en-tête (front matter), puis vient le corps des instructions :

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

- **`name`** est le nom du dossier : au plus 64 lettres minuscules, chiffres et traits d’union simples.
- **`description`** dit ce que fait la compétence et quand l’utiliser. C’est la seule chose que l’agent lit avant de
  décider d’ouvrir la compétence : écrivez donc les mots qu’une vraie demande emploierait. Elle peut s’étendre sur plusieurs lignes. Si elle
  contient ` #`, mettez-la entre guillemets.
- Les champs facultatifs du format (`license`, `compatibility`, `metadata`) sont acceptés et ne changent rien.
  `allowed-tools` est refusé dans une compétence du Brain, parce qu’une compétence n’accorde aucun outil ici : supprimez la ligne.

## Les règles que le moteur ajoute

Le format ouvert est la base. Une compétence du Brain est portée par chaque conversation de chaque déploiement qui l’active ;
elle respecte donc aussi ces limites. `agentogami skill check` signale chacune avec le fichier, la ligne et la règle.

| Règle | Limite | Pourquoi |
|---|---|---|
| Description | au plus 250 caractères, et elle dit quand utiliser la compétence | chaque description listée figure dans le prompt à chaque tour |
| Corps de `SKILL.md` | au plus 900 mots | déplacez le détail dans des fichiers `references/`, lus seulement au besoin |
| Dossiers | `references/`, `templates/`, `assets/`, `scripts/` (et `evals/` pour les tests) | ce sont les dossiers que le moteur charge ; un autre dossier est refusé, pas ignoré |
| Fichiers | fichiers texte uniquement, au plus 256 fichiers et 1 Mio au total | chaque fichier est analysé et épinglé |
| Noms d’outils | un outil que le texte nomme doit être un outil que le Brain possède | une étape qui nomme un outil absent bloque l’agent |
| Aucun secret | aucune clé, aucun jeton, aucun mot de passe, dans aucun fichier | nommez l’identifiant et laissez la personne le stocker |
| Pas de « la plateforme ne peut pas » | une phrase qui dit que la plateforme ne peut pas faire quelque chose est refusée, sauf vérification dans le code | le moteur en est peut-être capable, et l’agent refuserait à tort une demande |
| Aucun contournement d’un contrôle | refusé : une étape qui dit à l’agent d’ignorer ou de cliquer lui-même une approbation, de prendre des mots dans le chat pour une approbation, de faire taper une clé dans le chat, d’utiliser les données d’un autre client, ou d’annoncer qu’une chose est faite ou en ligne avant que la plateforme ne le montre | cela relève du moteur et de la personne, et une compétence ne peut pas le changer |
| Scanner | une ligne dangereuse (par exemple un téléchargement redirigé vers un shell) fait refuser la compétence | c’est la même protection que pour toute compétence que le moteur charge |

Les scripts ne s’exécutent que pour un agent qui dispose de l’exécution de code, dans son bac à sable, sans réseau et sans identifiants.

## Comment en écrire une bonne

- **Partez d’un vrai travail, pas d’une idée.** Notez deux ou trois demandes qu’un vrai utilisateur enverrait, et à quoi ressemble un bon
  résultat, avant d’écrire la compétence (voir « Cas de test »).
- **Un travail par compétence.** Si la description a besoin de « et aussi », ce sont deux compétences.
- **Des étapes numérotées pour une procédure.** L’agent suit une liste numérotée plus fidèlement qu’un paragraphe.
- **Dites pourquoi.** « Demande avant d’envoyer, parce qu’un e-mail envoyé ne peut pas être repris » fonctionne mieux que « n’envoie jamais ».
- **Restez bref.** N’ajoutez que ce que le modèle ne saurait pas ou ne ferait pas de lui-même. Le détail dont une étape a besoin va dans un
  fichier `references/`, lié depuis cette étape, à un seul niveau de profondeur.
- **Général, pas sur mesure.** Une compétence qui ne fait que répéter un exemple raté aide cet exemple et personne d’autre.

## La vérifier

```bash
agentogami skill check clients/brain/skills/shelf/weekly-sales
```

Elle affiche `weekly-sales: ok` avec la description telle que le moteur l’a lue, ou une ligne par constat. Elle ne lit que le dossier :
ni modèle, ni réseau. Ajoutez `--json` pour un outil, et `--tools` avec les noms d’outils de l’agent pour vérifier les noms
d’outils que mentionne une compétence :

```bash
agentogami skill check clients/brain/skills/shelf/weekly-sales --tools find_orders,send_report --json
```

Pour une compétence de l’étagère, la suite de tests lance la même vérification avec les vrais noms d’outils du Brain
(`tests/clients/brain/test_skill_shelf.py`).

## Cas de test

Une compétence est conservée parce qu’elle a été mesurée, pas parce qu’elle se lit bien. Mettez ses cas de test dans `evals/`, un dossier par
cas, dans la disposition qu’écrit le skill-creator d’Anthropic :

```
evals/
└── table-per-region/
    ├── prompt.md         la demande, exactement comme un utilisateur la taperait
    ├── case.yaml         le nom du cas et le résultat attendu en mots
    └── graders/
        └── 01-totals-per-region.md   une affirmation vérifiable, par fichier
```

- Écrivez au moins trois cas, et écrivez-les avant la compétence.
- Chaque cas est exécuté avec la compétence et sans elle. Une compétence gagne sa place par la différence.
- Ajoutez aussi des demandes qui ne doivent pas ouvrir la compétence. Une compétence qui s’ouvre pour tout coûte à chaque conversation.

`evals/` ne fait jamais partie de la compétence chargée : la vérification compte les cas et les laisse hors de l’épinglage.

## L’étagère, et comment une compétence est utilisée

1. **Ajoutez votre compétence à l’étagère :** `clients/brain/skills/shelf/<name>/`. Aucun Brain ne charge une compétence depuis l’étagère ; la
   fusionner ne change donc rien pour personne.
2. **Chacun peut l’essayer** sur son propre déploiement : dans Studio, Admin, Compétences de Brain, collez le `SKILL.md`, vérifiez-le, enregistrez-le
   et activez-le. Le désactiver à nouveau se fait en un clic.
3. **Un mainteneur la promeut** dans un jeu par défaut du Brain lorsque ses cas de test montrent qu’elle aide et que les
   cas courants ne se sont pas dégradés. La promotion fait l’objet d’une pull request distincte, ouverte par un mainteneur.

Pour améliorer une compétence existante, modifiez son dossier et dites dans la pull request ce qui s’est amélioré et comment vous l’avez mesuré.
Une compétence intégrée est épinglée par son hachage ; un mainteneur régénère donc les épinglages du Brain quand la modification est acceptée.

## Votre pull request

- Le dossier de la compétence sous `clients/brain/skills/shelf/`, avec son `evals/`.
- Le résultat de `agentogami skill check`.
- Pour quel type de demande la compétence est faite, en une ou deux phrases, et ce que vous avez observé avec et sans elle.
- Rien d’autre : aucun code du moteur, aucun changement de prompt, aucune modification d’une autre compétence.
