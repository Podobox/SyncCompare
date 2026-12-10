# 🔄 SyncCompare

**Compare deux dossiers d'un coup d'œil, puis synchronise-les à la main, sans jamais perdre un fichier par accident.**

Idéal pour garder un dossier de ton PC et celui de ta clé USB à jour.

![Vue générale](screenshots/01-comparaison.png)

---

## 🚀 Lancer l'application

```bash
pip install PySide6
python sync_compare.py
```

Tu peux aussi donner directement les deux dossiers :

```bash
python sync_compare.py "C:\Users\Moi\Documents\Projet" "E:\Projet"
```

> Testé avec Python 3.13 et PySide6 6.12.

---

## 🧭 En 4 étapes

| | Étape | Comment |
|:-:|---|---|
| **1** | **Choisis tes deux dossiers** | Bouton *Parcourir…* ou glisse-dépose un dossier dans le champ. Le bouton **⇄** inverse gauche et droite. |
| **2** | **Compare** | La comparaison démarre toute seule, ou clique sur **Comparer** (`F5`). |
| **3** | **Prépare tes modifications** | Clique sur les flèches ➜ ⬅ de la colonne centrale. *Rien n'est encore écrit sur le disque.* |
| **4** | **Valide** | Clique sur **✔ Valider** en bas à droite (`Ctrl+S`) pour appliquer tout d'un coup. |

---

## 🎨 Les couleurs

| Couleur | Signification |
|:-:|---|
| 🟩 **Vert** | Ce côté a la version **la plus récente** (avec l'écart de temps : « +2 h 29 ») |
| 🟧 **Orange** | Ce côté a la version **plus ancienne** |
| 🟦 **Bleu** | L'élément n'existe **que d'un seul côté** |
| 🟥 **Rouge** | **Conflit** : même date mais contenu différent, ou un dossier d'un côté et un fichier de l'autre |
| 🟪 **Violet** | Modification **en attente** de validation |
| 🟥 **Rouge barré** | Suppression **en attente** de validation |
| ⬜ **Gris** | Identique (masqué par défaut) |

---

## ➡️ Les flèches

Chaque ligne a deux boutons au centre : **⬅** (vers la gauche) et **➡** (vers la droite).

| Bouton | Ce qu'il fait |
|:-:|---|
| 🟩 **Flèche verte** | Copie un fichier **nouveau ou plus récent** vers l'autre côté. Sans risque. |
| 🟧 **Flèche orange** | Copie en **écrasant** une version plus récente ou différente. À utiliser en connaissance de cause. |
| 🔴 **Flèche rouge** → 🗑️ | Sur un élément présent d'un seul côté : prépare sa **suppression**. Au survol, la flèche devient un bouton rouge avec une corbeille. |
| ▫️ **Flèche grisée** | Rien à faire dans ce sens. |

Sur un **dossier**, la flèche agit sur tout ce qu'il contient qui diffère.

![Suppression au survol](screenshots/02-corbeille.png)

*Ici, le pointeur est sur la flèche de gauche de « Presentation_finale.pptx » : elle devient une corbeille.*

---

## ✅ Rien ne change avant « Valider »

Chaque clic prépare une modification : la ligne passe en **violet** (copie) ou en **rouge barré** (suppression). Le disque reste intact.

![Modifications en attente](screenshots/03-en-attente.png)

### ↩️ Annuler / Rétablir

Comme dans Word, en haut à gauche :

![Boutons annuler / rétablir](screenshots/04-barre-haut.png)

- **↩ Annuler** : `Ctrl+Z`
- **↪ Rétablir** : `Ctrl+Y`

Une fois **« Valider »** cliqué, l'historique est vidé : on ne peut plus revenir en arrière.

### ✔ Valider

![Bouton Valider](screenshots/05-barre-bas.png)

Le bouton affiche le nombre de modifications en attente. Une confirmation s'ouvre s'il y a des **suppressions** ou des **écrasements**. Les simples copies partent directement.

Si tu fermes l'application ou relances une comparaison avec des modifications en attente, on te demande si tu veux les abandonner. Dans ce cas, le disque n'a pas été touché.

---

## 🛠️ Autres fonctions

| Fonction | Comment |
|---|---|
| **Filtrer par type** | Les pastilles en haut (*Gauche seulement*, *Conflits*…) affichent ou masquent chaque catégorie, avec leur compteur. |
| **Rechercher un nom** | Champ de recherche, `Ctrl+F`. |
| **Copier une sélection** | Sélectionne plusieurs lignes puis `Ctrl+→` / `Ctrl+←` (ou les boutons du bas). |
| **Supprimer une sélection** | `Suppr` (éléments présents d'un seul côté). |
| **Tout synchroniser** | Menu **Préparer une synchronisation…** : tout copier vers la droite, tout copier vers la gauche, ou **fusionner dans les deux sens** (le plus récent gagne). Les conflits ne sont jamais touchés. |
| **Voir les différences** | Double-clic sur un fichier texte qui diffère : affichage ligne à ligne. |
| **Ouvrir un fichier ou son dossier** | Clic droit sur la ligne. |
| **Ignorer des fichiers** | Champ *Ignorer* : noms ou motifs séparés par des virgules (`Thumbs.db, *.tmp`…). |
| **Vérifier le contenu** | Case *Comparer aussi le contenu…* : détecte un fichier modifié sans changement de date (plus lent). |
| **Thème sombre** | Menu *Affichage*. |

![Thème sombre](screenshots/06-theme-sombre.png)

---

## ⌨️ Raccourcis

| Raccourci | Action |
|---|---|
| `F5` | Comparer |
| `Ctrl+Z` / `Ctrl+Y` | Annuler / Rétablir |
| `Ctrl+S` | Valider |
| `Ctrl+→` / `Ctrl+←` | Copier la sélection vers la droite / la gauche |
| `Suppr` | Supprimer la sélection (éléments d'un seul côté) |
| `Ctrl+F` | Rechercher |
| `Ctrl+Q` | Quitter |

---

## 🛡️ Ce que l'application fait pour te protéger

- Aucune modification sur le disque tant que tu n'as pas cliqué sur **Valider**.
- Chaque copie passe par un fichier temporaire : si la clé est débranchée en cours de route, il ne reste pas de fichier à moitié écrit.
- L'espace disponible est vérifié avant de copier.
- Les dates de modification sont conservées à la copie.
- Une tolérance de 2 secondes évite les fausses différences avec les clés USB en FAT.
- Si deux fichiers ont la même taille mais pas la même date, leur contenu est comparé : pas de faux « plus récent ».
- ⚠️ **La suppression est définitive** (elle ne passe pas par la corbeille du système), d'où la confirmation avant d'appliquer.

---

## ❓ Questions fréquentes

**Pourquoi mes fichiers identiques n'apparaissent pas ?**
Ils sont masqués par défaut : coche la pastille **Identiques** pour les afficher.

**Pourquoi y a-t-il une flèche orange et pas verte ?**
Cette copie remplacerait une version plus récente ou différente. Vérifie la ligne avant de continuer.

**Je me suis trompé après avoir cliqué sur Valider.**
Il n'y a plus de retour en arrière après la validation. Relance une comparaison et recopie dans l'autre sens si le fichier existe encore de l'autre côté.

**Un conflit rouge, que faire ?**
Double-clique sur le fichier pour voir les différences (fichiers texte), puis choisis une des deux flèches orange selon la version à garder.
