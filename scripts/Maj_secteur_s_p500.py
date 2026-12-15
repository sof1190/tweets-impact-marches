import os
import shutil
import sys

import pandas as pd


ALPACA_KEY = os.environ.get("ALPACA_KEY", "").strip()
ALPACA_SECRET = os.environ.get("ALPACA_SECRET", "").strip()

SECTEURS = {
    "XLK":  "Technologie",
    "XLF":  "Financieres",
    "XLV":  "Sante",
    "XLI":  "Industrie",
    "XLE":  "Energie",
    "XLY":  "Consommation discretionnaire",
    "XLP":  "Consommation de base",
    "XLB":  "Materiaux",
    "XLU":  "Services publics",
    "XLRE": "Immobilier",
    "XLC":  "Communication",
}

DEBUT_SI_VIDE = "2025-01-20"
DELAI_MINUTES = 20

FICHIER_CSV = "data/secteurs_sp500.csv"
GARDER_BAK = True
CHARGER_EN_BASE = False

SERVEUR = os.environ.get("SQL_SERVER", "localhost")
BASE = os.environ.get("SQL_DATABASE", "Donald_staging")
CONNECTION_STRING = (
    f"mssql+pyodbc://@{SERVEUR}/{BASE}"
    "?driver=ODBC+Driver+17+for+SQL+Server&trusted_connection=yes"
)
TABLE = "secteurs_sp500"

COLONNES = ["datetime", "ticker", "secteur", "open", "high", "low", "close", "volume", "nb_trades"]


def creer_engine():
    import sqlalchemy
    from sqlalchemy import event
    engine = sqlalchemy.create_engine(CONNECTION_STRING, fast_executemany=True)

    @event.listens_for(engine, "before_cursor_execute")
    def _fast(conn, cursor, statement, params, context, executemany):
        if executemany:
            cursor.fast_executemany = True

    return engine


def lire_csv_existant():
    if not (FICHIER_CSV and os.path.exists(FICHIER_CSV)):
        return None
    df = pd.read_csv(FICHIER_CSV, dtype={"datetime": str})
    df["_brut"] = df["datetime"]
    df["datetime"] = pd.to_datetime(df["datetime"], utc=True, errors="coerce").dt.tz_localize(None)
    return df


def dernieres_dates_csv(df):
    if df is None or df.empty:
        return {}
    return df.groupby("ticker")["datetime"].max().to_dict()


def dernieres_dates_base(engine):
    import sqlalchemy
    if engine is None or not sqlalchemy.inspect(engine).has_table(TABLE):
        return {}
    with engine.connect() as conn:
        lignes = conn.execute(sqlalchemy.text(
            f"SELECT [ticker], MAX([datetime]) FROM [{TABLE}] GROUP BY [ticker]")).fetchall()
    return {t: pd.Timestamp(d) for t, d in lignes if d is not None}


def creer_client():
    from alpaca.data.historical import StockHistoricalDataClient
    return StockHistoricalDataClient(ALPACA_KEY, ALPACA_SECRET)


def recuperer_barres(client, ticker, debut, fin):
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    req = StockBarsRequest(symbol_or_symbols=ticker, timeframe=TimeFrame.Minute,
                           start=debut.tz_localize("UTC").to_pydatetime(),
                           end=fin.tz_localize("UTC").to_pydatetime())
    df = client.get_stock_bars(req).df
    if df.empty:
        return pd.DataFrame(columns=COLONNES)
    df = df.reset_index().rename(columns={"timestamp": "datetime", "trade_count": "nb_trades"})
    df["datetime"] = pd.to_datetime(df["datetime"], utc=True).dt.tz_localize(None)
    df["ticker"], df["secteur"] = ticker, SECTEURS[ticker]
    for col in COLONNES:
        if col not in df.columns:
            df[col] = None
    return df[COLONNES]


def ecrire_csv(existant, nouveau):
    os.makedirs(os.path.dirname(FICHIER_CSV) or ".", exist_ok=True)
    avec_fuseau = True
    if existant is not None and not existant.empty:
        avec_fuseau = "+" in str(existant["_brut"].iloc[0])
        base = existant.drop(columns=["_brut"])
    else:
        base = pd.DataFrame(columns=COLONNES)
    if GARDER_BAK and os.path.exists(FICHIER_CSV):
        shutil.copy2(FICHIER_CSV, FICHIER_CSV + ".bak")
    total = pd.concat([base, nouveau], ignore_index=True)
    total = total.drop_duplicates(subset=["datetime", "ticker"]).sort_values(["secteur", "datetime"])
    sortie = total.copy()
    if avec_fuseau:
        sortie["datetime"] = sortie["datetime"].dt.tz_localize("UTC").astype(str)
    tmp = FICHIER_CSV + ".tmp"
    sortie.to_csv(tmp, index=False, encoding="utf-8")
    os.replace(tmp, FICHIER_CSV)
    return len(total)


def ecrire_base(engine, df):
    from sqlalchemy.types import DateTime
    df.to_sql(TABLE, engine, if_exists="append", index=False,
              chunksize=10000, method=None, dtype={"datetime": DateTime()})


def main():
    if not (ALPACA_KEY and ALPACA_SECRET):
        raise RuntimeError("Clés Alpaca absentes : définis les variables d'environnement ALPACA_KEY et ALPACA_SECRET.")

    engine = creer_engine() if CHARGER_EN_BASE else None
    existant = lire_csv_existant() if FICHIER_CSV else None
    d_csv = dernieres_dates_csv(existant)
    d_base = dernieres_dates_base(engine)
    fin = pd.Timestamp.now("UTC").tz_localize(None) - pd.Timedelta(minutes=DELAI_MINUTES)
    client = creer_client()

    nouveaux, echecs = [], []
    for ticker in SECTEURS:
        connues = [d[ticker] for d in (d_csv, d_base) if ticker in d]
        debut = (min(connues) + pd.Timedelta(minutes=1)) if connues else pd.Timestamp(DEBUT_SI_VIDE)
        if debut >= fin:
            print(f"{ticker} : déjà à jour.")
            continue
        try:
            df = recuperer_barres(client, ticker, debut, fin)
        except Exception as e:
            print(f"{ticker} : [ECHEC] {e.__class__.__name__}: {e}")
            echecs.append(ticker)
            continue
        print(f"{ticker} ({SECTEURS[ticker]}) : {len(df)} nouvelles minutes depuis {debut}.")
        if not df.empty:
            nouveaux.append(df)

    if nouveaux:
        df = pd.concat(nouveaux, ignore_index=True).drop_duplicates(subset=["datetime", "ticker"])

        if FICHIER_CSV:
            masque = df.apply(lambda r: r["datetime"] > d_csv.get(r["ticker"], pd.Timestamp.min), axis=1)
            pour_csv = df[masque]
            if pour_csv.empty:
                print("CSV : déjà à jour.")
            else:
                total = ecrire_csv(existant, pour_csv)
                print(f"CSV : {len(pour_csv)} lignes ajoutées ({total} au total)" +
                      (" ; copie .bak conservée." if GARDER_BAK else "."))
        if engine is not None:
            masque = df.apply(lambda r: r["datetime"] > d_base.get(r["ticker"], pd.Timestamp.min), axis=1)
            pour_base = df[masque]
            if pour_base.empty:
                print("Base : déjà à jour.")
            else:
                ecrire_base(engine, pour_base)
                print(f"Base : {len(pour_base)} lignes ajoutées à '{TABLE}'.")
    else:
        print("Aucune nouvelle donnée.")

    if echecs:
        print(f"[ECHEC] ETF en erreur : {echecs}")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        print(f"[ECHEC] {e.__class__.__name__}: {e}")
        sys.exit(1)