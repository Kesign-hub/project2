"""Compare deux fichiers de résultats (Python vs SAS) : xlsx, csv ou parquet. Autonome, sans config.

    python comparer_fichiers.py --python edecla.xlsx --sas edecla_sas.xlsx --cle NUM_DOSSIER
    python comparer_fichiers.py --python a.xlsx --sas b.xlsx --onglet Feuil1 --cle SIN,GTIE --rapport ecarts.xlsx
    python comparer_fichiers.py --python a.csv --sas b.parquet            (sans clé : comparaison ligne à ligne
                                                                            indépendante de l'ordre)

Règles de comparaison (pour ne pas signaler de faux écarts SAS / Python) :
- noms de colonnes sans tenir compte des majuscules ;
- texte : blancs de début/fin retirés, vide = manquant (comme en SAS) ;
- nombres : 1 = 1.0, tolérance 1e-9 ; dates : 2025-03-10 = 2025-03-10 00:00:00.
Le rapport Excel éventuel contient des valeurs réelles : ne pas le diffuser.
"""
import argparse
import math
import sys
from datetime import date, datetime
from pathlib import Path

import pandas as pd


def lire(chemin: str, onglet=None) -> pd.DataFrame:
    p = Path(chemin)
    if not p.is_file():
        sys.exit(f"Fichier introuvable : {p}")
    ext = p.suffix.lower()
    if ext in (".xlsx", ".xlsm", ".xls"):
        return pd.read_excel(p, sheet_name=onglet or 0, dtype=object)
    if ext == ".csv":
        with open(p, encoding="utf-8-sig", errors="replace") as f:
            sep = ";" if f.readline().count(";") > 0 else ","
        return pd.read_csv(p, sep=sep, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    if ext == ".parquet":
        return pd.read_parquet(p)
    sys.exit(f"Format non géré : {ext} (xlsx, csv, parquet)")


def norm(v):
    """Valeur -> texte comparable, ou None si manquante."""
    if v is None:
        return None
    if isinstance(v, float):
        if math.isnan(v):
            return None
        if v.is_integer():
            return str(int(v))
        return repr(round(v, 9))
    if isinstance(v, (pd.Timestamp, datetime)):
        if pd.isna(v):
            return None
        return v.strftime("%Y-%m-%d") if (v.hour, v.minute, v.second) == (0, 0, 0) else v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (int,)) and not isinstance(v, bool):
        return str(v)
    s = str(v).strip()
    if s == "":
        return None
    try:                                   # "1.0" dans un csv = 1
        f = float(s.replace(",", "."))
        if not math.isnan(f) and s.replace(",", "").replace(".", "").replace("-", "").isdigit():
            return str(int(f)) if f.is_integer() else repr(round(f, 9))
    except ValueError:
        pass
    return s


def preparer(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).strip().upper() for c in df.columns]
    for c in df.columns:
        df[c] = df[c].map(norm)
    return df


def egaux(a, b):
    if a is None or b is None:
        return a is None and b is None
    if a == b:
        return True
    try:
        return abs(float(a) - float(b)) <= 1e-9
    except ValueError:
        return False


def main():
    ap = argparse.ArgumentParser(description="Compare un résultat Python et un résultat SAS (xlsx/csv/parquet)")
    ap.add_argument("--python", required=True, help="fichier produit par Python")
    ap.add_argument("--sas", required=True, help="fichier produit par SAS")
    ap.add_argument("--onglet", default=None, help="onglet à lire (xlsx), le même des deux côtés")
    ap.add_argument("--onglet-sas", default=None, help="onglet côté SAS s'il a un autre nom")
    ap.add_argument("--cle", default=None, help="colonne(s) clé, séparées par des virgules")
    ap.add_argument("--ignorer", default="", help="colonnes à ignorer, séparées par des virgules")
    ap.add_argument("--exemples", type=int, default=5)
    ap.add_argument("--rapport", default=None, help="fichier xlsx des écarts (valeurs réelles : ne pas diffuser)")
    a = ap.parse_args()

    py = preparer(lire(a.python, a.onglet))
    sa = preparer(lire(a.sas, a.onglet_sas or a.onglet))
    ign = {c.strip().upper() for c in a.ignorer.split(",") if c.strip()}
    ok = True
    print(f"Lignes   : Python {len(py)} / SAS {len(sa)}" + ("" if len(py) == len(sa) else "   <-- ÉCART"))
    ok &= len(py) == len(sa)

    seul_sas = [c for c in sa.columns if c not in py.columns and c not in ign]
    seul_py = [c for c in py.columns if c not in sa.columns and c not in ign]
    if seul_sas:
        ok = False
        print(f"Colonnes absentes côté Python : {', '.join(seul_sas)}")
    if seul_py:
        ok = False
        print(f"Colonnes en trop côté Python  : {', '.join(seul_py)}")
    communes = [c for c in sa.columns if c in py.columns and c not in ign]
    print(f"Colonnes comparées : {len(communes)}")

    ecarts, manquantes = [], []
    if a.cle:
        cle = [c.strip().upper() for c in a.cle.split(",")]
        for c in cle:
            if c not in py.columns or c not in sa.columns:
                sys.exit(f"Clé {c} absente d'un des deux fichiers")
        for nom, d in (("Python", py), ("SAS", sa)):
            n = int(d.duplicated(cle).sum())
            if n:
                print(f"ATTENTION : {n} clés en double côté {nom} : la comparaison par clé n'est pas fiable")
        m = py.merge(sa, on=cle, how="outer", suffixes=("__py", "__sas"), indicator=True)
        for cote, tag in (("SAS", "right_only"), ("Python", "left_only")):
            sel = m[m["_merge"] == tag]
            if len(sel):
                ok = False
                print(f"Clés seulement côté {cote} : {len(sel)}   ex. {sel[cle].head(a.exemples).values.tolist()}")
                manquantes += [{"cote": cote, **dict(zip(cle, r))} for r in sel[cle].values.tolist()]
        both = m[m["_merge"] == "both"]
        for c in communes:
            if c in cle:
                continue
            diff = [not egaux(x, y) for x, y in zip(both[f"{c}__py"], both[f"{c}__sas"])]
            n = sum(diff)
            if n:
                ok = False
                sub = both[diff]
                ex = list(zip(sub[cle].astype(str).agg("|".join, axis=1), sub[f"{c}__py"], sub[f"{c}__sas"]))
                print(f"  {c} : {n} écarts   ex. (clé, python, sas) {ex[:a.exemples]}")
                ecarts += [{"cle": k, "colonne": c, "python": x, "sas": y} for k, x, y in ex]
    else:
        print("Pas de clé : comparaison des lignes complètes, sans tenir compte de l'ordre")
        cle_ligne = lambda d: d[communes].astype(object).where(d[communes].notna(), "∅").astype(str).agg("¦".join, axis=1)
        cp, cs = cle_ligne(py).value_counts(), cle_ligne(sa).value_counts()
        diff_sas = (cs - cp.reindex(cs.index, fill_value=0)).clip(lower=0)
        diff_py = (cp - cs.reindex(cp.index, fill_value=0)).clip(lower=0)
        for nom, d in (("SAS", diff_sas), ("Python", diff_py)):
            n = int(d.sum())
            if n:
                ok = False
                print(f"Lignes seulement côté {nom} : {n}")
                manquantes += [{"cote": nom, "ligne": k, "nb": int(v)} for k, v in d[d > 0].items()]
        if not ok and manquantes:
            print("  (ajoute --cle pour savoir quelles colonnes diffèrent)")

    if a.rapport:
        with pd.ExcelWriter(a.rapport, engine="openpyxl") as w:
            pd.DataFrame([{"python": a.python, "sas": a.sas, "lignes_python": len(py), "lignes_sas": len(sa),
                           "resultat": "IDENTIQUE" if ok else "ECARTS"}]).to_excel(w, sheet_name="Synthese", index=False)
            pd.DataFrame(ecarts or [{"info": "aucun écart de valeur"}]).to_excel(w, sheet_name="Ecarts_valeurs", index=False)
            pd.DataFrame(manquantes or [{"info": "aucune ligne manquante"}]).to_excel(w, sheet_name="Lignes_manquantes", index=False)
        print(f"Rapport : {a.rapport} (contient des valeurs réelles : ne pas diffuser)")
    print("RÉSULTAT :", "IDENTIQUE" if ok else "ÉCARTS À ANALYSER")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
