import json
import os
import shutil
import sys

import pandas as pd
import requests


ARCHIVE_URL = os.environ.get("TRUMP_ARCHIVE_URL", "")
FICHIER_JSON = "data/tweet_donald.json"

CHARGER_EN_BASE = False
SERVEUR = os.environ.get("SQL_SERVER", "localhost")
BASE = os.environ.get("SQL_DATABASE", "Donald_staging")
CONNECTION_STRING = (
    f"mssql+pyodbc://@{SERVEUR}/{BASE}"
    "?driver=ODBC+Driver+17+for+SQL+Server&trusted_connection=yes"
)
TABLE = "tweets_complet"

COLONNES_BASE = ["id", "date", "content", "url", "media",
                 "replies_count", "reblogs_count", "favourites_count"]


def telecharger_archive():
    if not ARCHIVE_URL:
        raise RuntimeError("URL de l'archive absente : définis la variable d'environnement TRUMP_ARCHIVE_URL.")
    print(f"Téléchargement de l'archive : {ARCHIVE_URL}")
    resp = requests.get(ARCHIVE_URL, timeout=300)
    resp.raise_for_status()
    posts = resp.json()
    print(f"  {len(posts)} posts dans l'archive.")
    return posts


def lire_fichier_local(chemin):
    if not os.path.exists(chemin):
        print(f"Fichier local introuvable ({chemin}) : il sera créé.")
        return []
    with open(chemin, "r", encoding="utf-8") as f:
        posts = json.load(f)
    print(f"  {len(posts)} posts dans ton fichier local.")
    return posts


def fusionner(local, archive):
    """Retourne (liste complète triée, liste des nouveaux posts)."""
    ids_locaux = {str(p.get("id")) for p in local}
    nouveaux = [p for p in archive if str(p.get("id")) not in ids_locaux]
    complet = sorted(local + nouveaux, key=lambda p: str(p.get("created_at", "")))
    return complet, nouveaux


def ecrire_json(chemin, posts):
    os.makedirs(os.path.dirname(chemin) or ".", exist_ok=True)
    if os.path.exists(chemin):
        shutil.copy2(chemin, chemin + ".bak")          
    tmp = chemin + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(posts, f, ensure_ascii=False)
    os.replace(tmp, chemin)                            


def vers_dataframe(posts):
    df = pd.DataFrame(posts)
    df["id"] = df["id"].astype(str)
    df["date"] = pd.to_datetime(df["created_at"], errors="coerce", utc=True).dt.tz_localize(None)
    df["media"] = df["media"].apply(lambda m: ", ".join(m) if isinstance(m, list) else "")
    return df[COLONNES_BASE]


def charger_en_base(posts):
    import sqlalchemy
    from sqlalchemy import event
    from sqlalchemy.types import DateTime

    engine = sqlalchemy.create_engine(CONNECTION_STRING, fast_executemany=True)

    @event.listens_for(engine, "before_cursor_execute")
    def _fast(conn, cursor, statement, params, context, executemany):
        if executemany:
            cursor.fast_executemany = True

    df = vers_dataframe(posts)
    if sqlalchemy.inspect(engine).has_table(TABLE):
        with engine.connect() as conn:
            ids_base = {str(r[0]) for r in conn.execute(sqlalchemy.text(f"SELECT id FROM [{TABLE}]"))}
        df = df[~df["id"].isin(ids_base)]
    if df.empty:
        print("Staging : déjà à jour.")
        return
    df.to_sql(TABLE, engine, if_exists="append", index=False,
              chunksize=10000, method=None, dtype={"date": DateTime()})
    print(f"Staging : {len(df)} posts ajoutés à '{TABLE}'.")


def main():
    archive = telecharger_archive()
    local = lire_fichier_local(FICHIER_JSON)
    complet, nouveaux = fusionner(local, archive)

    if not nouveaux:
        print("Aucun nouveau post : fichier local inchangé.")
    else:
        dates = pd.to_datetime([p.get("created_at") for p in nouveaux], errors="coerce", utc=True)
        print(f"{len(nouveaux)} nouveaux posts ({dates.min()} -> {dates.max()}).")
        ecrire_json(FICHIER_JSON, complet)
        print(f"Fichier mis à jour : {FICHIER_JSON} ({len(complet)} posts).")

    if CHARGER_EN_BASE:
        charger_en_base(complet)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[ECHEC] {e.__class__.__name__}: {e}")
        sys.exit(1)