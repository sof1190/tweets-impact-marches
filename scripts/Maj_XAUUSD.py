import os
import shutil
import sys
import time

import pandas as pd
import requests



API_KEY = os.environ.get("TWELVEDATA_KEY", "").strip()

SYMBOL = "XAU/USD"
INTERVAL = "1min"

FUSEAU_API = "UTC"

DEBUT_SI_VIDE = "2025-01-20"     
JOURS_PAR_TRANCHE = 3            
PAUSE_SECONDES = 8               

FICHIER_CSV = "data/xauusd.csv"    
GARDER_BAK = True                                              
CHARGER_EN_BASE = False

SERVEUR = os.environ.get("SQL_SERVER", "localhost")
BASE = os.environ.get("SQL_DATABASE", "Donald_staging")
CONNECTION_STRING = (
    f"mssql+pyodbc://@{SERVEUR}/{BASE}"
    "?driver=ODBC+Driver+17+for+SQL+Server&trusted_connection=yes"
)
TABLE = "xauusd"


def creer_engine():
    import sqlalchemy
    from sqlalchemy import event
    engine = sqlalchemy.create_engine(CONNECTION_STRING, fast_executemany=True)

    @event.listens_for(engine, "before_cursor_execute")
    def _fast(conn, cursor, statement, params, context, executemany):
        if executemany:
            cursor.fast_executemany = True

    return engine


def derniere_date_csv():
    if not (FICHIER_CSV and os.path.exists(FICHIER_CSV)):
        return None
    d = pd.to_datetime(pd.read_csv(FICHIER_CSV, usecols=["datetime"])["datetime"], errors="coerce").max()
    return None if pd.isna(d) else pd.Timestamp(d)


def derniere_date_base(engine):
    import sqlalchemy
    if engine is None or not sqlalchemy.inspect(engine).has_table(TABLE):
        return None
    with engine.connect() as conn:
        d = conn.execute(sqlalchemy.text(f"SELECT MAX([datetime]) FROM [{TABLE}]")).scalar()
    return None if d is None else pd.Timestamp(d)


class QuotaEpuise(Exception):
    pass


def recuperer_tranche(debut, fin, essais=3):
    params = {
        "symbol": SYMBOL, "interval": INTERVAL, "apikey": API_KEY,
        "start_date": debut.strftime("%Y-%m-%d %H:%M:%S"),
        "end_date": fin.strftime("%Y-%m-%d %H:%M:%S"),
        "format": "JSON", "timezone": FUSEAU_API, "order": "ASC",
    }
    for essai in range(1, essais + 1):
        try:
            resp = requests.get("https://api.twelvedata.com/time_series", params=params, timeout=60)
        except requests.RequestException as e:
            print(f"  Erreur réseau ({e.__class__.__name__}), essai {essai}/{essais}")
            time.sleep(10 * essai)
            continue
        data = resp.json()
        if "values" in data:
            return pd.DataFrame(data["values"])
        code = data.get("code")
        message = str(data.get("message", data))
        if code == 429:
            texte = message.lower()
            if "for the day" in texte or "daily" in texte:
                raise QuotaEpuise(message)
            print(f"  Limite de débit atteinte, attente 60 s (essai {essai}/{essais})")
            time.sleep(60)
            continue
        if code in (401, 403):
            raise RuntimeError(f"Clé Twelve Data refusée (code {code}) : {message}")
   
        print(f"  Pas de données ({debut:%Y-%m-%d} -> {fin:%Y-%m-%d}) : {message[:120]}")
        return pd.DataFrame()
    raise RuntimeError("Twelve Data injoignable après plusieurs essais.")


def ecrire_csv(df):
    os.makedirs(os.path.dirname(FICHIER_CSV) or ".", exist_ok=True)
    if os.path.exists(FICHIER_CSV):
        ancien = pd.read_csv(FICHIER_CSV)
        ancien["datetime"] = pd.to_datetime(ancien["datetime"], errors="coerce")
        if GARDER_BAK:
            shutil.copy2(FICHIER_CSV, FICHIER_CSV + ".bak")
        total = pd.concat([ancien, df], ignore_index=True)
    else:
        total = df
    total = total.drop_duplicates(subset="datetime").sort_values("datetime")
    tmp = FICHIER_CSV + ".tmp"
    total.to_csv(tmp, index=False, encoding="utf-8")
    os.replace(tmp, FICHIER_CSV)
    return len(total)


def ecrire_base(engine, df):
    from sqlalchemy.types import DateTime
    df.to_sql(TABLE, engine, if_exists="append", index=False,
              chunksize=10000, method=None, dtype={"datetime": DateTime()})



def main():
    if not API_KEY:
        raise RuntimeError("Clé Twelve Data absente : définis TWELVEDATA_KEY (variable d'environnement).")

    engine = creer_engine() if CHARGER_EN_BASE else None
    d_csv = derniere_date_csv() if FICHIER_CSV else None
    d_base = derniere_date_base(engine)
    connues = [d for d in (d_csv, d_base) if d is not None]
    depart = (min(connues) + pd.Timedelta(minutes=1)) if connues else pd.Timestamp(DEBUT_SI_VIDE)
    fin = pd.Timestamp.now("UTC").tz_localize(None)
    print(f"Dernière minute connue : CSV={d_csv} | base={d_base}")
    print(f"Récupération de {depart} à {fin} (fuseau demandé : {FUSEAU_API}).")
    if depart >= fin:
        print("Déjà à jour.")
        return

    morceaux, courant, quota = [], depart, False
    while courant < fin:
        suivant = min(courant + pd.Timedelta(days=JOURS_PAR_TRANCHE), fin)
        try:
            df = recuperer_tranche(courant, suivant)
        except QuotaEpuise as e:
            print(f"  [QUOTA DU JOUR EPUISE] {e}")
            print("  On garde ce qui est récupéré ; la prochaine exécution reprendra ici.")
            quota = True
            break
        if not df.empty:
            morceaux.append(df)
            print(f"  {courant:%Y-%m-%d} -> {suivant:%Y-%m-%d} : {len(df)} points")
        courant = suivant
        time.sleep(PAUSE_SECONDES)

    if not morceaux:
        print("Aucune nouvelle donnée." + (" (quota épuisé)" if quota else ""))
        return

    df = pd.concat(morceaux, ignore_index=True)
    df["datetime"] = pd.to_datetime(df["datetime"])
    for col in [c for c in ["open", "high", "low", "close", "volume"] if c in df.columns]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.drop_duplicates(subset="datetime").sort_values("datetime")
    print(f"{len(df)} nouvelles minutes ({df['datetime'].min()} -> {df['datetime'].max()}).")

    if FICHIER_CSV:
        nouveau_csv = df if d_csv is None else df[df["datetime"] > d_csv]
        if nouveau_csv.empty:
            print("CSV : déjà à jour.")
        else:
            total = ecrire_csv(nouveau_csv)
            print(f"CSV : {len(nouveau_csv)} lignes ajoutées ({total} au total)" +
                  (" ; copie .bak conservée." if GARDER_BAK else "."))
    if engine is not None:
        nouveau_base = df if d_base is None else df[df["datetime"] > d_base]
        if nouveau_base.empty:
            print("Base : déjà à jour.")
        else:
            ecrire_base(engine, nouveau_base)
            print(f"Base : {len(nouveau_base)} lignes ajoutées à '{TABLE}'.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[ECHEC] {e.__class__.__name__}: {e}")
        sys.exit(1)