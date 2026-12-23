"""Schneedecke je Teilgebiet: macht aus dem Gebietsniederschlag (mm je Stunde) den Wasserzufluss zum Boden (Regen + Schmelze).

Grad-Tag-Verfahren, stündlich:
    Niederschlag bei T < T_SNOW fällt als Schnee in den Speicher (Wasseräquivalent, mm), sonst als Regen;
    Schmelze = (DDF / 24 + RAIN_F * Regen) * max(T - T_MELT, 0) mm/h, höchstens der Speicher (Regen auf Schnee schmilzt schneller).
Temperatur: Tagesmittel, -minimum und -maximum der DWD-Stationen Schneifelforsthaus (04508, 653 m) und Olsdorf (01964, 328 m) aus den Tageswerten KL
(data/tag/kl/, nicht im Repo), Tagesgang als Kosinus mit Maximum um 15 Uhr MEZ, Höhe linear zwischen und über die beiden Stationen hinaus auf die
mittlere Höhe des Teilgebiets (ELEV, geschätzt aus der Karte, kein Geländemodell).

Eingeschaltet mit PRUEM_SNOW=1 (rain_fit.rain_frames). Parameter über PRUEM_SNOW_DDF, PRUEM_SNOW_TS, PRUEM_SNOW_RF.
"""
from __future__ import annotations

import glob
import io
import os
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).parent
KL = HERE / "data" / "tag" / "kl"
ON = os.environ.get("PRUEM_SNOW", "0") == "1"
DDF = float(os.environ.get("PRUEM_SNOW_DDF", "3.0"))          # mm je Grad und Tag
T_SNOW = float(os.environ.get("PRUEM_SNOW_TS", "0.5"))        # darunter fällt Schnee
T_MELT = 0.0
RHO = float(os.environ.get("PRUEM_SNOW_RHO", "2.0"))            # mm Wasser je cm gemessener Schneehöhe (Dichte 0,2); 0 = Schneehöhe nicht nutzen
RAIN_F = float(os.environ.get("PRUEM_SNOW_RF", "0.0125"))     # zusätzliche Schmelze je mm Regen und Grad (Wärme des Regens: 1/80)
HI, LO = ("04508", 653.0), ("01964", 328.0)
# mittlere Höhe der Teilgebiete in m (geschätzt)
ELEV = {"P2": 560.0, "GI": 490.0, "SI": 470.0, "EC": 480.0, "SE": 420.0, "PZ": 340.0, "AL": 330.0}

_T: dict = {}


def read_kl(sid: str) -> pd.DataFrame:
    parts = []
    for f in sorted(glob.glob(str(KL / f"tageswerte_KL_{sid}_*.zip"))):
        z = zipfile.ZipFile(f)
        n = [x for x in z.namelist() if x.startswith("produkt")][0]
        d = pd.read_csv(io.BytesIO(z.read(n)), sep=";", skipinitialspace=True, na_values=[-999])
        d.columns = [c.strip() for c in d.columns]
        d.index = pd.to_datetime(d["MESS_DATUM"].astype(str))
        parts.append(d[["TMK", "TXK", "TNK", "SHK_TAG", "RSK"]])
    d = pd.concat(parts).sort_index()
    return d[~d.index.duplicated(keep="first")]


LAPSE = -0.006                                                # K je m, wenn nur eine der beiden Stationen meldet


def _days() -> tuple[pd.DataFrame, pd.DataFrame]:
    if "d" not in _T:
        _T["d"] = (read_kl(HI[0]), read_kl(LO[0]))
    return _T["d"]


def hourly_temp(elev: float) -> pd.Series:
    """Stundentemperatur (Stempel = Ende der Stunde, MEZ) auf der Höhe elev. Fehlt eine Station, die andere mit festem Höhengradienten."""
    a, b = _days()
    idx = a.index.union(b.index)
    a, b = a.reindex(idx), b.reindex(idx)
    w = (elev - LO[1]) / (HI[1] - LO[1])
    day = {}
    for c in ("TMK", "TXK", "TNK"):
        both = b[c] + w * (a[c] - b[c])
        day[c] = both.where(both.notna(), (a[c] + LAPSE * (elev - HI[1])).where(a[c].notna(), b[c] + LAPSE * (elev - LO[1])))
    day = pd.DataFrame(day).interpolate(limit=3)
    hrs = pd.date_range(idx.min() + pd.Timedelta(hours=1), idx.max() + pd.Timedelta(hours=24), freq="1h")
    d = day.reindex((hrs - pd.Timedelta(minutes=30)).floor("D"))
    hod = (hrs - pd.Timedelta(minutes=30)).hour + 0.5
    amp = ((d["TXK"] - d["TNK"]) / 2).to_numpy()
    return pd.Series(d["TMK"].to_numpy() + amp * np.cos(2 * np.pi * (hod - 15.0) / 24.0), index=hrs)


def depth_target(elev: float, index: pd.DatetimeIndex) -> np.ndarray:
    """Wasseräquivalent aus der gemessenen Schneehöhe (cm, Morgenwert) auf der Höhe elev, nur zur Messstunde 07 Uhr MEZ, sonst NaN.
    Zwischen Olsdorf und Schneifelforsthaus linear in der Höhe; meldet Olsdorf nicht, Anteil nach der Höhe (0 auf 250 m)."""
    a, b = _days()
    idx = a.index.union(b.index)
    hi, lo = a["SHK_TAG"].reindex(idx), b["SHK_TAG"].reindex(idx)
    w = (elev - LO[1]) / (HI[1] - LO[1])
    both = lo + w * (hi - lo)
    only = hi * np.clip((elev - 250.0) / (HI[1] - 250.0), 0.0, 1.5)
    cm = both.where(both.notna(), only).clip(lower=0.0)
    out = np.full(len(index), np.nan)
    at7 = index.hour == 7
    out[at7] = (cm.reindex(index[at7].floor("D")).to_numpy()) * RHO
    return out


def run(p: np.ndarray, t: np.ndarray, ddf: float = DDF, t_snow: float = T_SNOW, rain_f: float = RAIN_F,
        target: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Zufluss (mm/h) und Wasseräquivalent der Schneedecke (mm) aus Niederschlag p (mm/h) und Temperatur t. Fehlwerte: p bleibt NaN, Speicher bleibt.
    target: gemessenes Wasseräquivalent zur Messstunde (sonst NaN). Liegt mehr Schnee als gerechnet, wird der Speicher angehoben (Regenmesser fangen
    Schnee schlecht); liegt keiner mehr, wird er geleert. Abgesenkt wird sonst nicht (die Dichte ist nur geschätzt)."""
    out, swe = np.empty_like(p), np.empty_like(p)
    s = 0.0
    for i in range(len(p)):
        pi, ti = p[i], t[i]
        if target is not None and np.isfinite(target[i]):
            s = 0.0 if target[i] <= 0.0 else max(s, target[i])
        if not np.isfinite(pi) or not np.isfinite(ti):
            out[i], swe[i] = pi, s
            continue
        rain = pi if ti >= t_snow else 0.0
        s += pi - rain
        melt = min(s, (ddf / 24.0 + rain_f * rain) * max(ti - T_MELT, 0.0))
        s -= melt
        out[i], swe[i] = rain + melt, s
    return out, swe


def _both(h: pd.Series, key: str, **kw) -> tuple[np.ndarray, np.ndarray]:
    t = hourly_temp(ELEV[key]).reindex(h.index)
    tg = depth_target(ELEV[key], h.index) if RHO > 0 else None
    return run(h.to_numpy(dtype=float), t.to_numpy(dtype=float), target=tg, **kw)


def apply(h: pd.Series, key: str, **kw) -> pd.Series:
    """Stundenreihe des Gebietsniederschlags -> Zufluss mit Schneedecke. Ohne Temperaturdaten unverändert."""
    return pd.Series(_both(h, key, **kw)[0], index=h.index)


def swe_series(h: pd.Series, key: str, **kw) -> pd.Series:
    return pd.Series(_both(h, key, **kw)[1], index=h.index)
