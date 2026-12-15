import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests
import sqlalchemy
from sqlalchemy import event
from sqlalchemy.types import DateTime


API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip().strip('"').strip("'")

MODEL = "claude-haiku-5-5"
API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"

EFFORT = "low"
MAX_TOKENS = 4096  

SERVEUR = os.environ.get("SQL_SERVER", "localhost")
BASE = os.environ.get("SQL_DATABASE", "Donald_staging")
CONNECTION_STRING = (
    f"mssql+pyodbc://@{SERVEUR}/{BASE}"
    "?driver=ODBC+Driver+17+for+SQL+Server&trusted_connection=yes"
)

INPUT_TABLE = "musk_tweets"
OUTPUT_TABLE = "musk_economie_llm"

TAILLE_LOT = 10       
MAX_PARALLELE = 4     
PAUSE_ENTRE_VAGUES = 0.5


LIMITE_TEST = 0

SEUIL_PERTINENT = 60
SEUIL_NON_PERTINENT = 30


PRIX_ENTREE = 0.10
PRIX_SORTIE = 0.50


PREFILTRE_MOTS_CLES = False
REGEX_MOTS_CLES = re.compile(
    r"tariff|\bfed\b|federal reserve|powell|interest rate|china|trade|inflation|jobs|"
    r"econom|stock|market|dollar|tax|budget|deficit|debt|oil|energy|gas|bitcoin|crypto|"
    r"bank|billion|trillion|price|steel|import|export|deal|invest|compan|\$",
    re.IGNORECASE,
)

REGEX_REPOST_OU_LIEN = re.compile(r"(RT:?\s*)?https?://\S+", re.IGNORECASE)

PROMPT_SYSTEME = """Tu analyses des tweets d'Elon Musk (X) pour un projet de recherche en finance qui mesure l'impact de ses publications sur les marchés (bitcoin, or, S&P 500 et secteurs).
Pour chaque tweet numéroté ci-dessous, évalue sa pertinence ÉCONOMIQUE/MARCHÉS FINANCIERS sur un score de 0 à 100 :
- 0-20 : aucun lien avec l'économie (blague, mème, politique pure, réponse sans contenu, vie perso)
- 21-40 : lien très indirect ou ambigu
- 41-60 : lien possible mais pas clairement établi (zone grise)
- 61-80 : lien économique clair
- 81-100 : lien économique direct et fort, susceptible de faire bouger un marché ou un titre

Thèmes pertinents : Tesla, SpaceX, xAI, X/Twitter et leurs résultats, livraisons, prix ou annonces ; Dogecoin, Bitcoin et cryptomonnaies ; DOGE et dépenses/budget fédéral ; tarifs douaniers et commerce ; Réserve fédérale, taux d'intérêt, inflation, dollar ; bourse et entreprises cotées nommées ; emploi, fiscalité, dette ; énergie, batteries, IA et semi-conducteurs quand le lien avec une entreprise ou un marché est clair.
Les réponses très courtes ("Yes", "Wow", "Exactly") sans contexte économique reçoivent un score bas.

Réponds UNIQUEMENT avec un objet JSON valide, rien d'autre, sous cette forme exacte :
{"resultats": [{"id": 1, "score": 85, "raison": "courte explication"}, {"id": 2, "score": 10, "raison": "..."}]}

Le nombre d'entrées dans "resultats" doit être EXACTEMENT égal au nombre de tweets fournis, dans le même ordre.
Le score doit être un entier entre 0 et 100."""




class ErreurFatale(Exception):
    """Inutile de retenter : clé invalide, modèle introuvable, droits manquants."""


class QuotaEpuise(ErreurFatale):
    """Crédit épuisé ou plafond de dépense atteint."""


class RefusModele(Exception):
    """Le modèle a refusé de répondre à cette requête (stop_reason = refusal)."""


_usage = {"entree": 0, "sortie": 0}
_verrou = threading.Lock()


def cout_estime():
    return _usage["entree"] / 1e6 * PRIX_ENTREE + _usage["sortie"] / 1e6 * PRIX_SORTIE




def construire_prompt_utilisateur(lot_textes):
    lignes = [f"{i+1}. {texte}" for i, texte in enumerate(lot_textes)]
    return "Tweets à analyser :\n\n" + "\n\n".join(lignes)


def extraire_json(texte_reponse):
    match = re.search(r"\{.*\}", texte_reponse or "", re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def score_valide(valeur):
    try:
        s = float(valeur)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(100.0, s))


def lire_retry_after(resp):
    try:
        return float(resp.headers.get("retry-after"))
    except (TypeError, ValueError):
        return None


def appeler_api(lot_textes, max_tentatives=4):
    """Un appel à l'API pour une liste de textes. Retourne la liste BRUTE de
    résultats (possiblement incomplète) ou None si échec non fatal.
    Lève ErreurFatale / QuotaEpuise / RefusModele selon le cas."""
    headers = {
        "x-api-key": API_KEY,
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
 
    payload = {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": PROMPT_SYSTEME,
        "messages": [{"role": "user", "content": construire_prompt_utilisateur(lot_textes)}],
        "output_config": {"effort": EFFORT},
    }

    for tentative in range(1, max_tentatives + 1):
        try:
            resp = requests.post(API_URL, headers=headers, json=payload, timeout=120)
        except requests.RequestException as e:
            print(f"    Erreur réseau ({e.__class__.__name__}), nouvel essai {tentative}/{max_tentatives}...")
            time.sleep(5 * tentative)
            continue

        code = resp.status_code
        texte_err = resp.text.lower()

        if code in (401, 403, 404):
            raise ErreurFatale(f"Erreur {code} : {resp.text[:300]}")

        if code == 400:
            if "credit balance" in texte_err or "billing" in texte_err:
                raise QuotaEpuise(resp.text[:300])
            if "output_config" in payload and ("effort" in texte_err or "output_config" in texte_err):
                print("    Paramètre 'effort' refusé -> nouvel essai sans lui.")
                payload.pop("output_config", None)
                continue
            print(f"    Erreur 400 : {resp.text[:300]}")
            return None

        if code == 429:
            if "usage limit" in texte_err or "spend limit" in texte_err:
                raise QuotaEpuise(resp.text[:300])
            attente = min((lire_retry_after(resp) or 10 * tentative) + 1, 90)
            print(f"    Limite de débit atteinte, attente {attente:.0f}s ({tentative}/{max_tentatives})...")
            time.sleep(attente)
            continue

        if code in (500, 502, 503, 529):
            print(f"    API surchargée (code {code}), nouvel essai {tentative}/{max_tentatives}...")
            time.sleep(5 * tentative)
            continue

        if code != 200:
            print(f"    Erreur API (code {code}) : {resp.text[:300]}")
            return None

        data = resp.json()
        usage = data.get("usage") or {}
        with _verrou:
            _usage["entree"] += usage.get("input_tokens", 0) or 0
            _usage["sortie"] += usage.get("output_tokens", 0) or 0

        if data.get("stop_reason") == "refusal":
            raise RefusModele()

       
        texte = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        resultat = extraire_json(texte)
        brut = resultat.get("resultats") if isinstance(resultat, dict) else None
        if isinstance(brut, list) and brut:
            return brut
        if data.get("stop_reason") == "max_tokens":
            print("    Réponse coupée (max_tokens) -> nouvel essai.")
        else:
            print(f"    Réponse JSON invalide ou vide (tentative {tentative}/{max_tentatives})")

    return None


def classifier_lot(lot_textes, tours=3):
    """Retourne une liste de même longueur que le lot : un dict {'score','raison'}
    par tweet, ou None si le tweet reste sans résultat exploitable.

    - Réponse partielle : on garde les résultats valides, on ne redemande que les manquants.
    - Refus du modèle : on coupe le lot en deux (récursif) jusqu'à isoler le tweet fautif,
      marqué {'score': None, 'raison': 'refus_modele'}."""
    n = len(lot_textes)
    obtenus = [None] * n

    for _ in range(tours):
        manquants = [i for i in range(n) if obtenus[i] is None]
        if not manquants:
            break
        try:
            brut = appeler_api([lot_textes[i] for i in manquants])
        except RefusModele:
            if len(manquants) == 1:
                obtenus[manquants[0]] = {"score": None, "raison": "refus_modele"}
                continue
            milieu = len(manquants) // 2
            for moitie in (manquants[:milieu], manquants[milieu:]):
                sous = classifier_lot([lot_textes[i] for i in moitie], tours)
                for i, r in zip(moitie, sous):
                    obtenus[i] = r
            break
        if not brut:
            break
        for rang, item in enumerate(brut):
            if not isinstance(item, dict):
                continue
            try:
                pos = int(item.get("id")) - 1
            except (TypeError, ValueError):
                pos = None
            if (pos is None or not (0 <= pos < len(manquants))) and len(brut) == len(manquants):
                pos = rang
            if pos is None or not (0 <= pos < len(manquants)):
                continue
            if score_valide(item.get("score")) is None:
                continue
            obtenus[manquants[pos]] = item
    return obtenus




def creer_engine():
    engine = sqlalchemy.create_engine(CONNECTION_STRING, fast_executemany=True)

    @event.listens_for(engine, "before_cursor_execute")
    def _fast(conn, cursor, statement, params, context, executemany):
        if executemany:
            cursor.fast_executemany = True

    return engine


def lire_table(engine, requete, colonnes, taille_paquet=2000):
    """Lecture par petits paquets pour limiter la mémoire demandée à SQL Server."""
    morceaux = list(pd.read_sql(requete, engine, chunksize=taille_paquet))
    if not morceaux:
        return pd.DataFrame(columns=colonnes)
    return pd.concat(morceaux, ignore_index=True)


def categoriser(score, raison):
    if raison in ("media_only", "repost_ou_lien"):
        return "non_evalue"
    if raison == "prefiltre_aucun_mot_cle":
        return "ecarte_prefiltre"
    if raison == "refus_modele":
        return "refuse"
    if pd.isna(score):
        return "echec"
    if score >= SEUIL_PERTINENT:
        return "pertinent"
    if score <= SEUIL_NON_PERTINENT:
        return "non_pertinent"
    return "zone_grise"


def sauvegarder(engine, df_final):
    df = df_final.copy()
    df["categorie"] = [categoriser(s, r) for s, r in zip(df["score_pertinence"], df["raison_llm"])]
    if pd.api.types.is_datetime64_any_dtype(df["date"]) and df["date"].dt.tz is not None:
        df["date"] = df["date"].dt.tz_convert("UTC").dt.tz_localize(None)

    print("\nRépartition :")
    print(df["categorie"].value_counts().to_string())

    with engine.begin() as conn:
        df.to_sql(OUTPUT_TABLE, conn, if_exists="replace", index=False,
                  chunksize=10000, method=None, dtype={"date": DateTime()})
    print(f"[OK] Table '{OUTPUT_TABLE}' écrite dans SQL Server ({len(df)} lignes).")




def main():
    if not API_KEY.startswith("sk-ant-"):
        raise RuntimeError("Clé API absente ou invalide : définis la variable d'environnement ANTHROPIC_API_KEY.")

    print(f"Connexion à SQL Server : serveur='{SERVEUR}', base='{BASE}'...")
    engine = creer_engine()
    with engine.connect():
        print("Connexion réussie.")

    df = lire_table(engine,
                    f"SELECT id, date, CAST(content AS NVARCHAR(4000)) AS content FROM {INPUT_TABLE}",
                    ["id", "date", "content"])
    df["id"] = df["id"].astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    print(f"{len(df)} tweets chargés depuis '{INPUT_TABLE}'.")

  
    cols_base = ["id", "date", "content", "score_pertinence", "raison_llm"]
    anciens = pd.DataFrame(columns=cols_base + ["modele_llm"])
    if sqlalchemy.inspect(engine).has_table(OUTPUT_TABLE):
        sel = (f"SELECT id, date, CAST(content AS NVARCHAR(4000)) AS content, score_pertinence, "
               f"raison_llm, {{extra}}categorie FROM {OUTPUT_TABLE}")
        try:
            ex = lire_table(engine, sel.format(extra="modele_llm, "), cols_base + ["modele_llm", "categorie"])
        except Exception:
            ex = lire_table(engine, sel.format(extra=""), cols_base + ["categorie"])
            ex["modele_llm"] = None
        ex["id"] = ex["id"].astype(str)
        ex["date"] = pd.to_datetime(ex["date"], errors="coerce")
        anciens = ex[ex["categorie"] != "echec"].drop(columns=["categorie"])
        print(f"Reprise : {len(anciens)} résultats valides déjà en base, conservés.")
    else:
        print("Pas de table de résultats existante : on part de zéro.")

    deja_faits = set(anciens["id"])
    reste = df[~df["id"].isin(deja_faits)].copy()
    if reste.empty:
        print("Rien de nouveau à classer : table de résultats inchangée.")
        return

    texte = reste["content"].fillna("").str.strip()
    masque_vide = texte == ""
    masque_repost = texte.apply(lambda t: bool(REGEX_REPOST_OU_LIEN.fullmatch(t))) & ~masque_vide
    masque_prefiltre = pd.Series(False, index=reste.index)
    if PREFILTRE_MOTS_CLES:
        masque_prefiltre = (~masque_vide & ~masque_repost
                            & ~texte.apply(lambda t: bool(REGEX_MOTS_CLES.search(t))))

    masque_a_traiter = ~masque_vide & ~masque_repost & ~masque_prefiltre
    a_traiter = reste[masque_a_traiter].copy()
    print(f"Sans texte : {int(masque_vide.sum())} | reposts/liens seuls : {int(masque_repost.sum())} | "
          f"écartés par préfiltre : {int(masque_prefiltre.sum())} | À ENVOYER AU LLM : {len(a_traiter)}")

    envoyes = a_traiter
    if LIMITE_TEST:
        envoyes = a_traiter.head(LIMITE_TEST)
        print(f"*** MODE TEST : seulement {len(envoyes)} tweets seront classés "
              f"(mets LIMITE_TEST = 0 pour tout traiter) ***")

    nouveaux = []
    for masque, raison in ((masque_vide, "media_only"), (masque_repost, "repost_ou_lien"),
                           (masque_prefiltre, "prefiltre_aucun_mot_cle")):
        for r in reste[masque].itertuples():
            nouveaux.append({"id": r.id, "date": r.date, "content": r.content,
                             "score_pertinence": -1, "raison_llm": raison, "modele_llm": None})

    lots = [envoyes.iloc[i:i + TAILLE_LOT] for i in range(0, len(envoyes), TAILLE_LOT)]
    taille_vague = max(1, MAX_PARALLELE) * 5
    pool = ThreadPoolExecutor(max_workers=max(1, MAX_PARALLELE))
    interrompu = False
    erreur_fatale = False
    t0 = time.time()
    try:
        for debut in range(0, len(lots), taille_vague):
            vague = lots[debut:debut + taille_vague]
            futures = [pool.submit(classifier_lot, lot["content"].tolist()) for lot in vague]
            for lot, fut in zip(vague, futures):
                resultats = fut.result()
                nb_ko = sum(1 for x in resultats if x is None)
                if nb_ko:
                    print(f"  [ATTENTION] {nb_ko}/{len(lot)} tweets sans résultat exploitable "
                          f"-> 'echec' (retentés au prochain lancement).")
                for r, res in zip(lot.itertuples(), resultats):
                    if res is None:
                        nouveaux.append({"id": r.id, "date": r.date, "content": r.content,
                                         "score_pertinence": None, "raison_llm": "echec_classification",
                                         "modele_llm": MODEL})
                    else:
                        nouveaux.append({"id": r.id, "date": r.date, "content": r.content,
                                         "score_pertinence": (-1 if res.get("raison") == "refus_modele"
                                                              else score_valide(res.get("score"))),
                                         "raison_llm": str(res.get("raison", ""))[:500],
                                         "modele_llm": MODEL})
            faits = min(debut + taille_vague, len(lots))
            print(f"Lots {faits}/{len(lots)} | {(time.time() - t0) / 60:.1f} min | "
                  f"coût estimé : {cout_estime():.3f} $")
            time.sleep(PAUSE_ENTRE_VAGUES)

    except QuotaEpuise as e:
        interrompu = True
        print("\n[CREDIT / PLAFOND ATTEINT] Recharge ton crédit ou relève ton plafond dans la console, puis relance.")
        print(f"Détail API : {e}")
    except ErreurFatale as e:
        interrompu = True
        erreur_fatale = True
        print(f"\n[ARRET IMMEDIAT] {e}")
        print("Vérifie API_KEY et MODEL. Les résultats déjà obtenus vont être sauvegardés.")
    except KeyboardInterrupt:
        interrompu = True
        print("\n[INTERRUPTION] Sauvegarde des résultats obtenus jusque-là...")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    
    ids_faits = {n["id"] for n in nouveaux}
    for r in reste[masque_a_traiter].itertuples():
        if r.id not in ids_faits:
            nouveaux.append({"id": r.id, "date": r.date, "content": r.content,
                             "score_pertinence": None, "raison_llm": "non_traite", "modele_llm": None})

    if not nouveaux:
        print("Rien de nouveau à classer : table de résultats inchangée.")
        return

    df_final = pd.concat([anciens, pd.DataFrame(nouveaux)], ignore_index=True)
    df_final["score_pertinence"] = pd.to_numeric(df_final["score_pertinence"], errors="coerce")
    sauvegarder(engine, df_final)
    print(f"\nCoût estimé de cette exécution : {cout_estime():.3f} $ "
          f"({_usage['entree']} tokens en entrée, {_usage['sortie']} en sortie).")

    if interrompu:
        print("Relance le script après correction : seuls les tweets non classés seront retraités.")
    if erreur_fatale:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        print(f"[ECHEC] {e.__class__.__name__}: {e}")
        sys.exit(1)