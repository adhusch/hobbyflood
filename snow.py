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
        target: np.ndarray | None = None, dt_h: float = 1.0, s0: float = 0.0, floor: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Zufluss (mm/h) und Wasseräquivalent der Schneedecke (mm) aus Niederschlag p (mm/h) und Temperatur t auf einem Raster mit Schritt dt_h.
    Fehlwerte: p bleibt wie es ist, der Speicher bleibt. s0: Speicher zu Beginn.
    target: gemessenes Wasseräquivalent zur Messstunde (sonst NaN). Liegt mehr Schnee als gerechnet, wird der Speicher angehoben (Regenmesser fangen
    Schnee schlecht); liegt keiner mehr, wird er geleert. Abgesenkt wird sonst nicht (die Dichte ist nur geschätzt).
    floor: wie target, hebt aber nur an und leert nie (Schneehöhe aus dem Wettermodell, wo noch keine Messung vorliegt)."""
    out, swe = np.empty(len(p)), np.empty(len(p))
    s = float(s0)
    for i in range(len(p)):
        pi, ti = p[i], t[i]
        if target is not None and np.isfinite(target[i]):
            s = 0.0 if target[i] <= 0.0 else max(s, target[i])
        if floor is not None and np.isfinite(floor[i]) and floor[i] > s:
            s = float(floor[i])
        if not np.isfinite(pi) or not np.isfinite(ti):
            out[i], swe[i] = pi, s
            continue
        rain = pi if ti >= t_snow else 0.0
        s += (pi - rain) * dt_h
        melt = min(s / dt_h, (ddf / 24.0 + rain_f * rain) * max(ti - T_MELT, 0.0))     # mm/h
        s -= melt * dt_h
        out[i], swe[i] = rain + melt, s
    return out, swe


def area_value(elev: float, hi, lo, zero_m: float | None = None):
    """Wert auf der Höhe elev aus den Werten der oberen (Schneifelforsthaus) und unteren Station (Olsdorf): linear in der Höhe. Fehlt eine,
    die andere: Temperatur mit festem Gradienten (zero_m None), Schneehöhe anteilig nach der Höhe (0 auf zero_m)."""
    hi, lo = np.asarray(hi, float), np.asarray(lo, float)
    w = (elev - LO[1]) / (HI[1] - LO[1])
    both = lo + w * (hi - lo)
    if zero_m is None:
        one = np.where(np.isfinite(hi), hi + LAPSE * (elev - HI[1]), lo + LAPSE * (elev - LO[1]))
    else:
        one = hi * np.clip((elev - zero_m) / (HI[1] - zero_m), 0.0, 1.5)
    return np.where(np.isfinite(both), both, one)


class Live:
    """Schneedecke im Live-Betrieb auf dem 15-min-Raster eines Laufs. Die Vergangenheit (gemessener Regen bis t0) wird einmal gerechnet;
    jede Regenvorhersage setzt ab t0 mit dem Speicher von t0 fort."""

    def __init__(self, i0: int, dt_h: float, temp: dict[str, np.ndarray], target: dict[str, np.ndarray], floor: dict[str, np.ndarray],
                 p_obs: dict[str, np.ndarray], temp_run: dict[str, dict[str, np.ndarray]] | None = None) -> None:
        """temp_run: Name des Laufs -> Gebiet -> Temperatur, gilt nur nach t0 (die Vergangenheit ist für alle Läufe gleich)."""
        self.temp_run = temp_run or {}
        self.i0, self.dt, self.temp, self.target, self.floor = i0, dt_h, temp, target, floor
        self.past, self.swe_past, self.p_obs = {}, {}, {}
        self._cache: dict = {}
        for k, p in p_obs.items():
            if k not in temp:
                continue
            n = i0 + 1
            self.p_obs[k] = np.nan_to_num(np.asarray(p[:n], float))
            self.past[k], self.swe_past[k] = run(self.p_obs[k], temp[k][:n], target=target[k][:n], floor=floor[k][:n], dt_h=dt_h)

    def shifted(self, run_name: str, d: float) -> dict[str, np.ndarray]:
        """Temperatur eines Laufs je Gebiet, nach t0 um d Grad verschoben (Variante der Schneerechnung, für temp_run)."""
        out = {}
        for k in self.past:
            t = self._temp(k, run_name).copy()
            t[self.i0 + 1:] += d
            out[k] = t
        return out

    def _temp(self, k: str, run_name: str | None) -> np.ndarray:
        """Temperatur für Gebiet k: bis t0 die gemeinsame Reihe, danach die des Laufs, soweit er eine hat."""
        own = self.temp_run.get(run_name, {}).get(k) if run_name is not None else None
        if own is None:
            return self.temp[k]
        t, n = self.temp[k].copy(), self.i0 + 1
        t[n:] = np.where(np.isfinite(own[n:]), own[n:], t[n:])
        return t

    def apply(self, k: str, v: np.ndarray, run_name: str | None = None) -> tuple[np.ndarray, np.ndarray]:
        """Regen (mm/h) eines Laufs für Gebiet k -> (Zufluss, Wasseräquivalent). Ohne Temperatur für k unverändert.
        run_name: Lauf, dessen eigene Temperatur ab t0 gilt (temp_run); ohne Angabe oder ohne eigene Temperatur die gemeinsame."""
        v = np.asarray(v, float)
        if k not in self.past:
            return v, np.zeros(len(v))
        run_name = run_name if run_name in self.temp_run else None
        key = (k, run_name, len(v), hash(v.tobytes()))                      # dieselbe Regenreihe kommt je Lauf vielfach (je Zielpegel)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        res = self._apply(k, v, self._temp(k, run_name))
        if len(self._cache) < 4000:
            self._cache[key] = res
        return res

    def inflow(self, k: str, v: np.ndarray, run_name: str | None = None, d: float = 0.0) -> np.ndarray:
        """Zufluss wie apply, Temperatur nach t0 um d Grad verschoben, ohne Zwischenspeicher (viele lange Läufe im Ausblick)."""
        v = np.asarray(v, float)
        if k not in self.past:
            return v
        t = self._temp(k, run_name if run_name in self.temp_run else None).copy()
        t[self.i0 + 1:] += d
        return self._apply(k, v, t)[0]

    def _apply(self, k: str, v: np.ndarray, t: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        n = self.i0 + 1
        if len(v) > len(t):
            t = np.concatenate([t, np.full(len(v) - len(t), np.nan)])
        if len(v) >= n and np.array_equal(np.nan_to_num(v[:n]), self.p_obs[k]):
            fut, swe = run(v[n:], t[n:len(v)], dt_h=self.dt, s0=float(self.swe_past[k][-1]))      # nach t0 ohne Messung: nur Modell
            return np.concatenate([self.past[k], fut]), np.concatenate([self.swe_past[k], swe])
        tg, fl = self.target[k], self.floor[k]                    # Lauf mit anderer Vergangenheit: ganz rechnen
        m = min(len(v), len(tg))
        tg2, fl2 = np.full(len(v), np.nan), np.full(len(v), np.nan)
        tg2[:min(m, n)], fl2[:min(m, n)] = tg[:min(m, n)], fl[:min(m, n)]
        return run(v, t[:len(v)], target=tg2, floor=fl2, dt_h=self.dt)


def _both(h: pd.Series, key: str, **kw) -> tuple[np.ndarray, np.ndarray]:
    t = hourly_temp(ELEV[key]).reindex(h.index)
    tg = depth_target(ELEV[key], h.index) if RHO > 0 else None
    return run(h.to_numpy(dtype=float), t.to_numpy(dtype=float), target=tg, **kw)


def apply(h: pd.Series, key: str, **kw) -> pd.Series:
    """Stundenreihe des Gebietsniederschlags -> Zufluss mit Schneedecke. Ohne Temperaturdaten unverändert."""
    return pd.Series(_both(h, key, **kw)[0], index=h.index)


def swe_series(h: pd.Series, key: str, **kw) -> pd.Series:
    return pd.Series(_both(h, key, **kw)[1], index=h.index)
