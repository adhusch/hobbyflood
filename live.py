"""Live-Vorhersage für Prüm, Enz und Nims mit Wettervorhersage (ICON-D2 und ICON-D2-EPS) und Kette über alle acht Pegel.

  python live.py                 Daten holen (Internet) und Seite bauen: gui/live.html
  python live.py fetch           nur holen, nach data/live/raw_<Zeit>/
  python live.py build [ordner]  nur bauen, aus dem jüngsten (oder angegebenen) Rohdatenordner, ohne Internet

Quellen (alle frei zugänglich; Abrufe sparsam halten, Nutzungsbedingungen der Anbieter beachten):
  Pegel        hochwasser.rlp.de/api/v1/measurement-site/<nummer>: die letzten 5 Tage W und Q in 15 min, für Prümzurlay und
               Alsdorf-Oberecken auch die amtliche Vorhersage der HVZ (p10 bis p90), hier nur zum Vergleich gezeigt.
  Regen        DWD Open Data: Stundenwerte RR der Stationen (recent, bis gestern) und 10-Minuten-Werte (now, heute).
  Vorhersage   Open-Meteo: DWD ICON-D2 (2 km, 15 min, 48 h, alle 3 h) und ICON-D2-EPS (20 Läufe, stündlich, 48 h) an den Stationsorten.

Rechnung:
  - Gebietsregen wie bei der Anpassung (Stationsgewichte je Gebiet, je Stunde auf die vorhandenen Stationen renormiert). ICON wird an denselben
    Stationsorten gelesen und mit dem Faktor Station / ICON je Station (verif_rain.py, 2024-2026) angeglichen, dann genauso gewichtet.
    Stunden zwischen der letzten Stationsmeldung und jetzt: ICON-D2 der jüngsten Läufe.
  - Kette (chain_fc, Modellsatz aus allen Ereignissen 2004-2022, Variante kette_vorhersage: Regen nach jetzt aus der Vorhersage, Umschalten
    Winter / Starkregen; die Scheitel-Regel gilt nur noch in der Vergleichsrechnung ohne Regenvorhersage) für den ICON-D2-Hauptlauf und jeden der 20 Ensemble-Läufe.
  - Unsicherheit: Mischung aus den 21 Läufen (gleich gewichtet) und dem Restfehler des Abflussmodells bei bekanntem Regen (uncert.py,
    Variante kette_vorhersage mit gemessenem Regen, Klasse aus Zustand und Abflussstufe je Lauf). Band = Quantile der Mischung; Überschreitung
    = Mittel über die Läufe der Wahrscheinlichkeit, die Schwelle bis dahin zu erreichen; Höchststand in 48 h aus gewichteten Pfaden.
  Zum Vergleich wird die Kette ohne Regenvorhersage (Regen nach jetzt = 0, wie bisher) mitgerechnet.
Zeiten: intern MEZ ohne Sommerzeit (wie die LfU-Daten der Anpassung), Anzeige MEZ.
"""
from __future__ import annotations

import argparse
import hashlib
import base64
import io
import json
import math
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

import chain_fc as C  # noqa: E402
import rain as RN  # noqa: E402
import rain_fit as RF2  # noqa: E402
import rain_thr as RTH  # noqa: E402
import rating as RT  # noqa: E402
import uncert as UN  # noqa: E402

DT = C.DT
NUM = {"P2": "26280050", "EC": "26280300", "WI": "26280402", "PZ": "26280504", "SI": "26280650", "GI": "26280708", "SE": "26280800", "AL": "26280854"}
MEZ = pd.Timedelta(hours=1)
HISTORY_D = 40                                                   # Regen-Vorlauf für den Vorregenindex (7 Tage Zeitkonstante, gültig ab 7 Tagen)
UA = "pruem-hochwasser-live/1.0 (privat, Forschung)"


# ------------------------------------------------------------------ Abruf
def _get(url: str, tries: int = 3, timeout: float = 60) -> bytes:
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:                                    # noqa: BLE001
            if k == tries - 1:
                raise RuntimeError(f"Abruf fehlgeschlagen: {url}: {e}") from e
            time.sleep(3 * (k + 1))
    raise RuntimeError(url)


def station_table() -> pd.DataFrame:
    return pd.read_csv(HERE / "data" / "dwd_rr" / "stationen.csv", dtype={"id": str})


def icon_urls(st: pd.DataFrame) -> dict[str, str]:
    lat, lon = ",".join(f"{x:.4f}" for x in st.lat), ",".join(f"{x:.4f}" for x in st.lon)
    return {
        "icon_d2": f"https://api.open-meteo.com/v1/dwd-icon?latitude={lat}&longitude={lon}&minutely_15=precipitation&hourly=precipitation"
                   f"&models=icon_d2&past_days=3&forecast_days=3&timezone=GMT",
        "icon_d2_eps": f"https://ensemble-api.open-meteo.com/v1/ensemble?latitude={lat}&longitude={lon}&hourly=precipitation&models=icon_d2_eps"
                       f"&past_days=1&forecast_days=3&timezone=GMT",
        # Ausblick 7 Tage: nach dem Ende von ICON-D2 (48 h) ICON-EU (7 km, bis 120 h), danach ICON global (13 km, bis 180 h)
        "icon_eu": f"https://api.open-meteo.com/v1/dwd-icon?latitude={lat}&longitude={lon}&hourly=precipitation&models=icon_eu"
                   f"&past_days=1&forecast_days=8&timezone=GMT",
        "icon_global": f"https://api.open-meteo.com/v1/dwd-icon?latitude={lat}&longitude={lon}&hourly=precipitation&models=icon_global"
                       f"&past_days=1&forecast_days=8&timezone=GMT",
        "meta_d2": "https://api.open-meteo.com/data/dwd_icon_d2/static/meta.json",
        "meta_d2_eps": "https://ensemble-api.open-meteo.com/data/dwd_icon_d2_eps/static/meta.json",
    }


# Kommunale Messstellen im Einzugsgebiet (hochwasser.rlp.de, Typ "municipal"): nur Wasserstand, ungeprüfte Rohdaten der Betreiber, ohne Archiv.
# Reihenfolge flussabwärts; lage = Einordnung zu den Landespegeln. Dazu der Seestand des Stausees Bitburg (Landesmessstelle).
KOMMUNAL = [
    ("1034232010", "Hermespand", "Prüm", "oberhalb Prüm 2"), ("1034232020", "Niederprüm", "Prüm", "unterhalb Prüm 2"),
    ("1034232030", "Niedermehlen", "Mehlenbach", "Nebenbach, mündet unterhalb Prüm 2"), ("1034232040", "Pittenbach", "Prüm", "zwischen Prüm 2 und Echtershausen"),
    ("1034232050", "Habscheid", "Alfbach", "Nebenbach, mündet bei Pronsfeld"), ("1034232060", "Kinzenburg", "Prüm", "zwischen Prüm 2 und Echtershausen"),
    ("1034232070", "Mauel", "Prüm", "zwischen Prüm 2 und Echtershausen"), ("1034232080", "Merkeshausen", "Prüm", "kurz oberhalb Echtershausen"),
    ("1034232090", "Brecht", "Prüm", "unterhalb Wiersdorf"), ("1034232100", "Bettingen", "Prüm", "zwischen Wiersdorf und Prümzurlay"),
    ("1034232110", "Holsthum Prüm", "Prüm", "rund 100 m oberhalb der Enzmündung; bei hoher Enz Rückstau möglich"),
    ("1034232120", "Neurath / Arzfeld", "Enz", "Oberlauf, oberhalb Sinspelt"), ("1034232130", "Neuerburg", "Enz", "oberhalb Sinspelt"),
    ("1034232140", "Sinspelt Gemeindehaus", "Enz", "bei Sinspelt"), ("1034232150", "Enzen", "Enz", "unterhalb Sinspelt"),
    ("1034232160", "Holsthum Schloss", "Enz", "wenige Meter vor der Mündung; bei Hochwasser im Rückstau der Prüm, zeigt dann den Prümstand"),
    ("1034232240", "Rommersheim", "Nims", "oberhalb Giesdorf"), ("1034232250", "Nimsreuland", "Nims", "zwischen Giesdorf und Seffern"),
    ("1034232260", "Rittersdorf", "Nims", "zwischen Seffern und Alsdorf-Oberecken"), ("1034232270", "Dockendorf", "Nims", "oberhalb Alsdorf-Oberecken"),
]
STAUSEE = "26280366"
NB_KM = 30.0                                                     # Versatz der Nachbarschaftsläufe
_D = 0.7071
NB_DIRS = {"N": (0, 1), "NO": (_D, _D), "O": (1, 0), "SO": (_D, -_D), "S": (0, -1), "SW": (-_D, -_D), "W": (-1, 0), "NW": (-_D, _D)}   # (Ost, Nord)
HOLD_H = 12                                                      # Haltezeit einer Vorwarnung oder Warnung in Stunden
RUC_MAX_AGE_H = 4.0                                              # älterer ICON-D2-RUC-Lauf wird nicht verwendet (Open-Meteo lieferte am 19.11.2026 9 h lang keinen neuen)
RUC_MAX_H = 30.0                                                 # längste glaubhafte Reichweite von ICON-D2-RUC ab jetzt (Läufe bis 27 h)
RUC_MODELS = ("dwd_icon_d2_ruc", "icon_d2_ruc", "dwd_icon_d2_ruc_native")
# Ensemble für das Band im 7-Tage-Ausblick (ICON-EU-EPS bis 5 Tage, danach ICON-EPS global, je 40 Läufe); Kennung bei Open-Meteo nicht eindeutig
EPS7_MODELS = ("icon_seamless_eps", "dwd_icon_seamless_eps", "icon_seamless", "icon_global_eps", "dwd_icon_eps")


KOM_BUDGET_S = 90                                                 # höchstens so lange für alle kommunalen Messstellen zusammen


def fetch_kommunal() -> dict:
    """Kommunale Messstellen und Stausee: rein zusätzlich. Jeder Fehler (Netz, Zeitüberschreitung, kaputtes JSON) lässt nur die
    betroffene Messstelle weg; nach KOM_BUDGET_S Sekunden wird abgebrochen, damit der Vorhersagelauf nie wartet."""
    kom, t_start = {}, time.monotonic()
    try:
        for n in [x[0] for x in KOMMUNAL] + [STAUSEE]:
            if time.monotonic() - t_start > KOM_BUDGET_S:
                print("   kommunale Messstellen: Zeitbudget aufgebraucht, Rest übersprungen")
                break
            try:
                kom[n] = json.loads(_get(f"https://www.hochwasser.rlp.de/api/v1/measurement-site/{n}", tries=1, timeout=10))
            except Exception as e:                                # noqa: BLE001
                print(f"   kommunal {n} fehlt: {e}")
    except Exception as e:                                        # noqa: BLE001
        print("   kommunale Messstellen übersprungen:", e)
    print(f"   kommunale Messstellen und Stausee: {len(kom)} von {len(KOMMUNAL) + 1}")
    return kom


def fetch() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%MZ")
    out = HERE / "data" / "live" / f"raw_{stamp}"
    (out / "dwd").mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    hvz = dict(abgerufen_utc=now, quelle="https://www.hochwasser.rlp.de/api/v1/measurement-site/<nummer>", pegel={})
    for k, n in NUM.items():
        hvz["pegel"][n] = json.loads(_get(f"https://www.hochwasser.rlp.de/api/v1/measurement-site/{n}"))
    (out / "hvz.json").write_text(json.dumps(hvz), encoding="utf-8")         # Landespegel sichern, bevor Zusatzdaten kommen
    hvz["kommunal"] = fetch_kommunal()
    try:                                                          # Bodenfeuchte (DWD, täglich): nur wenn der Vortag fehlt, wenige MB
        import bodenfeuchte_live as BFL
        print("   Bodenfeuchte:", BFL.update())
    except Exception as e:                                        # noqa: BLE001
        print("   Bodenfeuchte übersprungen:", repr(e)[:150])
    try:                                                          # Temperatur und Schneehöhe für die Schneedecke (schnee_live.py)
        import schnee_live as SL
        print("   " + SL.fetch(out))
    except Exception as e:                                        # noqa: BLE001
        print("   Schnee-Abruf übersprungen:", repr(e)[:150])
    try:                                                          # Radarregen (DWD RADOLAN RW): fehlende volle Stunden, Ausschnitt in den Rohabruf
        import radar_live as RDL
        print("   " + RDL.fetch(out, HERE / "data" / "live" / "radar_stand.json"))
    except Exception as e:                                        # noqa: BLE001
        print("   Radar übersprungen:", repr(e)[:150])
    try:                                                          # Stand der Bodenfeuchte in den Rohabruf (letzte 30 Tage), fürs Archiv
        if SM_LIVE_FILE.exists():
            lines = SM_LIVE_FILE.read_text(encoding="utf-8").splitlines()
            (out / "bodenfeuchte.csv").write_text("\n".join(lines[:1] + lines[1:][-30:]) + "\n", encoding="utf-8")
    except OSError as e:
        print("   Bodenfeuchte nicht in den Rohabruf geschrieben:", repr(e)[:150])
    (out / "hvz.json").write_text(json.dumps(hvz), encoding="utf-8")
    st = station_table()
    base = "https://opendata.dwd.de/climate_environment/CDC/observations_germany/climate/"
    alt = pd.to_datetime(st.bis.astype(str), format="%Y%m%d") < pd.Timestamp.now() - pd.Timedelta(days=365)
    for sid in st.id[~alt]:                                       # seit über einem Jahr eingestellte Stationen (Bitburg, 2018) nicht abfragen
        for rel in (f"hourly/precipitation/recent/stundenwerte_RR_{sid}_akt.zip", f"10_minutes/precipitation/now/10minutenwerte_nieder_{sid}_now.zip"):
            try:
                (out / "dwd" / rel.split("/")[-1]).write_bytes(_get(base + rel))
            except RuntimeError as e:                             # Datei fehlt (Station ausgefallen): überspringen
                print("  ", e)
    data = {}
    for k, u in icon_urls(st).items():
        try:
            data[k] = json.loads(_get(u))
        except RuntimeError as e:
            if k not in ("icon_eu", "icon_global"):               # ohne ICON-EU / global entfällt nur der Ausblick
                raise
            print("  ", e)
    # ICON-D2-RUC (stündlich neu, kurze Reichweite): Kennung bei Open-Meteo nicht dokumentiert, daher mehrere Möglichkeiten; fehlt es, entfällt nur die Linie
    lat, lon = ",".join(f"{v:.4f}" for v in st.lat), ",".join(f"{v:.4f}" for v in st.lon)
    for mid, ep in [(m, e) for m in RUC_MODELS for e in ("forecast", "dwd-icon")]:
        try:
            j = json.loads(_get(f"https://api.open-meteo.com/v1/{ep}?latitude={lat}&longitude={lon}&hourly=precipitation&models={mid}"
                                f"&past_days=0&forecast_days=2&timezone=GMT"))
        except RuntimeError:
            continue
        if isinstance(j, list) and len(j) == len(st) and any(v is not None for v in j[0].get("hourly", {}).get("precipitation", [])):
            data["icon_ruc"], data["icon_ruc_modell"] = j, f"{mid} ({ep})"
            for mm in dict.fromkeys([mid, mid if mid.startswith("dwd_") else "dwd_" + mid]):   # Startzeit des Laufs, falls Open-Meteo sie nennt
                try:
                    data["meta_ruc"] = json.loads(_get(f"https://api.open-meteo.com/data/{mm}/static/meta.json", tries=1, timeout=15))
                    break
                except Exception:                                  # noqa: BLE001
                    pass
            break
    print("   ICON-RUC:", data.get("icon_ruc_modell", "nicht verfügbar"))
    _log_runs(data)
    # Ensemble über 7 Tage (nur für das Band im Ausblick); fehlt es, bleibt der Ausblick eine einzelne Linie
    for mid in EPS7_MODELS:
        try:
            j = json.loads(_get(f"https://ensemble-api.open-meteo.com/v1/ensemble?latitude={lat}&longitude={lon}&hourly=precipitation&models={mid}"
                                f"&past_days=1&forecast_days=8&timezone=GMT", tries=2))
        except Exception:                                          # noqa: BLE001
            continue
        if isinstance(j, list) and len(j) == len(st) and sum(k.startswith("precipitation_member") for k in j[0].get("hourly", {})) >= 10:
            data["icon_eps7"], data["icon_eps7_modell"] = j, mid
            try:                                                  # Temperatur derselben Läufe für die Schneerechnung im Ausblick
                import schnee_live as SL
                print("   " + SL.fetch_eps7(out, mid))
            except Exception as e:                                # noqa: BLE001
                print("   Temperatur 7 Tage übersprungen:", repr(e)[:150])
            break
    print("   ICON-Ensemble 7 Tage:", data.get("icon_eps7_modell", "nicht verfügbar"))
    # Nachbarschaft: ICON-D2 an um NB_KM versetzten Punkten (Gewitterzellen liegen in der Vorhersage oft richtig, aber um einige zehn km versetzt);
    # fehlt ein Abruf, entfällt nur diese Richtung
    nb = {}
    for name, (dx, dy) in NB_DIRS.items():
        la = ",".join(f"{v + dy * NB_KM / 111.2:.4f}" for v in st.lat)
        lo = ",".join(f"{v + dx * NB_KM / (111.2 * np.cos(np.radians(la0))):.4f}" for v, la0 in zip(st.lon, st.lat))
        try:
            j = json.loads(_get(f"https://api.open-meteo.com/v1/dwd-icon?latitude={la}&longitude={lo}&hourly=precipitation&models=icon_d2"
                                f"&past_days=0&forecast_days=3&timezone=GMT", tries=2))
        except RuntimeError as e:
            print("  ", e)
            continue
        if isinstance(j, list) and len(j) == len(st):
            nb[name] = j
    if nb:
        data["icon_nb"] = nb
    print(f"   Nachbarschaft: {len(nb)} von {len(NB_DIRS)} Richtungen")
    (out / "icon.json").write_text(json.dumps(dict(abgerufen_utc=now, stationen=st[["id", "lat", "lon"]].values.tolist(), data=data)), encoding="utf-8")
    (out / "abruf.json").write_text(json.dumps(dict(dwd=now, hvz=now, icon=now), indent=1), encoding="utf-8")
    print("Rohdaten in", out)
    return out


# ------------------------------------------------------------------ Einlesen
def _log_runs(data: dict) -> None:
    """Start und Verfügbarkeit der ICON-Läufe bei Open-Meteo fortschreiben (data/live/laeufe.csv), um den Takt daran auszurichten.
    Nur Protokoll: jeder Fehler wird ignoriert."""
    try:
        f = HERE / "data" / "live" / "laeufe.csv"
        now = pd.Timestamp.now(tz="UTC").tz_convert(None).floor("s")
        rows = []
        for k in ("meta_d2", "meta_d2_eps", "meta_ruc"):
            m = data.get(k) or {}
            if "last_run_initialisation_time" in m and "last_run_availability_time" in m:
                i, a = pd.Timestamp(m["last_run_initialisation_time"], unit="s"), pd.Timestamp(m["last_run_availability_time"], unit="s")
                rows.append(f"{now:%Y-%m-%dT%H:%M:%S},{k[5:]},{i:%Y-%m-%dT%H:%M},{a:%Y-%m-%dT%H:%M},{(a - i) / pd.Timedelta(minutes=1):.0f}")
                if k == "meta_ruc":
                    print(f"   ICON-RUC-Lauf {i + MEZ:%H:%M} MEZ, bei Open-Meteo seit {a + MEZ:%H:%M} ({(a - i) / pd.Timedelta(minutes=1):.0f} min nach dem Start)")
        if rows:
            f.parent.mkdir(parents=True, exist_ok=True)
            new = not f.exists()
            with f.open("a", encoding="utf-8") as fh:
                if new:
                    fh.write("abruf_utc,modell,start_utc,verfuegbar_utc,verzug_min\n")
                fh.write("\n".join(rows) + "\n")
    except Exception:                                              # noqa: BLE001
        pass


def _mez(t) -> pd.DatetimeIndex:
    """UTC (mit oder ohne Zeitzone) -> MEZ ohne Zone."""
    t = pd.to_datetime(t, utc=True)
    return pd.DatetimeIndex(t.tz_convert(None)) + MEZ


def read_hvz(raw: Path) -> dict:
    j = json.loads((raw / "hvz.json").read_text(encoding="utf-8"))
    out = {}
    for k, n in NUM.items():
        site = j["pegel"][n]
        rec = {}
        for var in ("Q", "W"):
            if site.get(var):
                m = site[var]["measurements"]
                rec[var] = pd.Series([x["y"] for x in m], index=_mez([x["x"] for x in m]), dtype=float).sort_index()
                pr = site[var].get("predictions")
                if pr and pr.get("p50"):
                    rec[var + "_pred"] = {p: pd.Series([x["y"] for x in pr[p]], index=_mez([x["x"] for x in pr[p]]), dtype=float)
                                          for p in ("p10", "p50", "p90") if pr.get(p)}
                    rec[var + "_pred_time"] = str(_mez([pr["time"]])[0])
        out[k] = rec
    return out


def read_kommunal(raw: Path, t0: pd.Timestamp) -> dict | None:
    """Wie _read_kommunal, aber jeder Fehler ergibt None: die Seite entsteht immer, notfalls ohne kommunale Pegel."""
    try:
        return _read_kommunal(raw, t0)
    except Exception as e:                                        # noqa: BLE001
        print("   kommunale Messstellen nicht lesbar:", e)
        return None


def _read_kommunal(raw: Path, t0: pd.Timestamp) -> dict | None:
    """Kommunale Messstellen und Seestand: Wasserstand jetzt, Änderung in 1, 3 und 24 h, Höchstwert der letzten 5 Tage, Stundenwerte der letzten 72 h."""
    j = json.loads((raw / "hvz.json").read_text(encoding="utf-8")).get("kommunal")
    if not isinstance(j, dict) or not j:
        return None

    def rec(n):
        try:
            return _rec(n)
        except Exception as e:                                    # noqa: BLE001  eine kaputte Messstelle fällt einzeln weg
            print(f"   kommunal {n} unbrauchbar: {e}")
            return None

    def _rec(n):
        site = j.get(n) or {}
        m = (site.get("W") or {}).get("measurements") or []
        if not m:
            return None
        s = pd.Series([x["y"] for x in m], index=_mez([x["x"] for x in m]), dtype=float).sort_index().dropna()
        s = s[s.index <= t0 + pd.Timedelta(minutes=30)]
        s = s[(s > -1000) & (s < 100000)]                         # offensichtliche Fehlwerte
        if not len(s) or s.index[-1] < t0 - pd.Timedelta(hours=3):
            return None
        last, tl = float(s.iloc[-1]), s.index[-1]

        def ago(h):
            x = s[s.index <= tl - pd.Timedelta(hours=h)]
            return None if not len(x) or x.index[-1] < tl - pd.Timedelta(hours=h + 1) else round(last - float(x.iloc[-1]), 2)

        hr = s[s.index >= tl - pd.Timedelta(hours=72)].resample("1h").last().dropna()
        return dict(w=last, zeit=str(tl), d1=ago(1), d3=ago(3), d24=ago(24), max5=float(s.max()), min5=float(s.min()), reihe=[round(float(v), 2) for v in hr])

    out = dict(pegel=[], stausee=rec(STAUSEE), fehlt=[])
    for n, name, river, lage in KOMMUNAL:
        r = rec(n)
        if r:
            out["pegel"].append(dict(nr=n, name=name, gewaesser=river, lage=lage, **r))
        else:
            out["fehlt"].append(name)                          # keine oder keine aktuellen Daten (älter als 3 h)
    return out if out["pegel"] or out["stausee"] else None


def read_dwd_10min_now(path: Path) -> pd.Series:
    """10-Minuten-Werte (heute) zu Stundensummen, Stempel = Ende der Stunde (wie Stundenwerte), UTC ohne Zone. Nur vollständige Stunden."""
    with zipfile.ZipFile(path) as z:
        name = [n for n in z.namelist() if n.startswith("produkt")][0]
        df = pd.read_csv(io.StringIO(z.read(name).decode("latin-1")), sep=";", skipinitialspace=True, dtype=str)
    df.columns = [c.strip() for c in df.columns]
    t = pd.to_datetime(df["MESS_DATUM"].str.strip(), format="%Y%m%d%H%M")
    v = pd.to_numeric(df["RWS_10"].str.strip(), errors="coerce")
    v[v < 0] = np.nan
    s = pd.Series(v.to_numpy(), index=t).sort_index()
    g = s.resample("1h", label="right", closed="right")
    h = g.sum(min_count=6)
    h[g.count() < 6] = np.nan
    return h


def _hist_cached(f: Path) -> pd.Series:
    """Historische DWD-Stundenwerte (ändern sich nicht): einmal gelesen als Pickle neben der Zip-Datei, erneut gelesen, wenn die Zip-Datei
    neuer ist. Schreiben darf scheitern (dann wird jedes Mal gelesen)."""
    c = f.with_suffix(".pkl")
    try:
        if c.exists() and c.stat().st_mtime >= f.stat().st_mtime:
            return pd.read_pickle(c)
    except Exception:                                             # noqa: BLE001
        pass
    s = RN.read_dwd_hourly(str(f), shift_h=1.0)
    try:
        s.to_pickle(c)
    except Exception:                                             # noqa: BLE001
        pass
    return s


def station_obs(raw: Path) -> tuple[dict[str, pd.Series], dict[str, str]]:
    """Stundenwerte je Station in MEZ (Stempel = Ende der Stunde): recent und now aus dem Rohdatenordner, historisch (data/dwd_rr) nur, wenn
    recent den Zeitraum des Laufs nicht abdeckt. Nur ab HISTORY_D + 3 Tagen vor dem Abruf (mehr braucht das Raster nicht; spart Speicher).
    Rückgabe auch die letzte Meldung je Station."""
    import glob
    try:
        since = pd.Timestamp(datetime.strptime(raw.name, "raw_%Y%m%dT%H%MZ")) + MEZ - pd.Timedelta(days=HISTORY_D + 3)
    except ValueError:                                            # anderer Ordnername: alles behalten
        since = pd.Timestamp.min
    cut = lambda s: s[s.index >= since]                           # noqa: E731
    out = {}
    for f in sorted((raw / "dwd").glob("stundenwerte_RR_*_akt.zip")):
        k = f.name.split("_")[2]
        s = cut(RN.read_dwd_hourly(f, shift_h=1.0))
        out[k] = s if k not in out else s.combine_first(out[k])
    for f in sorted(glob.glob(str(HERE / "data" / "dwd_rr" / "stundenwerte_RR_*_hist.zip"))):
        k = Path(f).name.split("_")[2]
        if k in out and len(out[k]) and out[k].index.min() <= since:
            continue                                              # recent reicht
        h = cut(_hist_cached(Path(f)))
        out[k] = h if k not in out else out[k].combine_first(h)
    for f in sorted((raw / "dwd").glob("10minutenwerte_nieder_*_now.zip")):
        k = f.name.split("_")[2]
        s = read_dwd_10min_now(f)
        s.index = s.index + MEZ
        out[k] = s if k not in out else out[k].combine_first(s)
    last = {k: str(v.dropna().index.max()) for k, v in out.items() if v.notna().any()}
    return out, last


def read_icon(raw: Path) -> dict:
    """ICON-D2 (15 min und stündlich) und ICON-D2-EPS (stündlich je Lauf) je Station; Index MEZ, Werte mm je Intervall (Stempel = Ende)."""
    j = json.loads((raw / "icon.json").read_text(encoding="utf-8"))
    ids = [s[0] for s in j["stationen"]]
    d2, eps = {}, {}
    for sid, loc in zip(ids, j["data"]["icon_d2"]):
        m = loc["minutely_15"]
        d2[sid] = pd.Series(pd.to_numeric(pd.Series(m["precipitation"]), errors="coerce").to_numpy(), index=_mez(m["time"]))
    for sid, loc in zip(ids, j["data"]["icon_d2_eps"]):
        h = loc["hourly"]
        idx = _mez(h["time"])
        keys = ["precipitation"] + sorted(k for k in h if k.startswith("precipitation_member"))
        eps[sid] = pd.DataFrame({k: pd.to_numeric(pd.Series(h[k]), errors="coerce").to_numpy() for k in keys}, index=idx)
    longer = {}
    for key in ("icon_eu", "icon_global", "icon_ruc"):                        # stündlich, Stempel = Ende der Stunde wie beim Ensemble
        if key in j["data"]:
            longer[key] = {}
            for sid, loc in zip(ids, j["data"][key]):
                h = loc["hourly"]
                longer[key][sid] = pd.Series(pd.to_numeric(pd.Series(h["precipitation"]), errors="coerce").to_numpy(), index=_mez(h["time"]))
    eps7 = None
    try:                                                          # Ensemble 7 Tage: Zusatz, jeder Fehler lässt nur das Band weg
        if j["data"].get("icon_eps7"):
            eps7 = {}
            for sid, loc in zip(ids, j["data"]["icon_eps7"]):
                h = loc["hourly"]
                keys = ["precipitation"] * ("precipitation" in h) + sorted(k for k in h if k.startswith("precipitation_member"))
                eps7[sid] = pd.DataFrame({k: pd.to_numeric(pd.Series(h[k]), errors="coerce").to_numpy() for k in keys}, index=_mez(h["time"]))
    except Exception as e:                                        # noqa: BLE001
        print("   ICON-Ensemble 7 Tage nicht lesbar:", e)
        eps7 = None
    nb = {}
    for name, locs in (j["data"].get("icon_nb") or {}).items():
        nb[name] = {sid: pd.Series(pd.to_numeric(pd.Series(loc["hourly"]["precipitation"]), errors="coerce").to_numpy(), index=_mez(loc["hourly"]["time"]))
                    for sid, loc in zip(ids, locs)}
    meta = {}
    for k in ("meta_d2", "meta_d2_eps", "meta_ruc"):
        m = j["data"].get(k) or {}
        if "last_run_initialisation_time" in m:
            meta[k] = str(pd.Timestamp(m["last_run_initialisation_time"], unit="s") + MEZ)
        if "last_run_availability_time" in m:                     # seit wann der Lauf bei Open-Meteo abrufbar ist
            meta[k + "_ab"] = str(pd.Timestamp(m["last_run_availability_time"], unit="s") + MEZ)
    # Lauf des Ensembles aus den Daten: letzte Stunde mit Werten minus 48 h (die Meta-Datei des Ensembles ist nicht immer aktuell)
    e0 = next(iter(eps.values()))
    last = e0["precipitation"].dropna().index.max()
    meta["eps_end"] = str(last)
    try:
        meta["abgerufen"] = str(pd.Timestamp(j["abgerufen_utc"]).tz_convert(None) + MEZ)        # Zeit des Abrufs = Zeit der Rechnung
    except Exception:                                             # noqa: BLE001
        pass
    meta["d2_end"] = str(next(iter(d2.values())).dropna().index.max())
    return dict(d2=d2, eps=eps, ids=ids, meta=meta, abgerufen=j["abgerufen_utc"], eu=longer.get("icon_eu"), glob=longer.get("icon_global"),
                ruc=longer.get("icon_ruc"), ruc_modell=j["data"].get("icon_ruc_modell"), nb=nb,
                eps7=eps7, eps7_modell=j["data"].get("icon_eps7_modell"))


# ------------------------------------------------------------------ Aufbau
def area_info() -> dict:
    """Fläche, Schwerpunkt und Stationsgewichte je Gebiet wie rain_fit.rain_frames (mit den Oberläufen aus chain_fc.HW)."""
    N = RF2.net()
    defs = RF2.lateral_defs(N)
    for k, a in C.HW.items():
        defs[k] = (float(N.loc[a["dn"], "A"]), (float(N.loc[a["nodes"], "lat"].mean()), float(N.loc[a["nodes"], "lon"].mean())))
    xy, _ = RF2.stations()
    return {k: dict(area_km2=area, centroid=ctr, weights=RN.idw_weights(xy, ctr)) for k, (area, ctr) in defs.items()}


def eps_name(m: str, prefix: str = "EPS") -> str:
    """Spaltenname des Ensemble-Niederschlags -> Name des Laufs (wie schnee_live._run_temps)."""
    return f"{prefix} " + ("Kontrolle" if m == "precipitation" else m.replace("precipitation_member", ""))


def hourly_to_grid(h: pd.Series, grid: pd.DatetimeIndex) -> np.ndarray:
    """Stundensumme (Stempel = Ende) -> Intensität mm/h auf dem 15-min-Raster (wie rain.areal_frame)."""
    return h.reindex(grid.ceil("1h")).to_numpy()


SNOW = None                                                   # snow.Live des Laufs (build setzt sie; None = ohne Schneedecke)
SM_LIVE: dict[str, np.ndarray] | None = None                 # Bodenfeuchte je Regengebiet auf dem Raster des Laufs (build setzt sie)
SM_LIVE_FILE = HERE / "data" / "live" / "bodenfeuchte.csv"    # im Betrieb abgerufene Tageswerte (bodenfeuchte_live.py), ergänzt die Tabelle im Image


def soil_table() -> pd.DataFrame | None:
    """Bodenfeuchte-Tabelle: data/bodenfeuchte/bf_0-60.csv (im Image) ergänzt um die live abgerufenen Tage."""
    parts = []
    for f in (C.SM_FILE, SM_LIVE_FILE):
        try:
            if f.exists():
                parts.append(pd.read_csv(f, index_col=0, parse_dates=True))
        except Exception as e:                                    # noqa: BLE001
            print(f"   Bodenfeuchte {f.name} nicht lesbar: {e}")
    if not parts:
        return None
    t = pd.concat(parts)
    return t[~t.index.duplicated(keep="last")].sort_index()


def build_frames(p: dict[str, np.ndarray], Qn: dict[str, np.ndarray], run: str | None = None, snow: bool = True) -> dict[str, dict]:
    """p: Gebiet -> Intensität mm/h auf dem Raster (bis zum Ende der Vorhersage); Vorregenindizes fortlaufend (ab Rasterbeginn); Gebietsfeuchte aus
    dem gemessenen Abfluss (Qn: Pegelname -> Reihe auf demselben Raster).
    run: Ensemble-Lauf, dessen eigene Temperatur die Schneerechnung nimmt; snow=False rechnet ohne Schneedecke (Vergleichslinie)."""
    out = {}
    for k, v in p.items():
        if SNOW is not None and snow:                             # Schneedecke: Zufluss zum Boden (Regen + Schmelze) statt Niederschlag
            v = SNOW.apply(k, v, run)[0]
        out[k] = dict(p=v, api=RN.api_series(v, DT, RN.TAU_API_H), api_s=RN.api_series(v, DT, RN.TAU_API_S_H))
    sm = {k: v[:len(next(iter(p.values())))] for k, v in SM_LIVE.items()} if SM_LIVE else None   # alle Raster beginnen gleich (HISTORY_D)
    return C.add_wetness(out, Qn, sm=sm)


def _wmean(x: np.ndarray, w: np.ndarray | None) -> np.ndarray:
    """Mittel über die erste Achse, mit Gewichten w (Summe 1) oder ohne."""
    return x.mean(0) if w is None else np.tensordot(w, x, axes=1)


def mixture(members: list[np.ndarray], tabs: list[np.ndarray], d: float, levels=UN.LEV, w: np.ndarray | None = None) -> np.ndarray:
    """Quantile der Mischung über die Läufe (gleich gewichtet, sonst Gewichte w): members je [H] Abfluss, tabs je [H, Stufen] Quantile des Restfehlers.
    Rückgabe [H, len(levels)] in m³/s; je Vorlauf Bisektion auf log(Q + d)."""
    M = np.stack([np.maximum(m, 0) for m in members])           # [Läufe, H]
    T = np.stack(tabs)                                          # [Läufe, H, Stufen]
    lo = np.log(M.min(0) + d) + T[:, :, 0].min(0) - 3.0
    hi = np.log(M.max(0) + d) + T[:, :, -1].max(0) + 3.0
    out = np.empty((M.shape[1], len(levels)))
    for j, lev in enumerate(levels):
        a, b = lo.copy(), hi.copy()
        for _ in range(40 if w is None else 24):               # mit Varianten sind es fünfmal so viele Läufe; 24 Schritte sind auf 1e-6 genau
            mid = 0.5 * (a + b)
            x = mid[None, :] - np.log(M + d)                    # Fehler, der den Wert exp(mid) - d ergibt, je Lauf
            F = _wmean(UN.cdf_fast(x, T), w)
            a = np.where(F < lev, mid, a)
            b = np.where(F >= lev, mid, b)
        out[:, j] = np.exp(0.5 * (a + b)) - d
    return np.maximum(out, 0)


def exceed_mix(members: list[np.ndarray], tabs: list[np.ndarray], thr: float, d: float, w: np.ndarray | None = None) -> np.ndarray:
    """P(Schwelle bis zum Vorlauf erreicht) [H]: je Lauf laufendes Maximum (Rang über die Vorläufe gekoppelt), dann Mittel über die Läufe."""
    P = [UN.exceed_prob(np.maximum(m, 0)[None, :], t[None, :, :], thr, d)[0] for m, t in zip(members, tabs)]
    return _wmean(np.asarray(P), w)


def paths_max(members: list[np.ndarray], tabs: list[np.ndarray], d: float, wm: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Gewichtete Pfade (Lauf x Quantilstufe, Rang über die Vorläufe gleich): Höchstwert und Zeitpunkt in 48 h je Pfad, Gewichte."""
    lev = UN.LEV
    edges = np.r_[0, (lev[1:] + lev[:-1]) / 2, 1]
    wl = np.diff(edges)
    mx, am, w = [], [], []
    for i, (m, t) in enumerate(zip(members, tabs)):
        traj = (np.maximum(m, 0)[:, None] + d) * np.exp(t) - d     # [H, Stufen]
        mx.append(traj.max(0))
        am.append(traj.argmax(0) + 1)
        w.append(wl / len(members) if wm is None else wl * wm[i])
    return np.concatenate(mx), np.concatenate(am), np.concatenate(w)


def wquant(x: np.ndarray, w: np.ndarray, q) -> np.ndarray:
    o = np.argsort(x)
    c = np.cumsum(w[o]) / w.sum()
    return np.interp(q, c, x[o])


def sim_data(Qn: dict, p_d2: dict, i0: int, offs: dict) -> dict:
    """Alles, was die Seite für die Szenario-Rechnung im Browser braucht (forecast_core.js): Modellsatz, Konstanten und das jetzige Fenster im
    Format der Hochwasserfenster (chain_floods.json): Abfluss ab t0 - 48 h, Regen ab t0 - 48 h - 72 h bis t0 + 48 h (nach t0 der ICON-D2-Hauptlauf)."""
    doc = json.loads((HERE / "data" / "chain_models.json").read_text(encoding="utf-8"))
    a, b = i0 - C.A, i0 + C.H
    r0 = a - C.LEAD
    fr = build_frames(p_d2, Qn)
    fl = dict(rain=True,
              q={C.DN[k]: [None if not np.isfinite(v) else round(float(v), 4) for v in Qn[C.DN[k]][a:b + 1]] for k in C.ORDER},
              p={k: [round(float(v), 4) for v in p_d2[k][r0:b + 1]] for k in C.RAINK},
              api0={k: [float(fr[k]["api"][r0 - 1]), float(fr[k]["api_s"][r0 - 1])] for k in C.RAINK},
              storm={k: "0" * C.A + ("1" if C.is_storm(k, np.array([i0]))[0] else "0") for k in C.ORDER})
    fl["niveau"] = dict(C.LEVEL)
    if SM_LIVE:                                                  # Bodenfeuchte auf dem Abflussfenster (wie chain_fc.flood_windows)
        fl["sm"] = {k: [round(float(np.nan_to_num(v[j], nan=C.SM_FALLBACK)), 2) for j in range(a, b + 1)] for k, v in SM_LIVE.items()}
    fl["celer"] = {k: dict(v) for k, v in C.CELER.items()}      # Faktor auf die Wellengeschwindigkeit (celer_live.py), leer = 1
    return dict(consts=doc["consts"], set=doc["sets"]["alle"], fl=fl, offset={k: float(offs[k]) for k in C.ORDER})


OUTLOOK_H = 168                                                  # Ausblick in Stunden


EPS7_MIN_H = 96                                                  # Ensemble nur nutzen, wenn es mindestens so weit reicht


def outlook(models: dict, hv: dict, t0: pd.Timestamp, obs_filled: dict, w_live: dict, d2h: dict, icon: dict, info: dict, corr48: dict,
            offs: dict, rc: dict, band48: dict | None = None, U: dict | None = None) -> dict | None:
    """Ausblick über 7 Tage, eine Linie je Pegel ohne Unsicherheitsband: dieselbe Kette (kette_vorhersage), Regen je Station aus ICON-D2, nach
    dessen Ende aus ICON-EU, danach aus ICON global (jeweils das nächste Modell der ICON-Kette; EU und global ohne Angleichfaktor, dafür gibt es
    keine Prüfung). Die Fehlerkorrektur (beta) klingt nach 48 h weiter ab; bis 48 h gilt der Median-Abgleich des ICON-D2-Laufs (corr48), danach
    bleibt dessen letzter Faktor stehen. Nicht geprüft: Für Vorläufe über 48 h gibt es keine Rückrechnung.

    Band (wenn das ICON-Ensemble über 7 Tage da ist, band48 = res je Pegel, U = Fehlertabellen): Bis 48 h das Band der Hauptgrafik (Fehlerstatistik,
    ICON-D2-EPS). Danach rechnet die Kette jeden Ensemblelauf (Regen des Laufs ab jetzt) und mischt die Läufe wie in der Hauptgrafik, mit den
    Fehlerquantilen bei 48 h (siehe _outlook_band); dazu die Spannweite der bereinigten Läufe. Fehlt etwas, kein Band."""
    if not icon.get("eu"):
        return None
    H0, H7 = C.H, int(OUTLOOK_H / DT)
    grid = pd.date_range(t0 - pd.Timedelta(days=HISTORY_D), t0 + pd.Timedelta(hours=OUTLOOK_H), freq="15min")
    i0 = int(grid.get_loc(t0))
    hours = pd.date_range(grid[0].ceil("1h"), grid[-1].ceil("1h"), freq="1h")
    tH = t0.ceil("1h")
    Qn = {}
    for k in NUM:
        q = hv[k]["Q"].reindex(grid).to_numpy().copy()
        q[i0 + 1:] = np.nan
        q[:i0 + 1] = pd.Series(q[:i0 + 1]).interpolate(limit=4, limit_area="inside").to_numpy()
        Qn[C.DN[k]] = q
    ends, st_fc = {}, {}
    for sid in next(iter(w_live.values())):
        parts = [("ICON-D2", d2h[sid]), ("ICON-EU", icon["eu"][sid])] + ([("ICON global", icon["glob"][sid])] if icon.get("glob") else [])
        s = pd.Series(np.nan, index=hours)
        for name, x in parts:
            x = x.reindex(hours)
            use = s.isna() & x.notna() & (hours > tH)
            s[use] = x[use]
            if use.any():
                ends[name] = max(ends.get(name, hours[0]), hours[use].max())
        s[hours <= tH] = obs_filled[sid].reindex(hours)[hours <= tH]
        st_fc[sid] = s
    p = {k: np.nan_to_num(hourly_to_grid(RN.areal_series(st_fc, w_live[k]), grid)) for k in C.RAINK}
    m7 = C.from_json(C.to_json(models))
    for ms in m7.values():
        for m in ms.values():
            b = np.asarray(m.beta, float)
            r = float(np.clip((abs(b[-1]) / max(abs(b[-97]), 1e-9)) ** (1 / 96), 0.0, BETA_R_MAX)) if len(b) >= 97 and b[-97] != 0 else 0.0
            m.beta = np.concatenate([b, b[-1] * r ** np.arange(1, H7 - len(b) + 1)])
    keep = {k: C._S.get(k) for k in ("pm", "month")}
    out, raw_det = {}, {}
    try:
        C.H = H7
        C._S.update(pm=C.storm_index({k: dict(p=np.where(grid > t0, 0.0, p[k])) for k in C.RAINK}, info), month=grid.month.to_numpy())
        fr = build_frames(p, Qn)
        for target in C.ORDER:
            dn = C.DN[target]
            raw = C.forecast(m7, target, Qn, fr, np.array([i0]), "kette_vorhersage")[target][0][C.A + 1:]
            d = offs[target]
            c48 = np.asarray(corr48[target])                       # ICON-D2-Lauf nach der Fehlerstatistik, 192 Schritte
            f = (c48 + d) / (np.maximum(raw[:H0], 0) + d)
            q = np.concatenate([c48, np.maximum((np.maximum(raw[H0:], 0) + d) * f[-1] - d, 0)])[3::4]      # stündlich
            cw = _chain_weights(target, info)
            pa = sum(w * p[x] for w, x in zip(*cw))
            day = pd.Series(pa[i0 + 1:] * DT, index=grid[i0 + 1:]).resample("1D").sum()
            raw_det[target] = np.maximum(raw, 0)
            out[target] = dict(q=[round(float(x), 3) for x in q], w=[round(float(x), 1) for x in RT.w_of_q(rc[dn], q)],
                               regen_tag=[[str(t)[:10], round(float(v), 1)] for t, v in day.items()])
        band_info = None
        try:
            band_info = _outlook_band(m7, out, raw_det, icon, band48, obs_filled, w_live, hours, tH, grid, i0, t0, Qn, info, U, rc, H0, H7)
        except Exception as e:                                    # noqa: BLE001  Band ist Zusatz zum Zusatz
            print("   Band im Ausblick entfällt:", repr(e))
    finally:
        C.H = H0
        C._S.update(**keep)
    return dict(pegel=out, ende={k: round((v - t0) / pd.Timedelta(hours=1), 1) for k, v in ends.items()}, stunden=OUTLOOK_H, band=band_info)


# Fortsetzung der Fehlerkorrektur am Pegel über 48 h hinaus: Abklingen wie zwischen 24 und 48 h, aber mindestens mit 24 h Halbwertszeit.
# Bei Seffern und Alsdorf-Oberecken ist beta zwischen 24 und 48 h fast gleich (0,6); ohne Mindestabklingen blieb der Abzug 7 Tage stehen und
# drückte den Ausblick nach der Welle bis auf null (Live 19.11.2026, 18:40 UTC: Alsdorf-Oberecken ab 87 h 0,06 m3/s bei MQ 2,75).
BETA_R_MAX = 0.5 ** (1 / 96)


def _outlook_band(m7, out, raw_det, icon, band48, obs_filled, w_live, hours, tH, grid, i0, t0, Qn, info, U, rc, H0, H7) -> dict | None:
    """Band des Ausblicks, siehe outlook(). Schreibt je Pegel out[k]["band"] und gibt Angaben zum Ensemble zurück (oder None).

    Um die Linie des Ausblicks gelegt und bei 48 h stetig: In log(Q + d) ist die halbe Breite nach oben bei 48 h die des Bands der Hauptgrafik
    (u48, enthält Regenstreuung der ersten 48 h und Modellfehler); sie wächst danach wie sqrt(Vorlauf / 48 h), und hinzu kommt, was die
    Ensembleläufe an Streuung über ihren Stand bei 48 h hinaus aufbauen: u(t) = sqrt(u48² t/48 + max(0, a(t)² - a48²)), a = 90-%-Quantil der Abweichung der Läufe von ihrem Median (Abweichung je Lauf
    gegen die Rohrechnung der Linie). Unten ebenso mit 10 %, die Spannweite (nur Regenstreuung wie in der Hauptgrafik, kann schmaler sein als das Band) mit dem höchsten und niedrigsten Lauf. Erste Fassung (18.11.2026,
    verworfen): Läufe mit den Fehlerquantilen bei 48 h gemischt; das sprang bei 48 h (anderes Ensemble, andere Korrektur als die Linie), und die
    Linie lag teils außerhalb.

    Mit Schnee (SNOW, seit 01.01.2027): Jeder Lauf rechnet mit seiner eigenen Temperatur, dazu in den Temperaturvarianten VAR_K. Eine einzelne Linie
    taugt dann nicht als Mitte, denn ob es am sechsten Tag taut, ist von Lauf zu Lauf verschieden: Nach 48 h liegt das Band deshalb um den Median der
    Läufe (Linie plus Median der Abweichungen; der Unterschied bei 48 h klingt mit 24 h Halbwertszeit ab, damit das Band dort stetig bleibt).
    Ändern die Varianten nirgends den Zufluss, rechnet alles wie ohne Schnee."""
    e7 = icon.get("eps7")
    if not e7 or not band48 or U is None:
        return None
    e0 = next(iter(e7.values()))
    reach = (e0.dropna(how="all").index.max() - t0) / pd.Timedelta(hours=1)
    if not np.isfinite(reach) or reach < EPS7_MIN_H:
        print(f"   Ensemble 7 Tage reicht nur {reach:.0f} h, kein Band")
        return None
    members = list(e0.columns)
    sims = {k: [] for k in out}                                                   # je Pegel [(Lauf, Zahl der Varianten mit diesem Zufluss)]
    if SNOW is not None:
        import schnee_live as SL
        wet_k = C.add_wetness({k: {} for k in C.RAINK}, Qn, sm={k: v[:len(grid)] for k, v in SM_LIVE.items()} if SM_LIVE else None)
    mehrere = False                                                              # Temperaturvarianten ändern irgendwo den Zufluss
    t_run = time.time()
    for mem in members:
        st_m = {}
        for sid in next(iter(w_live.values())):
            x = e7[sid][mem].reindex(hours) if sid in e7 else pd.Series(np.nan, index=hours)
            sm = pd.Series(np.nan, index=hours)
            sm[hours > tH] = x[hours > tH]
            sm[hours <= tH] = obs_filled[sid].reindex(hours)[hours <= tH]
            st_m[sid] = sm.fillna(0.0)
        p = {k: np.nan_to_num(hourly_to_grid(RN.areal_series(st_m, w_live[k]), grid)) for k in C.RAINK}
        if SNOW is None:
            var = [(build_frames(p, Qn), 1)]
        else:
            grp = {}
            for dk in SL.VAR_K:
                x = {k: SNOW.inflow(k, p[k], eps_name(mem, "EPS7"), dk) for k in C.RAINK}
                grp.setdefault(tuple(hashlib.sha1(np.ascontiguousarray(x[k]).tobytes()).digest() for k in C.RAINK), [x, 0])[1] += 1
            mehrere |= len(grp) > 1
            var = [({k: dict(dict(p=x[k], api=RN.api_series(x[k], DT, RN.TAU_API_H), api_s=RN.api_series(x[k], DT, RN.TAU_API_S_H)), **wet_k[k])
                     for k in C.RAINK}, c) for x, c in grp.values()]
        for fr, c in var:
            for target in out:
                sims[target].append((np.maximum(C.forecast(m7, target, Qn, fr, np.array([i0]), "kette_vorhersage")[target][0][C.A + 1:], 0), c))
    for target in out:
        sims[target] = [r_ for r_, c in sims[target] for _ in range(c if mehrere else 1)]
    for target in out:
        dn, d = C.DN[target], U["offset"][target]
        line = np.asarray(out[target]["q"], float)                                   # Linie, stündlich 1..168 h
        n = len(line)
        L = np.log(line + d)
        dev = np.stack([np.log(r_ + d) - np.log(raw_det[target] + d) for r_ in sims[target]])[:, 3::4][:, :n]   # [Läufe, Stunden]
        med = np.median(dev, axis=0)
        dev = dev - med
        a_hi, a_lo = np.quantile(dev, 0.9, axis=0), -np.quantile(dev, 0.1, axis=0)
        e_hi, e_lo = dev.max(0), -dev.min(0)
        b = np.asarray(band48[target]["band_q"], float)                              # [Stufen, 192]: Band der Hauptgrafik
        runs48 = np.stack([np.asarray(v, float) for v in (band48[target]["huelle"]["q"] if band48[target].get("huelle") else band48[target]["runs_q"].values())])
        j48 = H0 // 4 - 1                                                            # Stundenindex bei 48 h
        pos = lambda x: max(float(x), 0.0)                                           # noqa: E731
        u48, l48 = pos(np.log(b[9, -1] + d) - L[j48]), pos(L[j48] - np.log(b[1, -1] + d))
        eu48, el48 = pos(np.log(runs48.max(0)[-1] + d) - L[j48]), pos(L[j48] - np.log(runs48.min(0)[-1] + d))   # nur Regenstreuung, wie oben
        lw = np.asarray(out[target]["w"], float)                                    # Linie in cm genau wie angezeigt
        if mehrere:                                                                 # Mitte des Bands nach 48 h: Median der Läufe statt der einen Linie
            nach = np.arange(n) - j48
            L = L + np.where(nach > 0, med - med[j48] * 0.5 ** (np.maximum(nach, 0) / 24.0), 0.0)
            line = np.where(nach > 0, np.maximum(np.exp(L) - d, 0.0), line)
            lw = np.where(nach > 0, np.asarray(RT.w_of_q(rc[dn], line), float), lw)
        tl = np.maximum((np.arange(n) + 1) / (j48 + 1), 1.0)                         # Vorlauf / 48 h, ab 48 h
        grow = lambda w48, a: np.sqrt(w48 ** 2 * tl + np.maximum(a ** 2 - a[j48] ** 2, 0.0))   # noqa: E731  Modellfehler wächst wie sqrt(Vorlauf)
        u, l = grow(u48, a_hi), grow(l48, a_lo)
        eu, el = grow(eu48, e_hi), grow(el48, e_lo)
        later = np.arange(n) > j48
        lo = np.where(later, np.exp(L - l) - d, np.r_[b[1, 3::4], np.zeros(n)][:n])
        hi = np.where(later, np.exp(L + u) - d, np.r_[b[9, 3::4], np.zeros(n)][:n])
        elo = np.where(later, np.exp(L - el) - d, np.r_[runs48.min(0)[3::4], np.zeros(n)][:n])
        ehi = np.where(later, np.exp(L + eu) - d, np.r_[runs48.max(0)[3::4], np.zeros(n)][:n])
        lo, elo = np.maximum(lo, 0), np.maximum(elo, 0)
        rcv = rc[dn]

        def widen(ln, lo_, hi_, elo_):
            """Ab 48 h wird das Band in der angezeigten Einheit nie schmaler: Abstand zur Linie nach oben und unten je als laufendes Maximum
            (kommt der Scheitel später als gerechnet, kann der Stand Tage danach noch so hoch sein). Unten nicht tiefer als das Band in der
            relativen Rechnung oder der niedrigste Lauf, je nachdem was tiefer liegt (Rezession ohne Regen)."""
            ln, lo_, hi_, elo_ = (np.asarray(x, float) for x in (ln, lo_, hi_, elo_))
            from48 = np.arange(len(ln)) >= j48                                        # laufendes Maximum ab dem Wert bei 48 h
            up = np.where(later, np.maximum.accumulate(np.where(from48, hi_ - ln, 0.0)), 0.0)
            dn_ = np.where(later, np.maximum.accumulate(np.where(from48, ln - lo_, 0.0)), 0.0)
            hi2 = np.where(later, np.maximum(hi_, ln + up), hi_)
            lo2 = np.where(later, np.maximum(ln - dn_, np.minimum(lo_, elo_)), lo_)
            wmax = np.maximum.accumulate(np.where(from48, hi2 - lo2, 0.0))             # Gesamtbreite ebenso nie kleiner: was die Untergrenze an
            hi2 = np.where(later, np.maximum(hi2, lo2 + wmax), hi2)                   # der Rezession abgibt, kommt oben dazu
            return lo2, hi2

        def smooth(ln, lo_, hi_):
            """Ab 36 h die Abstände zur Linie glätten (Gauß, Breite 1 h je 4 h Vorlauf über 36 h, höchstens 12 h), damit das Band bei 48 h
            nicht abknickt (vor 48 h kommt es aus der Hauptgrafik, danach aus der Rechnung um die Linie). Zwischen 36 und 48 h weicht es
            dadurch um wenige cm von der Hauptgrafik ab.
            Ohne das hat das Band Ecken und Sprünge: wo die Untergrenze vom Abstand zur Linie auf den niedrigsten Lauf umschaltet, wo im
            Ensemble Läufe enden oder das Modell wechselt (ICON-EU-EPS -> ICON-EPS), und bei steil fallender Linie nach dem Scheitel.
            Glätten eines nie fallenden Abstands lässt ihn nie fallend."""
            ln, lo_, hi_ = (np.asarray(x, float) for x in (ln, lo_, hi_))
            du, dl = hi_ - ln, ln - lo_
            su, sl = du.copy(), dl.copy()
            for i in range(j48 - 11, len(ln)):
                sg = min(12.0, 0.25 * (i - (j48 - 12)))
                k = np.arange(max(0, i - int(3 * sg)), min(len(ln) - 1, i + int(3 * sg)) + 1)
                w = np.exp(-0.5 * ((k - i) / sg) ** 2)
                su[i], sl[i] = (w * du[k]).sum() / w.sum(), (w * dl[k]).sum() / w.sum()
            wmax = np.maximum.accumulate(np.where(np.arange(len(ln)) >= j48, su + sl, 0.0))   # Gesamtbreite nie kleiner (wie widen)
            su = np.where(later, np.maximum(su, wmax - sl), su)
            return np.maximum(ln - np.maximum(sl, 0.0), 0.0), ln + np.maximum(su, 0.0)

        lo_q, hi_q = smooth(line, *widen(line, lo, hi, elo))
        elo_q, ehi_q = smooth(line, elo, ehi)
        elo_w0, ehi_w0 = np.asarray(RT.w_of_q(rcv, elo), float), np.asarray(RT.w_of_q(rcv, ehi), float)
        lo_w, hi_w = smooth(lw, *widen(lw, np.asarray(RT.w_of_q(rcv, lo), float), np.asarray(RT.w_of_q(rcv, hi), float), elo_w0))
        elo_w, ehi_w = smooth(lw, elo_w0, ehi_w0)
        rd = lambda v, k: [round(float(x), k) for x in v]                           # noqa: E731
        out[target]["band"] = dict(q=dict(lo=rd(lo_q, 3), hi=rd(hi_q, 3), elo=rd(elo_q, 3), ehi=rd(ehi_q, 3)),
                                   w=dict(lo=rd(lo_w, 1), hi=rd(hi_w, 1), elo=rd(elo_w, 1), ehi=rd(ehi_w, 1)))
    n_sim = len(next(iter(sims.values())))
    print(f"   Band im Ausblick: {len(members)} Läufe, {n_sim} Rechnungen, {time.time() - t_run:.0f} s")
    return dict(laeufe=len(members), modell=icon.get("eps7_modell"), reicht_h=round(float(reach), 0),
                varianten=len(SL.VAR_K) if mehrere else None,
                temperatur_je_lauf=bool(mehrere and all(eps_name(m, "EPS7") in SNOW.temp_run for m in members)))


def build(raw: Path, out_html: Path, hold_file: Path | None = None) -> dict:
    t_start = time.time()
    hv = read_hvz(raw)
    obs_st, last_st = station_obs(raw)
    icon = read_icon(raw)
    fac = json.loads((HERE / "data" / "verif" / "rain_factors.json").read_text(encoding="utf-8"))["stationen"]
    K = UN.kennwerte()
    rc = json.loads((HERE / "data" / "rating_curves.json").read_text(encoding="utf-8"))["pegel"]
    rc_all = rc
    U = load_uncert()
    models = C.from_json(json.loads((HERE / "data" / "chain_models.json").read_text(encoding="utf-8"))["sets"]["alle"])
    hold = None
    if hold_file is not None:                                  # Warnstatus der letzten Ausgaben (nur im laufenden Betrieb, nicht beim Nachrechnen alter Rohdaten)
        try:
            hold = json.loads(hold_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            hold = {}
    # Niveaufaktor je Pegel (niveau.py): Die Kette ist an den Abflüssen bis 2021 angepasst; seit dem Wechsel der Wasserstand-Abfluss-Beziehung
    # (Prümzurlay Januar 2022, Nims) zeigt der Pegel bei gleichem Zufluss ein anderes Niveau. Der Faktor multipliziert die Simulation vor der Fehlerkorrektur.
    nv_path = HERE / "data" / "niveau.json"
    niveau = {k: v["faktor"] for k, v in json.loads(nv_path.read_text(encoding="utf-8"))["pegel"].items() if v.get("angewendet")} if nv_path.exists() else {}
    C.LEVEL.clear()
    C.LEVEL.update(niveau)

    # Ausgabezeit: letzter 15-min-Zeitpunkt, zu dem alle acht Pegel einen Abfluss haben
    t0 = min(hv[k]["Q"].dropna().index.max() for k in NUM)
    # Wellenlaufzeit Wiersdorf -> Prümzurlay aus den kommunalen Pegeln (celer_live.py): Faktor auf c(Q) der Strecke, sonst 1
    C.CELER.clear()
    C.UP_LIFT.clear()
    import celer_live as CLV
    cel = CLV.estimate(raw, hv, models, t0, state_file=(hold_file.parent / "celer.json") if hold_file is not None else None)
    if cel.get("angewendet") and cel.get("f", 1.0) != 1.0:
        C.CELER["PZ"] = {"WI": float(cel["f"])}
    print(f"   Wellenlaufzeit Wiersdorf -> Prümzurlay: Faktor {cel.get('f', 1.0)}" + (f" (gemessen {cel.get('laufzeit_gemessen_h')} h, Modell "
          f"{cel.get('laufzeit_modell_h')} h)" if cel.get("angewendet") else f" ({cel.get('grund')})"))
    import kommunal_nowcast as KN
    KOM_W = KN.read_w(raw)                                         # kommunale Messstellen für die Kurzfristkorrektur (leer = keine)
    grid = pd.date_range(t0 - pd.Timedelta(days=HISTORY_D), t0 + pd.Timedelta(hours=C.H_H), freq="15min")
    # Bodenfeuchte je Regengebiet auf dem längsten Raster des Laufs (Ausblick); Vortageswert, höchstens 3 Tage fortgeschrieben, sonst Ersatzwert
    global SM_LIVE
    sm_tab = soil_table()
    grid_long = pd.date_range(grid[0], t0 + pd.Timedelta(hours=max(OUTLOOK_H, C.H_H) + 24), freq="15min")
    SM_LIVE = C.soil_moisture(grid_long, sm_tab) if sm_tab is not None else None
    C.SM_CURRENT = SM_LIVE
    sm_info = None
    if SM_LIVE:
        i_t0 = int(grid_long.get_loc(t0))
        sm_last = sm_tab.index.max()
        sm_info = dict(stand=str(sm_last.date()), werte={k: (None if not np.isfinite(v[i_t0]) else round(float(v[i_t0]), 1)) for k, v in SM_LIVE.items()},
                       alt_tage=int((t0.normalize() - pd.Timedelta(days=1) - sm_last).days))
        print(f"   Bodenfeuchte: Stand {sm_info['stand']} ({sm_info['alt_tage']} Tage alt): " + ", ".join(f"{k} {v}" for k, v in sm_info["werte"].items()))
    else:
        print("   Bodenfeuchte: keine Tabelle, Ersatzwert", C.SM_FALLBACK)
    i0 = int(grid.get_loc(t0))
    n = len(grid)
    Qn = {}
    for k in NUM:
        q = hv[k]["Q"].reindex(grid).to_numpy().copy()
        q[i0 + 1:] = np.nan
        # einzelne Lücken (bis 1 h) linear füllen, sonst bleibt die Reihe leer und die Vorhersage entfällt
        q[:i0 + 1] = pd.Series(q[:i0 + 1]).interpolate(limit=4, limit_area="inside").to_numpy()
        Qn[C.DN[k]] = q

    # Stationsregen: Stunden bis zur letzten Meldung je Station; Stationen ohne Meldung in den letzten 24 h fallen weg
    hours = pd.date_range(grid[0].ceil("1h"), grid[-1].ceil("1h"), freq="1h")
    t_obs_end = {}
    live_ids = []
    for sid, s in obs_st.items():
        s = s.reindex(hours)
        last = s.dropna().index.max() if s.notna().any() else None
        if last is not None and last >= t0 - pd.Timedelta(hours=24):
            live_ids.append(sid)
            t_obs_end[sid] = last
    # ICON-D2: 15-min-Summen -> Stundensummen (Stempel Ende); Ensemble stündlich; je Station mit Faktor angeglichen
    d2h = {sid: s.resample("1h", label="right", closed="right").sum(min_count=4) * fac.get(sid, {"faktor": 1.0})["faktor"] for sid, s in icon["d2"].items()}
    eps = {sid: df * fac.get(sid, {"faktor": 1.0})["faktor"] for sid, df in icon["eps"].items()}
    members = list(next(iter(eps.values())).columns)
    info = area_info()
    tH = t0.ceil("1h")
    # gemessen bis zur letzten Meldung, danach bis jetzt ICON-D2 (jüngste Läufe), danach Vorhersage
    filled = {}
    for sid in live_ids:
        s = obs_st[sid].reindex(hours).copy()
        gap = (s.index > t_obs_end[sid]) & (s.index <= tH)
        s[gap] = d2h[sid].reindex(s.index[gap]).to_numpy()
        s[s.index > tH] = np.nan
        filled[sid] = s
    w_live = {k: {s: v for s, v in a["weights"].items() if s in live_ids} for k, a in info.items()}
    p_obs = {k: hourly_to_grid(RN.areal_series(filled, w_live[k]), grid) for k in C.RAINK}
    # Schneedecke je Teilgebiet: Vergangenheit einmal rechnen, jede Regenvorhersage setzt ab t0 fort (snow.Live, schnee_live.py)
    global SNOW
    SNOW, sn_prep = None, None
    try:
        import schnee_live as SL
        import snow as SNM
        sn_prep = SL.prepare(raw, grid_long, t0, list(C.RAINK), runs=[eps_name(m) for m in members],
                             runs7=[eps_name(m, "EPS7") for m in next(iter(icon["eps7"].values())).columns] if icon.get("eps7") else None,
                             model7=icon.get("eps7_modell"))
        if sn_prep:
            SNOW = SNM.Live(i0, DT, sn_prep["temp"], sn_prep["target"], sn_prep["floor"], p_obs, temp_run=sn_prep["temp_run"])
            print(f"   Temperatur je Lauf: {sn_prep['info']['temperatur_laeufe']['quelle']}")
    except Exception as e:                                         # noqa: BLE001  ohne Schneedecke weiterrechnen
        print("   Schneedecke entfällt:", repr(e)[:150])
        SNOW = None
    fut = grid > t0

    def areal_fc(series_by_station: dict[str, pd.Series], k: str) -> np.ndarray:
        h = RN.areal_series({s: series_by_station[s].reindex(hours) for s in w_live[k]}, w_live[k])
        return hourly_to_grid(h, grid)

    runs = {"ICON-D2": {k: areal_fc(d2h, k) for k in C.RAINK}}
    for m in members:
        runs[eps_name(m)] = {k: areal_fc({s: eps[s][m] for s in eps}, k) for k in C.RAINK}
    p_runs = {}
    for name, pr in runs.items():
        p_runs[name] = {k: np.where(fut, np.nan_to_num(pr[k]), np.nan_to_num(p_obs[k])) for k in C.RAINK}
    p_none = {k: np.where(fut, 0.0, np.nan_to_num(p_obs[k])) for k in C.RAINK}
    # Temperaturvarianten: jeder Lauf mit jeder Verschiebung aus VAR_K, alle gleich gewichtet. Nur, wenn sich dadurch irgendwo der Zufluss der
    # nächsten 48 h ändert; sonst rechnet alles wie bisher mit den Läufen allein
    base_of = {nm: nm for nm in p_runs}                           # Name des Laufs oder der Variante -> Lauf
    if SNOW is not None:
        for nm, pr in p_runs.items():
            for dk in SL.VAR_K:
                if dk != 0.0:
                    SNOW.temp_run[f"{nm} {dk:+g} K"] = SNOW.shifted(nm, dk)
                    base_of[f"{nm} {dk:+g} K"] = nm
        summe = {v: {k: SNOW.apply(k, p_runs[b][k], v)[0][i0 + 1:].sum() * DT for k in SNOW.past} for v, b in base_of.items()}
        if all(abs(summe[v][k] - summe[b][k]) < 0.1 for v, b in base_of.items() for k in SNOW.past):
            base_of = {nm: nm for nm in p_runs}
    varianten = [nm for nm, b in base_of.items() if nm != b]
    # Gerechnet wird nur, was sich unterscheidet: Vergangenheit und Gebietsfeuchte sind für alle gleich, gleicher Zufluss eines Gebiets gibt dieselben
    # Vorregenindizes (fr_cache), und Varianten mit gleichem Zufluss in der ganzen Kette eines Pegels zählen dort einmal mit entsprechendem Gewicht
    wet_k = C.add_wetness({k: {} for k in C.RAINK}, Qn, sm={k: v[:n] for k, v in SM_LIVE.items()} if SM_LIVE else None)
    fr_cache, fr_key = {}, {}
    for v, b in base_of.items():
        for k in C.RAINK:
            x = SNOW.apply(k, p_runs[b][k], v)[0] if SNOW is not None else p_runs[b][k]
            fr_key[v, k] = key = (k, hashlib.sha1(np.ascontiguousarray(x).tobytes()).digest())
            if key not in fr_cache:
                fr_cache[key] = dict(dict(p=x, api=RN.api_series(x, DT, RN.TAU_API_H), api_s=RN.api_series(x, DT, RN.TAU_API_S_H)), **wet_k[k])
    # ICON-RUC als zusätzlicher Lauf (nicht im Band und nicht in der Warnwahrscheinlichkeit): RUC-Regen, soweit er reicht, danach ICON-D2;
    # ohne Angleichfaktor, weil es für RUC keine Prüfung gegen die Stationen gibt
    p_ruc, ruc_end = None, None
    mr = icon["meta"].get("meta_ruc")
    if icon.get("ruc") and mr and (t0 - pd.Timestamp(mr)) / pd.Timedelta(hours=1) > RUC_MAX_AGE_H:
        age = (t0 - pd.Timestamp(mr)) / pd.Timedelta(hours=1)
        print(f"   ICON-RUC verworfen: Lauf {mr[:16]} MEZ ist {age:.1f} h alt (höchstens {RUC_MAX_AGE_H:g} h)")
        icon["meta"]["meta_ruc_veraltet_h"] = round(float(age), 1)
        icon["ruc"] = None
    if icon.get("ruc"):
        comb, ends = {}, []
        for sid in d2h:
            x = icon["ruc"][sid].reindex(hours)
            use = x.notna() & (hours > tH)
            comb[sid] = pd.Series(np.where(use, x, d2h[sid].reindex(hours)), index=hours)
            if use.any():
                ends.append(hours[use].max())
        if ends:
            ruc_end = round((min(ends) - t0) / pd.Timedelta(hours=1), 1)
            if ruc_end > RUC_MAX_H:                                # ICON-D2-RUC reicht höchstens gut einen Tag: sonst hat die Schnittstelle ein anderes Modell geliefert
                print(f"   ICON-RUC verworfen: Daten reichen {ruc_end:.0f} h weit ({icon.get('ruc_modell')}), das ist nicht ICON-D2-RUC")
                ruc_end = None
            else:
                p_ruc = {k: np.where(fut, np.nan_to_num(areal_fc(comb, k)), np.nan_to_num(p_obs[k])) for k in C.RAINK}

    # Nachbarschaft: ICON-D2 an versetzten Punkten, mit denselben Angleichfaktoren; nicht im Band und nicht in der Warnwahrscheinlichkeit
    p_nb = {}
    for name, ser in (icon.get("nb") or {}).items():
        h = {sid: ser[sid] * fac.get(sid, {"faktor": 1.0})["faktor"] for sid in ser}
        p_nb[name] = {k: np.where(fut, np.nan_to_num(areal_fc(h, k)), np.nan_to_num(p_obs[k])) for k in C.RAINK}

    # Zustand: Starkregen-Einteilung und Monat für chain_fc.is_storm
    C._S.update(pm=C.storm_index({k: dict(p=p_none[k]) for k in C.RAINK}, info), month=grid.month.to_numpy())
    feats = {}
    UN._S.update(Qn=Qn, rain={k: sum(w * p_none[x] for w, x in zip(*_chain_weights(k, info))) for k in C.ORDER})
    for k in C.ORDER:
        feats[k] = UN.features_at(k, np.array([i0]))
    res, n_gerechnet = {}, 0
    T_v, T_r = U["vorhersage"]["alle"], U["regen"]["alle"]
    for target in C.ORDER:
        dn = C.DN[target]
        d = U["offset"][target]
        st = int(UN.state_class(feats[target], target)[0])
        out = {}
        ks, rep, cnt = [k for k in C.chain(target) if k in C.RAINK], {}, {}
        for name, b in base_of.items():                            # die Läufe selbst stehen zuerst in base_of, sind also immer der Vertreter
            g = (b,) + tuple(fr_key[name, k] for k in ks)
            if g in rep:
                cnt[rep[g]] += 1
                continue
            rep[g], cnt[name] = name, 1
            S = C.forecast(models, target, Qn, {k: fr_cache[fr_key[name, k]] for k in C.RAINK}, np.array([i0]), "kette_vorhersage")
            out[name] = S[target][0]
        wm = np.array([cnt[nm] for nm in out], float) / len(base_of) if varianten else None
        n_gerechnet += len(out)
        S0 = C.forecast(models, target, Qn, build_frames(p_none, Qn), np.array([i0]), "kette_regen")[target][0]
        A, H = C.A, C.H
        mem = [out[nm][A + 1:] for nm in out]
        # Kurzfristkorrektur aus der kommunalen Messstelle flussauf (kommunal_nowcast.py): hebt alle Läufe in den ersten Stunden an, wenn die
        # Messstelle deutlich steigt und das Modell zu tief liegt; sonst und bei jedem Fehler unverändert
        kn, mem0 = None, None
        if target in KN.PAIRS:
            kid, kname, kh = KN.PAIRS[target]
            try:
                kn = dict(messstelle=kname, stunden=kh, **KN.estimate(KOM_W.get(kid), hv[target]["W"], t0, kh, rc=rc[dn]))
                if kn["dw"] is not None:
                    w_now = float(RT.w_of_q(rc[dn], np.array([Qn[dn][i0]]))[0])
                    add, c = KN.lift_w(RT.w_of_q(rc[dn], np.maximum(out["ICON-D2"][A + 1:], 0)), w_now, kn["dw"], kh)
                    kn.update(dw=round(kn["dw"], 1), zuschlag_cm=round(c, 1), angewendet=bool(c >= 0.5))
                    if c >= 0.5:
                        if target in KN.CHAIN_PASS:                # auch in die Kette flussab (Sinspelt -> Prümzurlay)
                            C.UP_LIFT[target] = KN.lifter(rc[dn], add)
                        mem0 = [m.copy() for m in mem]
                        for nm, m in zip(out, mem):
                            m[:] = np.where(add > 0, KN.q_of_w(rc[dn], RT.w_of_q(rc[dn], np.maximum(m, 0)) + add), m)
                        mem = [out[nm][A + 1:] for nm in out]
                else:
                    kn["angewendet"] = False
            except Exception as e:                                 # noqa: BLE001  Zusatz: nie die Vorhersage stören
                kn = dict(messstelle=KN.PAIRS[target][1], angewendet=False, grund=f"Fehler: {e!r}"[:160])
        wet = int(Qn[dn][i0] >= UN.WET_EDGE * U["mq"][target])
        lev_of = lambda s: int(np.digitize(max(s[A], np.max(s[A + 1:])) / U["mq"][target], UN.LEVEL_EDGES)) * 2 + wet   # noqa: E731
        # Starkregenlage je Lauf (Regen 24 h vor bis 24 h nach der Ausgabezeit, Vorhersage des Laufs): dann die Starkregentabelle
        cw = _chain_weights(target, info)
        heavy_run = {nm: bool(UN.heavy_flags(sum(w * p_runs[nm][x] for w, x in zip(*cw)), np.array([i0]))[1][0]) for nm in p_runs}
        heavy0 = bool(feats[target]["hp"][0])
        tabs = [_interp(T_v[target]["q"][st * UN.NSUB + lev_of(out[nm]) + UN.NB * heavy_run[base_of[nm]]]) for nm in out]
        band = mixture(mem, tabs, d, w=wm)
        if mem0 is not None:                                       # angehoben: untere Bandhälfte nicht über dem Band ohne Anhebung (unsichere Zusatzinformation)
            nlo = band.shape[1] // 2
            band[:, :nlo] = np.minimum(band[:, :nlo], mixture(mem0, tabs, d, w=wm)[:, :nlo])
        # Läufe nach der Fehlerstatistik bereinigt (Median des Restfehlers je Lauf und Vorlauf): gleicht die Drift des Modells bei Niedrigwasser aus
        corr = {nm: np.maximum((np.maximum(m, 0) + d) * np.exp(t[:, 5]) - d, 0) for nm, m, t in zip(out, mem, tabs)}
        tab0 = _interp(T_r[target]["q"][st * UN.NSUB + lev_of(S0) + UN.NB * heavy0])
        band0 = np.maximum((np.maximum(S0[A + 1:], 0)[:, None] + d) * np.exp(tab0) - d, 0)
        mx, am, w = paths_max(mem, tabs, d, wm)
        q0 = float(Qn[dn][i0])
        thr = []
        rcv = rc[dn]
        kw = K[dn]
        th_list = ([("MH", "Meldehöhe", kw["meldehoehe"], rcv["q_meldehoehe"])] if kw["meldehoehe"] else []) + \
                  [(f"HW{x}", f"HW {x}", kw["W"][f"HW{x}"], kw["Q"][f"HQ{x}"]) for x in ("2", "10", "20", "50", "100")]
        for tid, tname, wv, qv in sorted(th_list, key=lambda z: z[2]):
            if q0 >= qv:
                thr.append(dict(id=tid, name=tname, w=wv, q=qv, now=True))
                continue
            P = exceed_mix(mem, tabs, qv, d, wm)
            P0 = UN.exceed_prob(np.maximum(S0[A + 1:], 0)[None, :], tab0[None], qv, d)[0]
            first = lambda P, lv: next((int(l + 1) for l in range(H) if round(P[l] * 20) / 20 >= lv), None)   # noqa: E731
            thr.append(dict(id=tid, name=tname, w=wv, q=qv, now=False, p=[round(float(P[l - 1]), 3) for l in (24, 48, 96, 192)],
                            p0=[round(float(P0[l - 1]), 3) for l in (24, 48, 96, 192)], ab10=first(P, 0.1), ab50=first(P, 0.5)))
        # Warnschwelle (uncert.WARN, Standard HQ10): darunter nur Einordnung, keine Warnung
        wid = "HW" + UN.warn_name(target)[2:]
        for t in thr:
            t["warn"] = t["id"] == wid
            t["info"] = t["w"] < kw["W"][wid]
        wt = next(t for t in thr if t["warn"])
        p48 = None if wt["now"] else round(wt["p"][3] * 20) / 20                      # auf 5 % gerundet wie in der Anzeige
        wstat = "über" if wt["now"] else "Warnung" if p48 >= UN.WARN_LEVELS[1] else "möglich" if p48 >= UN.WARN_LEVELS[0] else "keine"
        warn = dict(id=wid, name=wt["name"], w=wt["w"], q=wt["q"], status=wstat, p48=None if wt["now"] else wt["p"][3],
                    ab10=wt.get("ab10"), ab50=wt.get("ab50"))
        # Haltezeit: Eine Vorwarnung oder Warnung bleibt HOLD_H Stunden stehen, auch wenn die Wahrscheinlichkeit zwischendurch absackt
        # (Wiersdorf Juli 2021: eine Stunde vor dem Überschreiten 15 %, weil der Stausee die Welle zurückhielt)
        if hold is not None:
            rank = {"keine": 0, "möglich": 1, "Warnung": 2, "über": 3}
            prev = [(pd.Timestamp(a), b) for a, b in hold.get(target, []) if t0 - pd.Timedelta(hours=HOLD_H) <= pd.Timestamp(a) < t0 and b in ("möglich", "Warnung")]
            if prev and wstat in ("keine", "möglich"):
                top = max(prev, key=lambda x: (rank[x[1]], x[0]))
                if rank[top[1]] > rank[wstat]:
                    warn.update(status=top[1], gehalten=dict(seit=str(top[0]), roh=wstat, stunden=HOLD_H))
            hold[target] = [[a, b] for a, b in hold.get(target, []) if pd.Timestamp(a) >= t0 - pd.Timedelta(hours=2 * HOLD_H) and pd.Timestamp(a) != t0] + [[str(t0), wstat]]
        wq = lambda q: [round(float(x), 1) for x in RT.w_of_q(rcv, np.asarray(q))]            # noqa: E731
        hist0 = i0 - 72 * 4
        obs_hist = Qn[dn][hist0:i0 + 1]
        mx_q = wquant(mx, w, [0.1, 0.5, 0.9])
        mx_t = wquant(am.astype(float), w, [0.1, 0.5, 0.9])
        ruc = None
        if p_ruc is not None:
            sr = C.forecast(models, target, Qn, build_frames(p_ruc, Qn), np.array([i0]), "kette_vorhersage")[target][0]
            hr = bool(UN.heavy_flags(sum(w_ * p_ruc[x] for w_, x in zip(*cw)), np.array([i0]))[1][0])
            cr = np.maximum((np.maximum(sr[A + 1:], 0) + d) * np.exp(_interp(T_v[target]["q"][st * UN.NSUB + lev_of(sr) + UN.NB * hr])[:, 5]) - d, 0)
            cr = cr[:int(ruc_end * 4)]                             # die Linie endet, wo der RUC-Regen endet (danach käme nur noch ICON-D2)
            ruc = dict(q=[round(float(x), 3) for x in cr], w=wq(cr), ende_h=ruc_end, modell=icon.get("ruc_modell"),
                       regen_mm=round(float(sum(w_ * p_ruc[x][i0 + 1:i0 + 1 + int(ruc_end * 4)].sum() for w_, x in zip(*cw)) * DT), 1),
                       regen_d2_mm=round(float(sum(w_ * p_runs["ICON-D2"][x][i0 + 1:i0 + 1 + int(ruc_end * 4)].sum() for w_, x in zip(*cw)) * DT), 1))
        # Spannweite über alle Läufe und Temperaturvarianten; die Varianten selbst stehen nicht einzeln auf der Seite (Größe)
        huelle = None
        if varianten:
            alle = np.stack(list(corr.values()))
            huelle = dict(q=[[round(float(x), 3) for x in f(0)] for f in (alle.min, alle.max)], w=[wq(f(0)) for f in (alle.min, alle.max)])
        # Hauptlauf ohne Schneerechnung (aller Niederschlag als Regen, wie mit PRUEM_SCHNEE=0): nur zum Vergleich, nicht im Band und nicht in der
        # Warnwahrscheinlichkeit; nur wenn es an diesem Pegel mindestens 1 cm ausmacht
        ohne_schnee = None
        if SNOW is not None:
            so = C.forecast(models, target, Qn, build_frames(p_runs["ICON-D2"], Qn, snow=False), np.array([i0]), "kette_vorhersage")[target][0]
            co = np.maximum((np.maximum(so[A + 1:], 0) + d) * np.exp(_interp(T_v[target]["q"][st * UN.NSUB + lev_of(so) + UN.NB * heavy_run["ICON-D2"]])[:, 5]) - d, 0)
            if np.max(np.abs(np.asarray(wq(co)) - np.asarray(wq(corr["ICON-D2"])))) >= 1.0:
                ohne_schnee = dict(q=[round(float(x), 3) for x in co], w=wq(co))
        # Nachbarschaft: je Richtung Höchststand (nach der Fehlerstatistik bereinigt), Regen und Wahrscheinlichkeit der Warnschwelle in 48 h
        nb_res = None
        if p_nb:
            rows_nb = []
            for name, pn in p_nb.items():
                sn = C.forecast(models, target, Qn, build_frames(pn, Qn), np.array([i0]), "kette_vorhersage")[target][0]
                rn = sum(w_ * pn[x] for w_, x in zip(*cw))
                tn = _interp(T_v[target]["q"][st * UN.NSUB + lev_of(sn) + UN.NB * bool(UN.heavy_flags(rn, np.array([i0]))[1][0])])
                cn = np.maximum((np.maximum(sn[A + 1:], 0) + d) * np.exp(tn[:, 5]) - d, 0)
                pw = None if wt["now"] else float(UN.exceed_prob(np.maximum(sn[A + 1:], 0)[None, :], tn[None], wt["q"], d)[0][-1])
                rows_nb.append(dict(richtung=name, regen48=round(float(rn[i0 + 1:i0 + 1 + H].sum() * DT), 1), q_max=round(float(cn.max()), 3),
                                    w_max=wq([cn.max()])[0], p48=None if pw is None else round(pw, 3)))
            nb_res = dict(km=NB_KM, laeufe=rows_nb)
        # Regenschwellen: Regen in 3 bis 24 h bis zur Vorwarnung (10 %) und Warnung (50 %), dazu die größten vorhergesagten Summen
        rs = None
        if not wt["now"]:
            th = RTH.thresholds(models, target, Qn, p_none, i0, info, T_v[target]["q"], st, U["mq"][target], d, wt["q"])
            ms = {nm: RTH.max_sums(sum(w_ * p_runs[nm][x] for w_, x in zip(*cw)), i0) for nm in p_runs}
            eps_names = [nm for nm in p_runs if nm != "ICON-D2"]
            rs = dict(dauer_h=list(RTH.DURS_H), r10=[th[D]["r10"] and round(th[D]["r10"], 1) for D in RTH.DURS_H],
                      r50=[th[D]["r50"] and round(th[D]["r50"], 1) for D in RTH.DURS_H], max_mm=RTH.R_GRID[-1],
                      d2=[round(ms["ICON-D2"][D], 1) for D in RTH.DURS_H],
                      eps=[[round(float(x), 1) for x in np.quantile([ms[nm][D] for nm in eps_names], [0.1, 0.5, 0.9])] for D in RTH.DURS_H],
                      nb=[round(max(RTH.max_sums(sum(w_ * pn[x] for w_, x in zip(*cw)), i0)[D] for pn in p_nb.values()), 1) for D in RTH.DURS_H] if p_nb else None)
        res[target] = dict(
            nachbar=nb_res, regenschwellen=rs, ruc=ruc, ohne_schnee=ohne_schnee, kurz=kn, dn=dn, state=st, dry=not wet, mq=U["mq"][target], q0=q0, w0=float(RT.w_of_q(rcv, np.array([q0]))[0]), w1=float(RT.w_of_q(rcv, np.array([Qn[dn][i0 - 4]]))[0]),
            obs_q=[None if not np.isfinite(x) else round(float(x), 3) for x in obs_hist], obs_w=[None if not np.isfinite(x) else v for x, v in zip(obs_hist, wq(np.nan_to_num(obs_hist)))],
            band_q=[[round(float(x), 3) for x in band[:, j]] for j in range(band.shape[1])], band_w=[wq(band[:, j]) for j in range(band.shape[1])],
            band0_q=[[round(float(x), 3) for x in band0[:, j]] for j in range(band0.shape[1])], band0_w=[wq(band0[:, j]) for j in range(band0.shape[1])],
            runs_w={nm: wq(corr[nm]) for nm in p_runs}, runs_q={nm: [round(float(x), 3) for x in corr[nm]] for nm in p_runs},
            runs_raw_q={nm: [round(float(x), 3) for x in out[nm][A + 1:]] for nm in p_runs}, huelle=huelle, max48=dict(q=[round(float(x), 2) for x in mx_q], w=wq(mx_q), t_steps=[int(round(x)) for x in mx_t]),
            up_open=bool(feats[target]["up_open"][0]), thresholds=thr, warn=warn,
            heavy=dict(runs=int(sum(heavy_run.values())), of=len(heavy_run), past=heavy0),
            ups=[dict(dn=C.DN[u], peak=_peak_info(Qn[C.DN[u]], i0)) for u in C.UPS.get(target, [])],
            rain_area=_chain_rain(target, info, p_obs, p_runs, grid, i0))
        hvz = hv[target]
        if "W_pred" in hvz:
            res[target]["hvz"] = dict(time=hvz["W_pred_time"], **{p: [[str(t), float(v)] for t, v in s.items()] for p, s in hvz["W_pred"].items()})
    if varianten:
        print(f"   Temperaturvarianten: {len(base_of)} Rechnungen je Pegel, davon verschieden im Mittel {n_gerechnet / len(C.ORDER):.0f}")
    try:
        aus = outlook(models, hv, t0, filled, w_live, d2h, icon, info, {k: res[k]["runs_q"]["ICON-D2"] for k in res}, U["offset"], rc_all,
                      band48=res, U=U)
    except Exception as e:                                         # noqa: BLE001  Ausblick ist Zusatz: scheitert er, bleibt die 48-h-Seite
        print("   Ausblick entfällt:", repr(e))
        aus = None
    schnee = None
    if SNOW is not None:
        try:
            h48 = slice(i0 + 1, i0 + 1 + 48 * 4)
            geb = {}
            for k in C.RAINK:
                if k not in SNOW.past:
                    continue
                pr = np.nan_to_num(p_runs["ICON-D2"][k])
                eff, swe = SNOW.apply(k, pr)
                geb[k] = dict(swe=round(float(swe[i0]), 1), swe_max48=round(float(swe[h48].max()), 1), swe_48=round(float(swe[h48][-1]), 1),
                              regen48=round(float(pr[h48].sum() * DT), 1), zufluss48=round(float(np.nan_to_num(eff[h48]).sum() * DT), 1))
            # Zufluss der nächsten 48 h je Lauf, Mittel der Teilgebiete: zeigt, wie einig sich die Läufe über Schnee oder Regen sind
            zl = [float(np.mean([np.nan_to_num(SNOW.apply(k, np.nan_to_num(pr[k]), nm)[0][h48]).sum() * DT for k in geb])) for nm, pr in ((v, p_runs[b]) for v, b in base_of.items())]
            sn_prep["info"]["zufluss48_laeufe"] = [round(min(zl), 1), round(max(zl), 1)]
            sm_ = [float(np.mean([SNOW.apply(k, np.nan_to_num(pr[k]), nm)[1][h48].max() for k in geb])) for nm, pr in ((v, p_runs[b]) for v, b in base_of.items())]
            sn_prep["info"]["varianten_k"] = list(SL.VAR_K) if varianten else None
            sn_prep["info"]["schnee_laeufe"] = [sum(x >= 1.0 for x in sm_), len(sm_)]     # Läufe, in denen im Mittel mindestens 1 mm Wasser als Schnee liegt
            schnee = dict(**sn_prep["info"], gebiete=geb, mm_je_cm=SNM.RHO, gradtag=SNM.DDF)
            print("   Schneedecke (mm Wasser, jetzt / höchstens in 48 h): " + ", ".join(f"{k} {v['swe']:g}/{v['swe_max48']:g}" for k, v in geb.items()))
        except Exception as e:                                     # noqa: BLE001
            print("   Schneedecke: Angaben für die Seite entfallen:", repr(e)[:120])
    meta = dict(bodenfeuchte=sm_info, schnee=schnee, celer=cel, niveau={C.DN[k]: v for k, v in niveau.items()}, t0=str(t0), grid0=str(grid[i0 - 72 * 4]), abruf=json.loads((raw / "abruf.json").read_text(encoding="utf-8")) if (raw / "abruf.json").exists() else {},
                stationen_letzte=dict((k, str(v)) for k, v in t_obs_end.items()), stationen=live_ids, icon=icon["meta"], members=len(p_runs), members_var=len(base_of),
                gauges_last={C.DN[k]: str(hv[k]["Q"].dropna().index.max()) for k in NUM}, faktoren={k: v["faktor"] for k, v in fac.items()})
    data = dict(kommunal=read_kommunal(raw, t0), meta=meta, res=res, ausblick=aus, sim=sim_data(Qn, p_runs["ICON-D2"], i0, U["offset"]), lev=UN.LEV.tolist(), kennwerte=K, rating={g: dict(q=c["q"], w=c["w"]) for g, c in rc.items()},
                verif=_verif_summary(), check=_check_summary(), warncheck=_warn_check())
    tpl = (HERE / "live_template.html").read_text(encoding="utf-8")
    tpl = tpl.replace("/*__FC_CORE__*/", (HERE / "forecast_core.js").read_text(encoding="utf-8"))
    html = tpl.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(html, encoding="utf-8")
    if hold_file is not None:
        hold_file.write_text(json.dumps(hold, ensure_ascii=False), encoding="utf-8")
    print(f"{out_html} ({out_html.stat().st_size / 1024:.0f} kB, Ausgabe {t0} MEZ, {len(p_runs)} Läufe, {time.time() - t_start:.0f} s)")
    return data


def _interp(T: list) -> np.ndarray:
    """Fehlerquantile [gespeicherte Vorläufe, Stufen] linear auf jeden 15-min-Vorlauf 1..H (wie UQ.qAt in forecast_core.js)."""
    T = np.asarray(T)
    L = np.arange(1, C.H + 1)
    return np.stack([np.interp(L, UN.LEADS, T[:, k]) for k in range(T.shape[1])], axis=1)


def _chain_weights(k: str, info: dict) -> tuple[list[float], list[str]]:
    ks = [x for x in C.chain(k) if x in C.RAINK]
    a = np.array([info[x]["area_km2"] for x in ks])
    return list(a / a.sum()), ks


def _chain_rain(target: str, info: dict, p_obs: dict, p_runs: dict, grid: pd.DatetimeIndex, i0: int) -> dict:
    """Gebietsregen des ganzen Einzugsgebiets (flächengewichtet über die Gebiete der Kette), stündlich: 72 h gemessen, 48 h je Lauf."""
    w, ks = _chain_weights(target, info)
    def hourly(p):
        v = sum(wi * np.nan_to_num(p[x]) for wi, x in zip(w, ks))
        s = pd.Series(v, index=grid).iloc[i0 - 72 * 4 + 1:]
        return s.resample("1h", label="right", closed="right").mean()       # mm/h im Stundenmittel = mm je Stunde
    obs = hourly(p_obs)
    obs = obs[obs.index <= grid[i0]]
    runs = {nm: hourly(pr) for nm, pr in p_runs.items()}
    fut = {nm: s[s.index > grid[i0]] for nm, s in runs.items()}
    M = np.stack([v.to_numpy() for v in fut.values()])
    names = list(fut)
    cum = M.cumsum(1)
    return dict(t_obs=[str(t) for t in obs.index], obs=[round(float(x), 2) for x in obs.to_numpy()], t_fc=[str(t) for t in next(iter(fut.values())).index],
                d2=[round(float(x), 2) for x in fut["ICON-D2"].to_numpy()], q=np.round(np.quantile(M[1:], [0.1, 0.5, 0.9], axis=0), 2).tolist(),
                cum_q=np.round(np.quantile(cum[1:], [0.1, 0.5, 0.9], axis=0), 1).tolist(), cum_d2=np.round(cum[names.index("ICON-D2")], 1).tolist(),
                sum48=dict(d2=round(float(cum[names.index("ICON-D2"), -1]), 1), eps=np.round(np.quantile(cum[1:, -1], [0.1, 0.5, 0.9]), 1).tolist()))


def _peak_info(q: np.ndarray, i0: int) -> dict:
    past = q[i0 - C.A:i0 + 1]
    passed = bool(C.peak_passed(past[None, :])[0]) if np.isfinite(past).all() else False
    j = int(np.nanargmax(past))
    return dict(passed=passed, steps_ago=int(C.A - j), q=round(float(past[j]), 2))


def _verif_summary() -> dict | None:
    p = HERE / "data" / "verif" / "rain_verif.csv"
    if not p.exists():
        return None
    d = pd.read_csv(p)
    g = d[d.ort.str.startswith("Gebiet")]
    out = {}
    for lead, x in g.groupby("vorlauf"):
        out[lead] = dict(r6=round(float(x[x.summe_h == 6].r.mean()), 2), r24=round(float(x[x.summe_h == 24].r.mean()), 2),
                         hit10=round(float(x[x.summe_h == 6]["treffer>=10"].mean()), 2), fa10=round(float(x[x.summe_h == 6]["fehlalarm>=10"].mean()), 2),
                         ratio=round(float(x[x.summe_h == 24].sum_ratio.mean()), 2))
    return out


def _check_summary() -> dict | None:
    p = HERE / "data" / "uncert_band.csv"
    if not p.exists():
        return None
    b = pd.read_csv(p)
    x = b[(b.variante == "kette_vorhersage") & (b.pruefung == "cv_2004_2022") & (b.klasse == "alle")]
    return {r["pegel"]: {h: round(float(r[f"im80_{h}h"]), 3) for h in (6, 24)} for _, r in x.iterrows()} if len(x) else None


def _warn_check() -> dict | None:
    """Rückblick auf die Warnschwelle (uncert.py): je Pegel jedes Hochwasser über der Schwelle mit Vorwarnzeiten (ohne Regenvorhersage, mit
    gemessenem Regen als perfekter Vorhersage) und Fehlalarme je Stufe, 2004-2022 kreuzvalidiert."""
    pe, pp = HERE / "data" / "uncert_warn_events.csv", HERE / "data" / "uncert_warn_phases.csv"
    if not (pe.exists() and pp.exists()):
        return None
    ev, ph = pd.read_csv(pe), pd.read_csv(pp)
    ev = ev[ev.pruefung == "cv_2004_2022"]
    ph = ph[ph.pruefung == "cv_2004_2022"]
    out = {}
    for g in sorted(set(ev.pegel) | set(ph.pegel)):
        e = ev[(ev.pegel == g) & ev.variante.isin(["kette_regen", "kette_vorhersage"])]
        rows = {}
        for _, r in e.sort_values("beginn").iterrows():
            x = rows.setdefault(r.beginn, dict(beginn=r.beginn, q=round(float(r.scheitel_q), 1), thr=round(float(r.schwelle_q), 1)))
            x[r.variante] = {**{f"{a}{lv}": (None if pd.isna(r[f"{c}_{lv}_h"]) else float(r[f"{c}_{lv}_h"])) for a, c in (("v", "vorwarn"), ("e", "erste"), ("l", "letzte")) for lv in (10, 50)},
                             "pmax": None if pd.isna(r.p_max_48h) else float(r.p_max_48h)}
        fa = {}
        for (var, lev), x in ph[ph.pegel == g].groupby(["variante", "stufe"]):
            f = x[~x.treffer]
            fa[f"{var}|{lev:g}"] = dict(n=len(f), knapp=int((f.max_vs_schwelle >= 0.8).sum()))
        out[g] = dict(events=list(rows.values()), fa=fa)
    return out


def load_uncert() -> dict:
    """Fehlertabellen für den Live-Betrieb: der Auszug data/uncert_live.json (uncert.py live_tables), sonst die vollständige Datei."""
    p = HERE / "data" / "uncert_live.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return UN.live_tables(json.loads((HERE / "data" / "uncert_tables.json").read_text(encoding="utf-8")))


def latest_raw() -> Path:
    c = sorted((HERE / "data" / "live").glob("raw_*"))
    if not c:
        raise SystemExit("Keine Rohdaten: erst python live.py fetch")
    return c[-1]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="all", choices=["all", "fetch", "build"])
    ap.add_argument("raw", nargs="?", default=None)
    ap.add_argument("--out", default=str(HERE / "gui" / "live.html"))
    a = ap.parse_args()
    if a.cmd in ("all", "fetch"):
        raw = fetch()
    if a.cmd in ("all", "build"):
        build(Path(a.raw) if a.raw else (raw if a.cmd == "all" else latest_raw()), Path(a.out),
              hold_file=HERE / "data" / "live" / "warnstatus.json" if a.cmd == "all" else None)
