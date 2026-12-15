# Les Dégâts : l'impact des posts de Trump et de Musk sur les marchés

Projet de data engineering : un entrepôt de données SQL Server, alimenté par SSIS et Python, pour mesurer si les posts de **Donald Trump** (Truth Social) et d'**Elon Musk** (X) font bouger les marchés financiers.

> Un tweet, et les marchés s'affolent ?

**Stack :** Python · SQL Server · SSIS · LLM (Claude Haiku) · Power BI

**En chiffres :** 41 045 posts classés (Trump 22 618, Musk 18 427) · 7 005 501 lignes de prix à la minute · 14 actifs · 432 275 lignes dans la table de faits d'impact · run complet en 9 min 02 s

## Questions business

1. Quel est l'impact des posts de Donald Trump sur les marchés ?
2. Un post d'Elon Musk crée-t-il vraiment de la volatilité sur le Bitcoin ?

Tous les posts ne se valent pas : chacun reçoit d'abord un **score de pertinence économique** (0 à 100) attribué par un LLM, pour séparer les posts utiles du bruit.

## Résumé des résultats

Méthode : on mesure l'amplitude du mouvement du prix dans l'heure qui suit un post et on la compare à un moment **sans post à la même heure de la journée**, en excluant les rafales de posts et les heures de publications macroéconomiques.

| Question | Résultat |
|---|---|
| Trump, 14 actifs | Les posts pertinents font plus bouger les prix que les autres. Mouvement moyen sur 1 h (pertinent contre sans post) : BTC 0,38 % contre 0,32 %, ES 0,17 % contre 0,13 %, secteur financier (XLF) 0,26 % contre 0,17 %, or 0,19 % contre 0,17 %. |
| Musk, Bitcoin | Pas plus de mouvement qu'en l'absence de post : aucun effet détectable. |
| Prédire l'impact d'un post à partir de son texte | KNN sur 1 134 posts de Trump : AUC 0,56 (le hasard donne 0,5). La régression logistique (0,48) et le gradient boosting (0,44) ne font pas mieux : le modèle compare des mots, pas du sens. |

Ce sont des **liens statistiques**, pas des preuves de causalité (voir les limites).

## Architecture

![Flux de contrôle SSIS](docs/ssis_pipeline.png)

```
Sources ──► BRONZE : Donald_staging ──► SILVER : Donald_silver ──► GOLD : Donald_gold ──► Power BI
(API, CSV,   données brutes             nettoyage, types corrects,   modèle dimensionnel
 JSON, web)                             fuseaux convertis en UTC     et calcul des rendements
```

Un package SSIS (`db_staging.dtsx`) orchestre les trois couches :

| Couche | Rôle |
|---|---|
| **Bronze (staging)** | Données brutes copiées telles quelles depuis les fichiers et les API. Scripts Python de mise à jour, puis classification LLM des posts. |
| **Silver** | Nettoyage, types corrects, tous les fuseaux convertis en UTC. Six flux de données en parallèle. |
| **Gold** | Modèle dimensionnel et calcul des rendements, prêt pour Power BI. |

Les dépendances sont ordonnées : la classification démarre une fois les posts collectés, et les dimensions sont chargées avant les faits.

### Relançable sans doublons

- **Silver :** une recherche (Lookup) ne laisse passer que les lignes sans correspondance.
- **Gold :** un `WHERE NOT EXISTS` dans la requête source n'insère que les lignes absentes.
- **Scripts Python :** ils ne chargent que les lignes nouvelles et se terminent par le code `0` (tout va bien) ou `1` (erreur), que SSIS détecte.

Exemple sur le BTC : 2 496 880 lignes à la première exécution, 0 à la relance.

## Sources de données

| Donnée | Source | Mode d'acquisition |
|---|---|---|
| Posts de Trump | Archive Truth Social de CNN | Fichier JSON, mise à jour par fusion et dédoublonnage |
| Posts de Musk | twitterapi.io | API payante, budget maximum et gestion du crédit |
| Bitcoin (BTCUSDT, 1 min) | Binance (data.binance.vision) | Fichiers mensuels, téléchargés s'ils manquent |
| Or (XAU/USD, 1 min) | Twelve Data | API, par tranches, gestion des quotas |
| Future S&P 500 (ES, 1 min) | Jeu de données acheté | Fichier CSV, non redistribué dans ce dépôt |
| 11 ETF sectoriels du S&P 500 (1 min) | Alpaca | API, incrémental par ETF |
| Pertinence des posts | Claude Haiku (API Anthropic) | Score, catégorie et raison par post |

## Classification des posts par LLM

Chaque post reçoit :

- un **score de pertinence économique de 0 à 100**, selon une échelle en cinq tranches (de « aucun lien avec l'économie » à « lien direct et fort ») ;
- une **courte justification** ;
- une **catégorie** : *pertinent* (60 et plus), *zone grise* ou *non pertinent* (30 et moins).

Pourquoi un LLM plutôt qu'une approche classique : les posts sont du texte libre (liens, ironie, sujets variés). Des mots-clés sont simples mais rigides, un score de sentiment classique n'a pas de contexte, et un modèle supervisé demande des posts déjà notés.

Points techniques :

- traitement **par lots de 10 posts**, avec **4 appels en parallèle** ;
- réponse imposée au format **JSON** (identifiant, score, raison), validée : autant de résultats que de posts, score borné entre 0 et 100 ;
- **nouvelles tentatives** et reprise des posts restés sans résultat ;
- gestion distincte des erreurs fatales (clé invalide, quota épuisé) ;
- **suivi du coût estimé** à partir des jetons consommés ;
- résultats écrits dans la table `tweets_economie_llm`.

## Modèle gold

Modèle dimensionnel en flocon : une étoile autour de `fact_impact`, dont la dimension `dim_tweet` est elle-même reliée à d'autres dimensions.

| Table | Rôle |
|---|---|
| `fact_impact` | une ligne par post, par actif et par fenêtre de temps, avec prix à T, prix de fin et rendement en % |
| `fact_prix_minute` | un prix par minute et par actif (7 005 501 lignes) |
| `fact_temoin` | moments sans post, utilisés comme référence |
| `dim_tweet` | texte, auteur, date, score de pertinence, catégorie, raison donnée par le LLM |
| `dim_actif` | 14 actifs ; les ETF sont rattachés à l'ES (`actif_parent_id`) |
| `dim_auteur`, `dim_date`, `dim_fenetre` | auteurs, calendrier, fenêtres de mesure (5 min, 1 h, 3 h) |

## Qualité des données

- Un prix par minute et par actif, mêmes colonnes pour les 14 actifs, aucun prix invalide.
- Fuseaux horaires : l'or est en heure de New York et l'ES en heure de Chicago ; tout est converti en UTC en silver, et la conversion a été vérifiée sur les pics de volatilité des annonces économiques américaines.
- Aucune perte entre silver et gold (mêmes volumes de lignes de prix).

## Performances mesurées (run complet)

| Étape | Durée |
|---|---|
| Staging | 52 s |
| Silver (6 flux en parallèle, 7 005 501 lignes de prix) | 4 min 38 s |
| Gold, dimensions | 7 s |
| Gold, faits (prix 1 min 12 s, `fact_impact` 432 275 lignes 2 min 14 s) | 3 min 33 s |
| **Total** | **9 min 02 s** |

À la relance sans vider les tables, rien n'est rechargé : 0 ligne insérée, aucun doublon.

## Difficultés rencontrées

| Problème | Cause | Solution |
|---|---|---|
| Erreurs au chargement des posts (texte trop long) | SSIS mémorisait un ancien type de colonne | Colonne en `NVARCHAR(4000)`, métadonnées rafraîchies, destination recréée |
| Calcul de `fact_impact` figé | Plan d'exécution parallèle bloqué (attentes `CXSYNC_PORT`), mémoire limitée | `MAXDOP 1` et calcul actif par actif avec tables temporaires indexées |
| Chargement des posts bloqué | La requête source lisait la table de destination pendant l'insertion en masse | Lecture sans verrou : `WITH (NOLOCK)` |
| Prix décalés de plusieurs heures | Or en heure de New York, ES en heure de Chicago | Conversion de tout en UTC en silver |

## Limites

- **Score LLM relu seulement en partie à la main** : l'erreur du score n'est pas mesurée.
- **Seul le texte des posts est noté** : images, vidéos et reposts ne sont pas analysés.
- **Un seul modèle LLM** : aucune comparaison avec d'autres modèles.
- **Corrélation, pas causalité** : un écart de mouvement après un post ne prouve pas que le post en est la cause, et les écarts ne sont pas testés statistiquement dans les graphiques.
- **Actifs corrélés** : les ETF et l'ES bougent ensemble, ce ne sont pas des preuves indépendantes.
- **Prédiction impossible avec le texte seul** : AUC de 0,56 pour le KNN.

## Pistes d'amélioration

- Analyser les médias et les reposts.
- Comparer le score du LLM avec celui d'autres modèles.
- Relire un échantillon assez grand pour mesurer l'erreur du score.
- Tester le score de pertinence du LLM seul comme prédicteur de l'impact.
- Remplacer le Lookup de la silver par un `NOT EXISTS` dans la requête source, comme en gold, et mesurer le gain de temps.

## Installation et exécution

### Prérequis

- Une instance SQL Server avec trois bases : `Donald_staging`, `Donald_silver`, `Donald_gold`.
- Un pilote ODBC pour SQL Server (ODBC Driver 17).
- Python 3 et les dépendances :

```bash
pip install requests pandas sqlalchemy pyodbc alpaca-py
```

### Variables d'environnement

Aucune clé n'est stockée dans le code : tout passe par des variables d'environnement (voir `config.example`).

| Variable | Usage |
|---|---|
| `TWITTERAPI_KEY` | posts de Musk |
| `TWELVEDATA_KEY` | prix de l'or |
| `ALPACA_KEY`, `ALPACA_SECRET` | ETF sectoriels |
| `ANTHROPIC_API_KEY` | classification des posts par le LLM |
| `TRUMP_ARCHIVE_URL` | adresse de l'archive des posts de Trump |
| `SQL_SERVER`, `SQL_DATABASE` | serveur et base (par défaut `localhost` et `Donald_staging`) |

### Lancement

1. Ouvrir le package SSIS (`ssis/db_staging.dtsx`) dans Visual Studio et adapter les chemins et le serveur à ta machine. Le package lance les scripts de `scripts/` puis charge silver et gold. Un run complet dure environ 9 minutes sur 7 millions de lignes.
2. Ou lancer les scripts un par un vers le staging, par exemple :

```bash
python scripts/Maj_BTC.py
python scripts/Maj_XAUUSD.py
python scripts/Maj_Trump.py
python scripts/LLM_Trump.py
```

Les fichiers de données sont créés dans `data/` (ignoré par Git).

## Contenu du dépôt

```
scripts/      Scripts Python : mises à jour des sources (Maj_*) et classification LLM (LLM_*)
ssis/         Package SSIS (db_staging.dtsx), version nettoyée pour publication
docs/         Capture du flux de contrôle SSIS
config.example
.gitignore
README.md
```

## Auteur

**Sofiane Chadni** : projet de data engineering, octobre 2026. [GitHub](https://github.com/sof1190)
