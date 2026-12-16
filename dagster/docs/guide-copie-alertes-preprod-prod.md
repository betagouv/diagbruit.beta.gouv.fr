# Copier des alertes PLU de la préprod vers la prod : un exemple pas à pas

Ce guide montre, sur un exemple complet, comment faire passer des **alertes PLU**
(les textes affichés sur les zones PLU d'un diagnostic) du CMS de **préprod**
vers le CMS de **prod**. Pas besoin de connaître le code : il suffit de
copier-coller des commandes et de lire le rapport affiché.

> **En une phrase** : on prépare les alertes en préprod, on demande à l'outil
> « qu'est-ce que tu ferais ? » (simulation), on vérifie sa réponse, puis on lui
> dit « vas-y ».

---

## Ce qu'il faut savoir avant de commencer

- **L'outil ne supprime jamais rien en prod.** Il crée ou met à jour des alertes,
  c'est tout.
- **Par défaut, il ne fait que simuler.** Tant qu'on n'écrit pas
  `"dry_run": false`, rien n'est modifié en prod : il affiche seulement ce qu'il
  ferait.
- **Il ne copie que les alertes publiées en préprod.** Une alerte restée en
  brouillon en préprod est ignorée.
- **Les alertes sont reconnues par leur identifiant** (`alert_slug`, par exemple
  `alert-test1`), qui doit être le même en préprod et en prod.
- **Une seule alerte incomplète bloque tout** (champ « source », « référence »,
  « label » ou contenu vide, lien vers la préprod…). Dans ce cas, rien n'est
  écrit et le rapport dit quelle alerte corriger.
- **Avant d'écrire, l'outil fait une sauvegarde** des alertes de la prod.

### Préparation (une fois, avec l'équipe technique)

L'équipe technique vous fournit une ligne à coller dans votre terminal. Elle
contient les accès à la base et aux deux CMS (**ne jamais la partager**). Elle
ressemble à ceci :

```bash
ONE_OFF_ENV=(-e DB_HOST=… -e DB_PORT=… -e DB_NAME=… -e DB_USER=… -e DB_PASSWORD=…
  -e STRAPI_SOURCE_URL=https://<cms-preprod> -e STRAPI_SOURCE_TOKEN=…
  -e STRAPI_TARGET_URL=https://cms.diagbruit.beta.gouv.fr -e STRAPI_TARGET_TOKEN=…)
```

Collez-la une fois au début de la session dans votre terminal. Toutes les
commandes ci-dessous l'utilisent.

### Comment lire le rapport

Chaque lancement affiche un rapport. La ligne importante est le tableau :

| Colonne | Signification |
|---|---|
| **À créer** | alertes qui n'existent pas encore en prod |
| **À modifier** | alertes qui existent en prod mais dont le texte a changé en préprod |
| **À publier** | alertes déjà copiées en brouillon en prod, qu'il reste à mettre en ligne |
| **Identiques** | alertes déjà à jour en prod : rien à faire |
| **Uniquement en cible** | alertes présentes en prod mais pas en préprod (jamais supprimées) |

Le rapport se termine par une section **« Couverture `public.noisezone` »** :
elle liste les zones PLU de la base qui n'ont pas encore d'alerte en ligne en
prod. Elle est informative et ne bloque jamais rien ; on peut l'ignorer pour
les alertes de test.

> Les chiffres et les rapports de ce guide sont des exemples : les vôtres
> dépendront du contenu réel des CMS.

---

## Étape 1 — Créer 3 alertes en préprod

Dans l'admin Strapi de **préprod**, menu *Noisezone-alert*, créer trois alertes :

| `alert_slug` | Titre | Label |
|---|---|---|
| `alert-test1` | Alerte de test 1 | ZONE SOUMISE AU BRUIT |
| `alert-test2` | Alerte de test 2 | ZONE SOUMISE AU BRUIT |
| `alert-test3` | Alerte de test 3 | ZONE CALME |

Pour chacune, vérifier avant d'enregistrer :

- ✅ **Contenu** rempli (du vrai texte, pas seulement une image) ;
- ✅ **Source** remplie (ex. « Plan Local d'Urbanisme (PLU) ») ;
- ✅ **Référence** remplie (ex. « Règlement, zone UE4 ») ;
- ✅ **Label** : « ZONE SOUMISE AU BRUIT » ou « ZONE CALME » ;
- ✅ aucun lien vers la préprod ni d'image importée depuis la préprod ;
- ✅ cliquer sur **Publier** (une alerte en brouillon ne sera pas copiée).

---

## Étape 2 — Simulation : que ferait l'outil ?

On lance l'outil **sans rien changer** (simulation, c'est le mode par défaut) :

```bash
scalingo --app diag-bruit-dagster --region osc-fr1 run "${ONE_OFF_ENV[@]}" \
  'cd dagster && python run_job.py noisezone_alerts_promote_job'
```

Rapport obtenu (exemple) :

```text
**Mode :** DRY-RUN (aucune écriture)

| À créer | À modifier | À publier | Identiques | Uniquement en cible |
|---|---|---|---|---|
| 3 | 0 | 0 | 51 | 0 |

### Écritures prévues

| Alerte | Action | Champs |
|---|---|---|
| `alert-test1` | create | title, content, source, reference, label |
| `alert-test2` | create | title, content, source, reference, label |
| `alert-test3` | create | title, content, source, reference, label |
```

**Lecture :** l'outil créerait nos 3 alertes, n'en modifierait aucune, et les 51
autres sont déjà identiques en prod. Rien n'a été écrit.

> Si une section **« ⛔ Bloquant »** apparaît, corriger en préprod l'alerte citée
> (puis la republier) et relancer cette étape.

---

## Étape 3 — Choisir précisément quelles alertes copier

On peut limiter l'outil à certaines alertes avec le réglage `slugs` :

- `*` veut dire « n'importe quelle suite de caractères » :
  `alert-test*` = toutes les alertes dont l'identifiant commence par `alert-test` ;
- `!` devant une entrée veut dire « sauf » :
  `!alert-test2` = sans `alert-test2`.

Ici, on veut **toutes les alertes de test, sauf la n°2**. Toujours en simulation :

```bash
scalingo --app diag-bruit-dagster --region osc-fr1 run "${ONE_OFF_ENV[@]}" \
  'cd dagster && python run_job.py noisezone_alerts_promote_job --op-config "{\"slugs\": [\"alert-test*\", \"!alert-test2\"]}"'
```

Rapport :

```text
**Mode :** DRY-RUN (aucune écriture)

| À créer | À modifier | À publier | Identiques | Uniquement en cible |
|---|---|---|---|---|
| 2 | 0 | 0 | 0 | 0 |

### Écritures prévues

| Alerte | Action | Champs |
|---|---|---|
| `alert-test1` | create | title, content, source, reference, label |
| `alert-test3` | create | title, content, source, reference, label |
```

**Lecture :** seules `alert-test1` et `alert-test3` sont concernées ; les 51
autres alertes ne sont plus comptées, car on ne les a pas sélectionnées.

> Attention aux fautes de frappe : une entrée qui ne correspond à aucune alerte
> (ex. `!alert-tset2`) bloque l'outil, pour éviter de copier par erreur ce
> qu'on voulait exclure.

---

## Étape 4 — Pour de vrai : copier les alertes

On reprend exactement la même commande en ajoutant `"dry_run": false` :

```bash
scalingo --app diag-bruit-dagster --region osc-fr1 run "${ONE_OFF_ENV[@]}" \
  'cd dagster && python run_job.py noisezone_alerts_promote_job --op-config "{\"dry_run\": false, \"slugs\": [\"alert-test*\", \"!alert-test2\"]}"'
```

Messages à la fin :

```text
Target backed up to s3://…/noisezone_alerts/backups/…json
create `alert-test1` (draft)
create `alert-test3` (draft)
```

**Lecture :** la prod a été sauvegardée, puis les deux alertes ont été créées
**en brouillon** (`draft`) : elles existent dans l'admin Strapi de prod, mais
ne sont pas encore visibles dans les diagnostics. C'est le comportement par
défaut, pour pouvoir les relire avant de les mettre en ligne.

👉 Ouvrir l'admin Strapi de **prod**, menu *Noisezone-alert* : `alert-test1` et
`alert-test3` y sont, au statut « Brouillon ». Les relire.

---

## Étape 5 — Les 3 alertes en ligne en prod

Il reste à copier `alert-test2` et à **mettre en ligne** les trois. On
sélectionne toutes les alertes de test et on ajoute `"publish": true` :

```bash
scalingo --app diag-bruit-dagster --region osc-fr1 run "${ONE_OFF_ENV[@]}" \
  'cd dagster && python run_job.py noisezone_alerts_promote_job --op-config "{\"dry_run\": false, \"publish\": true, \"slugs\": [\"alert-test*\"]}"'
```

Rapport :

```text
**Mode :** ÉCRITURE + publication

| À créer | À modifier | À publier | Identiques | Uniquement en cible |
|---|---|---|---|---|
| 1 | 0 | 2 | 0 | 0 |

### Écritures prévues

| Alerte | Action | Champs |
|---|---|---|
| `alert-test2` | create | title, content, source, reference, label |
| `alert-test1` | publish | title, content, source, reference, label |
| `alert-test3` | publish | title, content, source, reference, label |
```

**Lecture :** `alert-test2` est créée et publiée directement ; `alert-test1` et
`alert-test3`, déjà présentes en brouillon, sont mises en ligne.

✅ **Résultat :** dans l'admin Strapi de prod, les 3 alertes sont au statut
« Publié ». Elles apparaissent dans les diagnostics de prod (après quelques
minutes : l'application garde les textes en mémoire un court moment).

> Astuce : on aurait pu aussi publier les brouillons à la main dans l'admin
> Strapi de prod. `"publish": true` évite de le faire alerte par alerte.

---

## Étape 6 — Une alerte modifiée : ne faire que les mises à jour

Quelques jours plus tard, en préprod :

- on **corrige la référence** de `alert-test1` (« Règlement, zone UE4 » devient
  « Règlement, zone UE5 ») et on la **publie** ;
- quelqu'un a aussi créé et publié une nouvelle `alert-test4`, qui **n'est pas
  prête** pour la prod.

On veut appliquer la correction de `alert-test1` **sans créer `alert-test4`**.
Pour ça, deux réglages :

| Réglage | Par défaut | Effet quand il vaut `false` |
|---|---|---|
| `create` | `true` | l'outil **ne crée aucune** nouvelle alerte en prod |
| `modify` | `true` | l'outil **ne modifie aucune** alerte existante en prod |

Ici on veut seulement modifier : `"create": false`. D'abord en simulation :

```bash
scalingo --app diag-bruit-dagster --region osc-fr1 run "${ONE_OFF_ENV[@]}" \
  'cd dagster && python run_job.py noisezone_alerts_promote_job --op-config "{\"create\": false, \"publish\": true, \"slugs\": [\"alert-test*\"]}"'
```

Rapport :

```text
**Mode :** DRY-RUN (aucune écriture) — modification uniquement

| À créer | À modifier | À publier | Identiques | Uniquement en cible |
|---|---|---|---|---|
| 0 | 1 | 0 | 2 | 0 |

### Écritures prévues

| Alerte | Action | Champs |
|---|---|---|
| `alert-test1` | update | reference |

### Non créées (`create=false`)
- `alert-test4`
```

**Lecture :** l'outil a bien repéré que seul le champ **référence** de
`alert-test1` a changé. `alert-test2` et `alert-test3` sont identiques.
`alert-test4` est mise de côté (« Non créées ») et ne sera pas touchée.

C'est ce qu'on veut : on relance la même commande avec `"dry_run": false` :

```bash
scalingo --app diag-bruit-dagster --region osc-fr1 run "${ONE_OFF_ENV[@]}" \
  'cd dagster && python run_job.py noisezone_alerts_promote_job --op-config "{\"dry_run\": false, \"create\": false, \"publish\": true, \"slugs\": [\"alert-test*\"]}"'
```

Messages à la fin :

```text
Target backed up to s3://…/noisezone_alerts/backups/…json
update `alert-test1` (published)
```

---

## Étape 7 — Vérifier la modification en prod

- Dans l'admin Strapi de **prod**, ouvrir `alert-test1` : la référence est
  maintenant « Règlement, zone UE5 », au statut « Publié ».
- `alert-test4` n'existe pas en prod.
- Relancer la simulation de l'étape 6 : `alert-test1` est passée dans
  « Identiques », plus rien n'est à modifier.

✅ **La correction est en ligne en prod.**

---

## Pour finir : nettoyer les alertes de test

L'outil ne supprime jamais rien. Une fois l'essai terminé, supprimer à la main
`alert-test1`, `alert-test2` et `alert-test3` dans l'admin Strapi de **prod**
(et `alert-test1` à `alert-test4` en préprod si elles ne servent plus).

---

## Aide-mémoire

| Je veux… | Réglages à ajouter dans `--op-config` |
|---|---|
| voir ce qui se passerait, sans rien changer | rien (c'est le défaut) |
| copier pour de vrai | `"dry_run": false` |
| mettre en ligne directement (sinon : brouillon) | `"publish": true` |
| seulement certaines alertes | `"slugs": ["alert-01", "alert-02"]` |
| toutes celles qui commencent par… | `"slugs": ["alert-RennesMetropole*"]` |
| toutes celles-là, sauf une | `"slugs": ["alert-test*", "!alert-test2"]` |
| seulement les mises à jour (ne rien créer) | `"create": false` |
| seulement les nouvelles alertes (ne rien modifier) | `"modify": false` |

Règle d'or : **toujours lancer la simulation d'abord**, lire le rapport, puis
relancer la même commande avec `"dry_run": false`.

En cas de problème, la sauvegarde indiquée dans les messages
(`Target backed up to s3://…`) permet à l'équipe technique de remettre la prod
dans l'état d'avant (voir le README Dagster, section « Restoring the target »).
