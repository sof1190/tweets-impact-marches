import io
import os
import re
import sys
import zipfile

import pandas as pd
import requests



DOSSIER_BTC = "data/btc"
DEBUT = "2022-01"        
FIN = "auto"        

SYMBOL, INTERVAL = "BTCUSDT", "1m"

SERVEUR = os.environ.get("SQL_SERVER", "localhost")
BASE = os.environ.get("SQL_DATABASE", "Donald_staging")
CONNECTION_STRING = (
    f"mssql+pyodbc://@{SERVEUR}/{BASE}"
    "?driver=ODBC+Driver+17+for+SQL+Server&trusted_connection=yes"
)
TABLE = "btc"

COLONNES = [
    "open_time", "open", "high", "low", "close", "volume", "close_time",
    "quote_asset_volume", "nb_trades", "taker_buy_base_volume",
    "taker_buy_quote_volume", "ignore",
]


def creer_engine():
    import sqlalchemy
    from sqlalchemy import event
    engine = sqlalchemy.create_engine(CONNECTION_STRING, fast_executemany=True)

    @event.listens_for(engine, "before_cursor_execute")
    def _fast(conn, cursor, statement, params, context, executemany):
        if executemany:
            cursor.fast_executemany = True

    return engine


def mois_a_traiter():
    debut = pd.Period(DEBUT, freq="M")
    if str(FIN).lower() == "auto":
        fin = pd.Period(pd.Timestamp.now("UTC").tz_localize(None), freq="M") - 1  
    else:
        fin = pd.Period(FIN, freq="M")
    return list(pd.period_range(debut, fin, freq="M"))


def chemin_csv(p):
    return os.path.join(DOSSIER_BTC, f"{SYMBOL}-{INTERVAL}-{p.year}-{p.month:02d}.csv")


def mois_en_base(engine, p):
    """Nombre de lignes déjà présentes en base pour ce mois."""
    import sqlalchemy
    if not sqlalchemy.inspect(engine).has_table(TABLE):
        return 0
    debut = pd.Timestamp(p.year, p.month, 1)
    fin = debut + pd.offsets.MonthBegin(1)
    with engine.connect() as conn:
        return conn.execute(
            sqlalchemy.text(f"SELECT COUNT(*) FROM [{TABLE}] WHERE [datetime] >= :a AND [datetime] < :b"),
            {"a": debut.to_pydatetime(), "b": fin.to_pydatetime()}).scalar()


def telecharger(p):
    """Télécharge et décompresse le mois dans DOSSIER_BTC. Retourne le chemin, ou None si pas publié."""
    nom = f"{SYMBOL}-{INTERVAL}-{p.year}-{p.month:02d}"
    url = f"https://data.binance.vision/data/spot/monthly/klines/{SYMBOL}/{INTERVAL}/{nom}.zip"
    resp = requests.get(url, timeout=180)
    if resp.status_code == 404:
        print(f"  {p} : pas encore publié par Binance, on le prendra la prochaine fois.")
        return None
    resp.raise_for_status()
    os.makedirs(DOSSIER_BTC, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        z.extract(z.namelist()[0], DOSSIER_BTC)
    chemin = chemin_csv(p)
    if not os.path.exists(chemin):
        raise RuntimeError(f"Fichier attendu introuvable après extraction : {chemin}")
    print(f"  {p} : téléchargé -> {chemin}")
    return chemin


def lire_csv(chemin):
    df = pd.read_csv(chemin, header=None, names=COLONNES)
    unite = "us" if df["open_time"].iloc[0] > 10**14 else "ms"     
    df["datetime"] = pd.to_datetime(df["open_time"], unit=unite, utc=True).dt.tz_localize(None)
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df[["datetime", "open", "high", "low", "close", "volume", "nb_trades"]]
    return df.drop_duplicates(subset="datetime").sort_values("datetime")


def ecrire_en_base(engine, df):
    from sqlalchemy.types import DateTime
    df.to_sql(TABLE, engine, if_exists="append", index=False,
              chunksize=10000, method=None, dtype={"datetime": DateTime()})


def main():
    engine = creer_engine()
    mois = mois_a_traiter()
    print(f"{len(mois)} mois à contrôler ({mois[0]} -> {mois[-1]}).")

    telecharges = ajoutes = 0
    for p in mois:
        chemin = chemin_csv(p)
        en_base = mois_en_base(engine, p)
        fichier_ok = os.path.exists(chemin)
        if fichier_ok and en_base:
            continue                                   

        if not fichier_ok:
            chemin = telecharger(p)
            if chemin is None:
                continue
            telecharges += 1
        if not en_base:
            df = lire_csv(chemin)
            ecrire_en_base(engine, df)
            ajoutes += 1
            print(f"  {p} : {len(df)} lignes ajoutées à '{TABLE}'.")

    print(f"\nTerminé : {telecharges} fichier(s) téléchargé(s), {ajoutes} mois ajouté(s) en base.")
    if not (telecharges or ajoutes):
        print("Tout est déjà à jour.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[ECHEC] {e.__class__.__name__}: {e}")
        sys.exit(1)