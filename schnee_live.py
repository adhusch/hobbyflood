"""Schneedecke im Live-Betrieb: Abruf von Temperatur und Schneehöhe und Aufbereitung für snow.Live.

Abruf (fetch, je Lauf wenige zehn kB, Datei schnee.json im Rohabruf), für die Stationen Schneifelforsthaus (04508, 653 m) und Olsdorf (01964, 328 m):
  - DWD-Tageswerte KL, aktuell: Tagesmittel, -maximum, -minimum der Temperatur und Schneehöhe am Morgen. Kommen rund zwei Tage später.
  - DWD-10-Minuten-Temperatur von heute.
  - ICON (Open-Meteo, icon_seamless) an den beiden Stationspunkten auf Stationshöhe: Temperatur und Schneehöhe, 5 Tage zurück, 8 Tage voraus.
  - ICON-D2-EPS (Open-Meteo) an denselben Punkten: Temperatur je Ensemble-Lauf, passend zum Niederschlag desselben Laufs.

Aufbereitung (prepare) auf dem 15-min-Raster des Laufs, je Teilgebiet auf dessen mittlerer Höhe (snow.ELEV):
  - Temperatur: gemessene 10-Minuten-Werte, wo vorhanden; davor die Tageswerte mit Tagesgang (wie in der Anpassung, snow.hourly_temp);
    wo beides fehlt (gestern, vorgestern, Zukunft) ICON.
  - gemessene Schneehöhe (Morgenwert, 07 Uhr MEZ) hebt den Speicher an oder leert ihn (wie in der Anpassung);
  - ICON-Schneehöhe hebt ihn nur an, und nur zwischen der letzten Messung und jetzt. In der Vorhersage rechnet allein das Modell
    (Schneefall aus der Regenvorhersage und der ICON-Temperatur, Schmelze nach Grad-Tag).
  - Temperatur je Ensemble-Lauf (temp_run, gilt nur nach t0): Mit einer gemeinsamen Temperatur wären sich alle Läufe über Schnee oder Regen einig und
    das Band fiele gerade an der Schneefallgrenze zusammen. Fehlt der Abruf, gilt die gemeinsame Temperatur.
  - Für den 7-Tage-Ausblick dasselbe mit dem Ensemble, aus dem dort der Niederschlag kommt (fetch_eps7, Läufe "EPS7 ...").
  - Temperaturvarianten (VAR_K, gerechnet in live.build): jeder Lauf zusätzlich mit verschobener Temperatur, für die Unsicherheit der
    Schneerechnung selbst (geschätzte Höhen der Teilgebiete, feste Schwelle Schnee/Regen). 150 m Höhe sind rund 1 Grad. Geschätzt, nicht angepasst.

PRUEM_SCHNEE=0 schaltet die Schneedecke im Betrieb ab (dann rechnet live.py wie vor dem 30.12.2026).
"""
from __future__ import annotations

import io
import json
import os
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import snow as SN

ON = os.environ.get("PRUEM_SCHNEE", "1") != "0"
CDC = "https://opendata.dwd.de/climate_environment/CDC/observations_germany/climate/"
POINTS = {"04508": (50.2968, 6.4194, 653.0), "01964": (49.9445, 6.3821, 328.0)}
MEZ = pd.Timedelta(hours=1)
KL_DAYS = 60
VAR_K = (-1.5, -0.75, 0.0, 0.75, 1.5)                          # Temperaturvarianten je Lauf in Grad, gleich gewichtet; 0 muss dabei sein


def _get(url: str, timeout: float = 40.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "hobbyflood (privat, stündlicher Abruf)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _produkt(raw: bytes) -> tuple[list[str], list[list[str]]]:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        name = [n for n in z.namelist() if n.startswith("produkt")][0]
        lines = z.read(name).decode("latin-1").splitlines()
    return [c.strip() for c in lines[0].split(";")], [[c.strip() for c in ln.split(";")] for ln in lines[1:] if ln.strip()]


def _num(s: str) -> float | None:
    try:
        v = float(s)
    except ValueError:
        return None
    return None if v <= -999 else v


def _eps_temp(model: str, days: int) -> dict:
    """Temperatur je Ensemble-Lauf an den beiden Stationspunkten auf Stationshöhe: Station -> hourly."""
    ids = list(POINTS)
    q = ("https://ensemble-api.open-meteo.com/v1/ensemble?latitude=" + ",".join(str(POINTS[s][0]) for s in ids) + "&longitude="
         + ",".join(str(POINTS[s][1]) for s in ids) + "&elevation=" + ",".join(str(POINTS[s][2]) for s in ids)
         + f"&hourly=temperature_2m&models={model}&past_days=0&forecast_days={days}&timezone=GMT")
    j = json.loads(_get(q))
    return {sid: x["hourly"] for sid, x in zip(ids, j if isinstance(j, list) else [j])}


def fetch_eps7(out: Path, model: str) -> str:
    """Ergänzt out/schnee.json um die Temperatur je Lauf des 7-Tage-Ensembles (model: Kennung, die auch den Niederschlag geliefert hat)."""
    f = out / "schnee.json"
    doc = json.loads(f.read_text(encoding="utf-8"))
    doc["eps7"] = dict(modell=model, stationen=_eps_temp(model, 8))
    f.write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
    return f"Temperatur 7 Tage: {len(doc['eps7']['stationen'])} von 2"


def fetch(out: Path) -> str:
    """Schreibt out/schnee.json. Jede Quelle für sich; was fehlt, fehlt (prepare kommt damit zurecht)."""
    doc: dict = dict(abgerufen_utc=datetime.now(timezone.utc).isoformat(), kl={}, tu={}, icon={})
    notes = []
    for sid in POINTS:
        try:
            head, rows = _produkt(_get(f"{CDC}daily/kl/recent/tageswerte_KL_{sid}_akt.zip"))
            ix = {c: head.index(c) for c in ("MESS_DATUM", "TMK", "TXK", "TNK", "SHK_TAG")}
            doc["kl"][sid] = [[r[ix["MESS_DATUM"]][:8]] + [_num(r[ix[c]]) for c in ("TMK", "TXK", "TNK", "SHK_TAG")] for r in rows[-KL_DAYS:]]
        except Exception as e:                                # noqa: BLE001
            notes.append(f"KL {sid}: {type(e).__name__}")
        try:
            head, rows = _produkt(_get(f"{CDC}10_minutes/air_temperature/now/10minutenwerte_TU_{sid}_now.zip"))
            it, iv = head.index("MESS_DATUM"), head.index("TT_10")
            doc["tu"][sid] = [[r[it][:12], _num(r[iv])] for r in rows]
        except Exception as e:                                # noqa: BLE001
            notes.append(f"Temperatur {sid}: {type(e).__name__}")
    try:
        ids = list(POINTS)
        q = ("https://api.open-meteo.com/v1/dwd-icon?latitude=" + ",".join(str(POINTS[s][0]) for s in ids) + "&longitude="
             + ",".join(str(POINTS[s][1]) for s in ids) + "&elevation=" + ",".join(str(POINTS[s][2]) for s in ids)
             + "&hourly=temperature_2m,snow_depth&models=icon_seamless&past_days=5&forecast_days=8&timezone=UTC")
        j = json.loads(_get(q))
        for sid, x in zip(ids, j if isinstance(j, list) else [j]):
            h = x["hourly"]
            doc["icon"][sid] = dict(time=h["time"], t=h["temperature_2m"], sh_m=h["snow_depth"])
    except Exception as e:                                    # noqa: BLE001
        notes.append(f"ICON: {type(e).__name__}")
    try:
        doc["eps"] = _eps_temp("icon_d2_eps", 3)
    except Exception as e:                                    # noqa: BLE001
        doc["eps"] = {}
        notes.append(f"Ensemble-Temperatur: {type(e).__name__}")
    (out / "schnee.json").write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
    kl = max((r[0] for v in doc["kl"].values() for r in v), default="-")
    return f"Schnee: Tageswerte bis {kl}, Temperatur heute {len(doc['tu'])} von 2, ICON {len(doc['icon'])} von 2, Ensemble {len(doc['eps'])} von 2" + (" (" + "; ".join(notes) + ")" if notes else "")


def _station_series(doc: dict, sid: str, hrs: pd.DatetimeIndex) -> tuple[np.ndarray, pd.Series, pd.Series, pd.Timestamp | None]:
    """Stundentemperatur (MEZ, Stempel = Ende), gemessene Schneehöhe je Tag (cm), ICON-Schneehöhe je Stunde (cm), letzter Tag mit Tageswert."""
    t = pd.Series(np.nan, index=hrs)
    ic = doc.get("icon", {}).get(sid)
    sh_icon = pd.Series(dtype=float)
    if ic:
        ti = pd.to_datetime(ic["time"]) + MEZ
        t = pd.Series(pd.to_numeric(pd.Series(ic["t"]), errors="coerce").to_numpy(), index=ti).reindex(hrs)
        sh_icon = pd.Series(pd.to_numeric(pd.Series(ic["sh_m"]), errors="coerce").to_numpy() * 100.0, index=ti)
    sh_obs, last_kl = pd.Series(dtype=float), None
    kl = doc.get("kl", {}).get(sid)
    if kl:
        d = pd.DataFrame(kl, columns=["d", "TMK", "TXK", "TNK", "SH"]).set_index("d")
        d.index = pd.to_datetime(d.index, format="%Y%m%d")
        d = d.apply(pd.to_numeric, errors="coerce")
        day = (hrs - pd.Timedelta(minutes=30)).floor("D")
        hod = (hrs - pd.Timedelta(minutes=30)).hour + 0.5
        x = d.reindex(day)
        cos = x["TMK"].to_numpy() + ((x["TXK"] - x["TNK"]) / 2).to_numpy() * np.cos(2 * np.pi * (hod - 15.0) / 24.0)
        t = pd.Series(np.where(np.isfinite(cos), cos, t.to_numpy()), index=hrs)
        sh_obs = d["SH"].dropna()
        last_kl = d["TMK"].dropna().index.max() if d["TMK"].notna().any() else None
    tu = doc.get("tu", {}).get(sid)
    if tu:
        s = pd.Series([v for _, v in tu], index=pd.to_datetime([a for a, _ in tu], format="%Y%m%d%H%M") + MEZ, dtype=float)
        h = s.resample("1h", label="right", closed="right").mean().reindex(hrs)
        t = pd.Series(np.where(np.isfinite(h.to_numpy()), h.to_numpy(), t.to_numpy()), index=hrs)
    return t.to_numpy(), sh_obs, sh_icon, last_kl


def _run_temps(eps: dict, prefix: str, runs: list[str], base: dict[str, np.ndarray], hrs: pd.DatetimeIndex, pos: np.ndarray, i0: int) -> tuple[dict, bool]:
    """Temperatur je Ensemble-Lauf und Gebiet auf dem Raster, dazu ob alle Läufe eine haben.
    eps: Station -> hourly wie von Open-Meteo; prefix: "EPS" oder "EPS7"; runs: Namen wie in live.build ("EPS Kontrolle", "EPS 01", ...); Läufe ohne eigene Temperatur fehlen im Ergebnis (dann gilt die gemeinsame)."""
    out, st = {}, {}
    for sid, h in eps.items():
        try:
            ti = pd.to_datetime(h["time"]) + MEZ
            st[sid] = {f"{prefix} " + ("Kontrolle" if c == "temperature_2m" else c.replace("temperature_2m_member", "")):
                       pd.Series(pd.to_numeric(pd.Series(v), errors="coerce").to_numpy(), index=ti).reindex(hrs).to_numpy()
                       for c, v in h.items() if c.startswith("temperature_2m")}
        except Exception:                                     # noqa: BLE001
            continue
    nan = np.full(len(hrs), np.nan)
    for name in runs:
        hi, lo = st.get(SN.HI[0], {}).get(name, nan), st.get(SN.LO[0], {}).get(name, nan)
        own = {k: SN.area_value(SN.ELEV[k], hi, lo)[pos] for k in base}
        # brauchbar nur, wenn der Lauf mindestens den nächsten Tag abdeckt; danach füllt snow.Live mit der gemeinsamen Temperatur auf
        if all(np.isfinite(v[i0 + 1:i0 + 1 + 24 * 4]).all() for v in own.values()):
            out[name] = own
    return out, len(out) == len(runs)


def prepare(raw: Path, grid: pd.DatetimeIndex, t0: pd.Timestamp, areas: list[str], runs: list[str] | None = None,
            runs7: list[str] | None = None, model7: str | None = None) -> dict | None:
    """Temperatur und Schneehöhen-Ziele je Teilgebiet auf dem Raster grid (MEZ). None, wenn abgeschaltet oder keine Temperatur da ist.
    runs: Namen der Ensemble-Läufe, für die eine eigene Temperatur aufbereitet wird (temp_run); runs7, model7: ebenso
    für den 7-Tage-Ausblick, nur wenn die Temperatur aus demselben Ensemble stammt wie der Niederschlag."""
    f = raw / "schnee.json"
    if not ON or not f.exists():
        return None
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    hrs = pd.date_range(grid[0].ceil("1h"), grid[-1].ceil("1h"), freq="1h")
    hi_t, hi_sh, hi_ic, hi_last = _station_series(doc, SN.HI[0], hrs)
    lo_t, lo_sh, lo_ic, _ = _station_series(doc, SN.LO[0], hrs)
    if not (np.isfinite(hi_t).any() or np.isfinite(lo_t).any()):
        return None
    pos = hrs.get_indexer(grid.ceil("1h"))
    obs_days = hi_sh.index.union(lo_sh.index)
    last_obs = obs_days.max() + pd.Timedelta(hours=7) if len(obs_days) else None
    at7 = (grid.hour == 7) & (grid.minute == 0) & (grid <= t0)
    gap = (grid <= t0) & (grid.minute == 0) & ((grid > last_obs) if last_obs is not None else True)      # nach der letzten Messung bis jetzt
    temp, target, floor = {}, {}, {}
    for k in areas:
        if k not in SN.ELEV:
            continue
        z = SN.ELEV[k]
        temp[k] = SN.area_value(z, hi_t, lo_t)[pos]
        tg = np.full(len(grid), np.nan)
        d7 = grid[at7].floor("D")
        tg[at7] = np.clip(SN.area_value(z, hi_sh.reindex(d7).to_numpy(), lo_sh.reindex(d7).to_numpy(), zero_m=250.0), 0.0, None) * SN.RHO
        fl = np.full(len(grid), np.nan)
        if len(hi_ic) or len(lo_ic):
            g = grid[gap]
            fl[gap] = np.clip(SN.area_value(z, hi_ic.reindex(g).to_numpy(), lo_ic.reindex(g).to_numpy(), zero_m=250.0), 0.0, None) * SN.RHO
        target[k], floor[k] = (tg if SN.RHO > 0 else np.full(len(grid), np.nan)), (fl if SN.RHO > 0 else np.full(len(grid), np.nan))
    i0 = int(grid.get_loc(t0))
    tu_ok = sum(bool(doc.get("tu", {}).get(s)) for s in SN_IDS)
    info = dict(tageswerte_bis=None if hi_last is None else str(hi_last.date()),
                schneehoehe_cm=None if not len(hi_sh) else dict(tag=str(hi_sh.index.max().date()), wert=float(hi_sh.iloc[-1])),
                icon_schneehoehe_cm=None if not len(hi_ic) or t0.floor("1h") not in hi_ic.index or not np.isfinite(hi_ic[t0.floor("1h")])
                else round(float(hi_ic[t0.floor("1h")]), 1),
                temperatur_jetzt={k: (None if not np.isfinite(v[i0]) else round(float(v[i0]), 1)) for k, v in temp.items()},
                temperatur_gemessen=tu_ok)
    temp_run = {}
    if runs:
        temp_run, ok = _run_temps(doc.get("eps") or {}, "EPS", runs, temp, hrs, pos, i0)
        info["temperatur_laeufe"] = dict(quelle="ICON-D2-EPS" if ok else "gemeinsam", laeufe=len(temp_run))
    e7 = doc.get("eps7") or {}
    if runs7:
        t7, ok = _run_temps(e7.get("stationen") or {}, "EPS7", runs7, temp, hrs, pos, i0) if e7.get("modell") == model7 else ({}, False)
        temp_run.update(t7)
        info["temperatur_laeufe7"] = dict(quelle=model7 if ok else "gemeinsam", laeufe=len(t7))
    return dict(temp=temp, target=target, floor=floor, info=info, temp_run=temp_run)


SN_IDS = (SN.HI[0], SN.LO[0])
