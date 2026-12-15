import os
import sys
import time

import pandas as pd
import requests

API_KEY = os.environ.get("TWITTERAPI_KEY", "").strip()

USERNAME = "elonmusk"
INCLURE_REPONSES = False         
DEBUT_SI_VIDE = "2022-01-01"     
BUDGET_MAX_USD = 3.0             
PRIX_PAR_TWEET = 0.15 / 1000
PAUSE_ENTRE_PAGES = 1.0


CHARGER_EN_BASE = True
FICHIER_CSV = None

SERVEUR = os.environ.get("SQL_SERVER", "localhost")
BASE = os.environ.get("SQL_DATABASE", "Donald_staging")
CONNECTION_STRING = (
    f"mssql+pyodbc://@{SERVEUR}/{BASE}"
    "?driver=ODBC+Driver+17+for+SQL+Server&trusted_connection=yes"
)
TABLE = "musk_tweets"

COLONNES = ["id", "date", "content", "url", "replies_count", "retweets_count", "favourites_count"]
NB_ANCIENS_POUR_ARRETER = 3      


def creer_engine():
    import sqlalchemy
    from sqlalchemy import event
    engine = sqlalchemy.create_engine(CONNECTION_STRING, fast_executemany=True)

    @event.listens_for(engine, "before_cursor_execute")
    def _fast(conn, cursor, statement, params, context, executemany):
        if executemany:
            cursor.fast_executemany = True

    return engine


def derniere_date(engine):
    """Date du tweet le plus récent déjà connu (naïve, UTC), ou None."""
    import sqlalchemy
    if CHARGER_EN_BASE and sqlalchemy.inspect(engine).has_table(TABLE):
        with engine.connect() as conn:
            valeur = conn.execute(sqlalchemy.text(f"SELECT MAX([date]) FROM [{TABLE}]")).scalar()
        if valeur is not None:
            return pd.Timestamp(valeur)
    if FICHIER_CSV and os.path.exists(FICHIER_CSV):
        d = pd.to_datetime(pd.read_csv(FICHIER_CSV, usecols=["date"])["date"], errors="coerce").max()
        if pd.notna(d):
            return pd.Timestamp(d)
    return None


def ids_deja_en_base(engine, depuis):
    import sqlalchemy
    if not (CHARGER_EN_BASE and sqlalchemy.inspect(engine).has_table(TABLE)):
        return set()
    with engine.connect() as conn:
        lignes = conn.execute(sqlalchemy.text(f"SELECT id FROM [{TABLE}] WHERE [date] >= :d"),
                              {"d": (depuis - pd.Timedelta(days=2)).to_pydatetime()})
        return {str(r[0]) for r in lignes}


def ecrire_en_base(engine, df):
    from sqlalchemy.types import DateTime
    df.to_sql(TABLE, engine, if_exists="append", index=False,
              chunksize=10000, method=None, dtype={"date": DateTime()})


def ecrire_csv(df):
    os.makedirs(os.path.dirname(FICHIER_CSV) or ".", exist_ok=True)
    existe = os.path.exists(FICHIER_CSV)
    df.to_csv(FICHIER_CSV, mode="a" if existe else "w", header=not existe,
              index=False, encoding="utf-8")



class CreditEpuise(Exception):
    """Plus de crédit sur twitterapi.io : on n'ajoute rien de plus, sans faire échouer la tâche."""


MOTS_CREDIT = ("credit", "balance", "insufficient", "payment", "quota", "recharge", "top up")

def recuperer_page(curseur, essais=4):
    params = {"userName": USERNAME, "includeReplies": str(INCLURE_REPONSES).lower()}
    if curseur:
        params["cursor"] = curseur
    for essai in range(1, essais + 1):
        try:
            resp = requests.get("https://api.twitterapi.io/twitter/user/last_tweets",
                                headers={"x-api-key": API_KEY}, params=params, timeout=60)
        except requests.RequestException as e:
            print(f"  Erreur réseau ({e.__class__.__name__}), essai {essai}/{essais}")
            time.sleep(5 * essai)
            continue
        texte = resp.text.lower()
        if resp.status_code == 402 or (resp.status_code in (400, 401, 403, 429)
                                       and any(m in texte for m in MOTS_CREDIT)):
            raise CreditEpuise(f"code {resp.status_code} : {resp.text[:200]}")
        if resp.status_code in (401, 403):
            raise RuntimeError(f"Clé API refusée (code {resp.status_code}) : {resp.text[:200]}")
        if resp.status_code == 429 or resp.status_code >= 500:
            print(f"  API occupée (code {resp.status_code}), essai {essai}/{essais}")
            time.sleep(10 * essai)
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError("API injoignable après plusieurs essais.")


def ligne_tweet(t):
    return {
        "id": str(t.get("id") or t.get("id_str")),
        "date": pd.to_datetime(t.get("createdAt") or t.get("created_at"), errors="coerce", utc=True),
        "content": t.get("text") or t.get("full_text"),
        "url": t.get("url") or f"https://x.com/{USERNAME}/status/{t.get('id', '')}",
        "replies_count": t.get("replyCount") or t.get("reply_count"),
        "retweets_count": t.get("retweetCount") or t.get("retweet_count"),
        "favourites_count": t.get("likeCount") or t.get("favorite_count"),
    }


def recuperer_nouveaux(depuis):
    """Tweets plus récents que 'depuis' (Timestamp naïf UTC). Retourne un DataFrame."""
    limite = depuis.tz_localize("UTC")
    lignes, curseur, pages = [], None, 0
    while True:
        pages += 1
        try:
            data = recuperer_page(curseur)
        except CreditEpuise as e:
            print(f"  [PLUS DE CREDIT] {e}")
            print("  On garde ce qui a déjà été récupéré ; la tâche n'échoue pas.")
            break
        tweets = data.get("tweets", data.get("data", {}).get("tweets", []))
        if not tweets:
            break
        anciens = 0
        for t in tweets:
            l = ligne_tweet(t)
            if pd.notna(l["date"]) and l["date"] < limite:
                anciens += 1
            else:
                lignes.append(l)
        if anciens >= NB_ANCIENS_POUR_ARRETER:
            break
        if pages * 20 * PRIX_PAR_TWEET >= BUDGET_MAX_USD:
            print(f"  Budget de {BUDGET_MAX_USD} $ atteint : arrêt. La prochaine exécution reprendra.")
            break
        curseur = data.get("next_cursor") or data.get("nextCursor")
        if not data.get("has_next_page", bool(curseur)) or not curseur:
            break
        time.sleep(PAUSE_ENTRE_PAGES)
    print(f"  {pages} pages lues (~{pages * 20 * PRIX_PAR_TWEET:.3f} $).")
    if not lignes:
        return pd.DataFrame(columns=COLONNES)
    df = pd.DataFrame(lignes).drop_duplicates(subset="id")
    df["date"] = df["date"].dt.tz_convert("UTC").dt.tz_localize(None)
    return df[COLONNES].sort_values("date")



def main():
    if not API_KEY:
        raise RuntimeError("Clé API absente : définis TWITTERAPI_KEY (variable d'environnement).")

    engine = creer_engine() if CHARGER_EN_BASE else None
    dernier = derniere_date(engine)
    depuis = dernier if dernier is not None else pd.Timestamp(DEBUT_SI_VIDE)
    print(f"Dernier tweet connu : {dernier} -> on cherche les tweets plus récents que {depuis}.")

    df = recuperer_nouveaux(depuis)
    if df.empty:
        print("Aucun nouveau tweet.")
        return

    if engine is not None:
        connus = ids_deja_en_base(engine, depuis)
        df_base = df[~df["id"].isin(connus)]
    else:
        df_base = df

    print(f"{len(df)} tweets récupérés ({df['date'].min()} -> {df['date'].max()}).")
    if engine is not None:
        if df_base.empty:
            print("Base : déjà à jour.")
        else:
            ecrire_en_base(engine, df_base)
            print(f"Base : {len(df_base)} tweets ajoutés à '{TABLE}'.")
    if FICHIER_CSV:
        df_csv = df
        if os.path.exists(FICHIER_CSV):
            connus_csv = set(pd.read_csv(FICHIER_CSV, usecols=["id"], dtype=str)["id"])
            df_csv = df[~df["id"].isin(connus_csv)]
        if df_csv.empty:
            print("CSV : déjà à jour.")
        else:
            ecrire_csv(df_csv)
            print(f"CSV : {len(df_csv)} tweets ajoutés à {FICHIER_CSV}.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[ECHEC] {e.__class__.__name__}: {e}")
        sys.exit(1)