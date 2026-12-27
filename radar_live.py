"""Radarregen im Live-Betrieb: Stundensummen RADOLAN RW des DWD, zugeschnitten auf das Einzugsgebiet, als Gebietsmittel je Teilgebiet.

    python radar_live.py gewichte          data/radar/gewichte_de1200.json aus data/radar/catchments.geojson neu rechnen
    python radar_live.py test DATEI.hdf5   eine Radardatei lesen und die Gebietsmittel ausgeben

Quelle: https://opendata.dwd.de/weather/radar/radolan/rw/ (HDF5, ODIM; alle 10 min eine Datei mit der Summe der letzten 60 min, rund 50-100 kB,
48 h zurück). Raster DE1200: 1200 Zeilen x 1100 Spalten, 1 km, Polarstereographie auf dem WGS84-Ellipsoid (wahr bei 60 N, Mittelmeridian 10 O),
Zeile 0 im Norden. Genommen werden nur die Dateien zur vollen Stunde (Summe der Stunde davor, UTC).

fetch() lädt die noch fehlenden vollen Stunden und legt den Ausschnitt in den Rohabruf (radar_rw.npz: Zeitstempel, Kasten, Werte in 0,1 mm,
65535 = fehlt). Der Stand steht in data/live/radar_stand.json, damit jede Stunde nur einmal geladen wird. reihen.py macht daraus
radar_stunde_JJJJMM.csv (Gebietsmittel in mm) und radar_max_JJJJMM.csv (größte Zelle im Teilgebiet).

Das ist noch nicht Teil der Vorhersage: Die Rechnung nutzt weiter den Stationsregen. Der Radarregen wird gesammelt.
"""
from __future__ import annotations

import io
import json
import math
import re
import sys
import urllib.request
from pathlib import Path

import numpy as np

HERE = Path(__file__).parent
URL = "https://opendata.dwd.de/weather/radar/radolan/rw/"
WFILE = HERE / "data" / "radar" / "gewichte_de1200.json"
NY, NX = 1200, 1100
# +proj=stere +lat_0=90 +lat_ts=60 +lon_0=10 +a=6378137 +b=6356752.3142451802 +x_0=543196.83521776402 +y_0=3622588.8619310018
A, B_ = 6378137.0, 6356752.3142451802
X0, Y0 = 543196.83521776402, 3622588.8619310018
E = math.sqrt(1 - (B_ / A) ** 2)
NODATA = 65535
MARGIN = 5                                                    # Zellen Rand um die Teilgebiete im Ausschnitt
MAX_NEW = 48                                                  # höchstens so viele Stunden je Abruf nachholen


def _t(phi: np.ndarray) -> np.ndarray:
    s = np.sin(phi)
    return np.tan(np.pi / 4 - phi / 2) / ((1 - E * s) / (1 + E * s)) ** (E / 2)


def project(lat, lon) -> tuple[np.ndarray, np.ndarray]:
    """WGS84 -> Koordinaten der Projektion in m (x nach Osten, y nach Norden; die Mitte der Zelle oben links liegt bei 0, 0).
    Snyder, Polarstereographie auf dem Ellipsoid."""
    phi, lam = np.radians(np.asarray(lat, float)), np.radians(np.asarray(lon, float))
    phic = math.radians(60.0)
    mc = math.cos(phic) / math.sqrt(1 - (E * math.sin(phic)) ** 2)
    rho = A * mc * _t(phi) / _t(np.array(phic))
    return X0 + rho * np.sin(lam - math.radians(10.0)), Y0 - rho * np.cos(lam - math.radians(10.0))


def cell(lat, lon) -> tuple[np.ndarray, np.ndarray]:
    """Zeile (0 = Norden) und Spalte der Zelle, in der der Punkt liegt. Die Zellmitten liegen auf ganzen Kilometern: Spalte c bei x = c km,
    Zeile r bei y = -r km (geprüft an den vier Ecken, die die Datei nennt)."""
    x, y = project(lat, lon)
    return np.floor((500.0 - y) / 1000.0).astype(int), np.floor((x + 500.0) / 1000.0).astype(int)


def _inside(px: np.ndarray, py: np.ndarray, ring: np.ndarray) -> np.ndarray:
    """Punkt im Ring (Strahlverfahren), vektoriell über die Punkte."""
    x1, y1 = ring[:-1, 0], ring[:-1, 1]
    x2, y2 = ring[1:, 0], ring[1:, 1]
    inside = np.zeros(px.shape, bool)
    for a, b, c, d in zip(x1, y1, x2, y2):
        if b == d:
            continue
        hit = ((b > py) != (d > py)) & (px < (c - a) * (py - b) / (d - b) + a)
        inside ^= hit
    return inside


def make_weights(sub: int = 8) -> dict:
    """Flächenanteil jeder Rasterzelle je Teilgebiet aus den Umrissen (catchments.geojson): sub x sub Probepunkte je Zelle."""
    g = json.loads((HERE / "data" / "radar" / "catchments.geojson").read_text(encoding="utf-8"))
    polys = {}
    for f in g["features"]:
        geo = f["geometry"]
        parts = [geo["coordinates"]] if geo["type"] == "Polygon" else geo["coordinates"]
        rings = []
        for poly in parts:
            for i, ring in enumerate(poly):
                r = np.array(ring, float)
                x, y = project(r[:, 1], r[:, 0])
                rings.append((np.column_stack([x, y]), i > 0))            # (Ring in m, Loch?)
        polys[f["properties"]["key"]] = rings
    allx = np.concatenate([r[:, 0] for rs in polys.values() for r, _ in rs])
    ally = np.concatenate([r[:, 1] for rs in polys.values() for r, _ in rs])
    c0, c1 = int(np.floor((allx.min() + 500) / 1000)) - MARGIN, int(np.floor((allx.max() + 500) / 1000)) + 1 + MARGIN
    r0, r1 = int(np.floor((500 - ally.max()) / 1000)) - MARGIN, int(np.floor((500 - ally.min()) / 1000)) + 1 + MARGIN      # Zeilen von Norden, [r0, r1)
    off = (np.arange(sub) + 0.5) / sub * 1000.0 - 500.0          # Probepunkte um die Zellmitte
    out = {}
    for k, rings in polys.items():
        cells = []
        for r in range(r0, r1):
            ysub = -r * 1000.0 + off
            for c in range(c0, c1):
                px, py = np.meshgrid(c * 1000.0 + off, ysub)
                px, py = px.ravel(), py.ravel()
                ins = np.zeros(px.shape, bool)
                for ring, hole in rings:
                    if ring[:, 0].max() < px.min() or ring[:, 0].min() > px.max() or ring[:, 1].max() < py.min() or ring[:, 1].min() > py.max():
                        continue
                    m = _inside(px, py, ring)
                    ins = (ins & ~m) if hole else (ins | m)
                fr = float(ins.mean())
                if fr > 0:
                    cells.append([r - r0, c - c0, round(fr, 4)])
        out[k] = cells
    return dict(raster="DE1200 (1200 x 1100, 1 km, Zeile 0 im Norden)", box=[r0, r1, c0, c1], teilgebiete=out,
                flaeche_km2={k: round(sum(c[2] for c in v) * _cell_area(r0, r1, c0, c1), 1) for k, v in out.items()})


def _cell_area(r0: int, r1: int, c0: int, c1: int) -> float:
    """Wahre Fläche einer Zelle in km² in der Mitte des Kastens (Maßstab der Projektion; 1 km gilt bei 60 N)."""
    xm, ym = (c0 + c1) / 2 * 1000.0, -(r0 + r1) / 2 * 1000.0
    rho = math.hypot(xm - X0, ym - Y0)
    phic = math.radians(60.0)
    mc = math.cos(phic) / math.sqrt(1 - (E * math.sin(phic)) ** 2)
    tt = rho * float(_t(np.array(phic))) / (A * mc)
    phi = math.pi / 2 - 2 * math.atan(tt)
    for _ in range(6):
        s = math.sin(phi)
        phi = math.pi / 2 - 2 * math.atan(tt * ((1 - E * s) / (1 + E * s)) ** (E / 2))
    m = math.cos(phi) / math.sqrt(1 - (E * math.sin(phi)) ** 2)
    k = rho / (A * m)                                          # Längenmaßstab
    return 1.0 / (k * k)


def load_weights() -> tuple[list[int], dict[str, np.ndarray]]:
    j = json.loads(WFILE.read_text(encoding="utf-8"))
    r0, r1, c0, c1 = j["box"]
    W = {}
    for k, cells in j["teilgebiete"].items():
        w = np.zeros((r1 - r0, c1 - c0))
        for r, c, a in cells:
            w[r, c] = a
        W[k] = w
    return j["box"], W


def read_hdf5(raw: bytes, box: list[int]) -> tuple[str, np.ndarray]:
    """Eine RW-Datei -> (Ende der Stundensumme 'JJJJ-MM-TT HH:MM' UTC, Ausschnitt als uint16 in 0,1 mm, 65535 = fehlt)."""
    import h5py
    with h5py.File(io.BytesIO(raw), "r") as f:
        d = f["dataset1/data1/data"]
        if d.shape != (NY, NX):
            raise ValueError(f"unerwartetes Raster {d.shape}")
        what = f["dataset1/data1/what"].attrs
        gain, offset, nodata = float(what["gain"]), float(what["offset"]), float(what["nodata"])
        w = f["dataset1/what"].attrs
        dec = lambda v: v.decode() if isinstance(v, bytes) else str(v)       # noqa: E731
        ed, et = dec(w["enddate"]), dec(w["endtime"])
        r0, r1, c0, c1 = box
        v = d[r0:r1, c0:c1].astype(np.float64)
    out = np.where(v == nodata, NODATA, np.clip(np.round((v * gain + offset) * 10.0), 0, NODATA - 1)).astype(np.uint16)
    return f"{ed[:4]}-{ed[4:6]}-{ed[6:8]} {et[:2]}:{et[2:4]}", out


def areal(val: np.ndarray, W: dict[str, np.ndarray], min_cover: float = 0.9) -> tuple[dict[str, float], dict[str, float]]:
    """Gebietsmittel und größte Zelle (mm) je Teilgebiet aus einem Ausschnitt (uint16, 0,1 mm). Unter 90 % Abdeckung kein Wert."""
    ok = val != NODATA
    mm = np.where(ok, val, 0).astype(float) / 10.0
    mean, mx = {}, {}
    for k, w in W.items():
        den = float((ok * w).sum())
        if den < min_cover * float(w.sum()):
            continue
        mean[k] = round(float((mm * w).sum()) / den, 2)
        sel = ok & (w > 0.05 * w.max())
        mx[k] = round(float(mm[sel].max()), 1) if sel.any() else None
    return mean, mx


def _get(url: str, timeout: float = 40.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "hobbyflood (privat, stündlicher Abruf)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch(out: Path, state_file: Path) -> str:
    """Fehlende volle Stunden laden und als radar_rw.npz in den Rohabruf out legen. Gibt eine Zeile fürs Protokoll zurück."""
    box, _ = load_weights()
    try:
        st = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    names = sorted(set(re.findall(r"raa01-rw_10000-(\d{10})-dwd---bin\.hdf5", _get(URL).decode("latin-1"))))
    todo = [n for n in names if n.endswith("00") and n > st.get("bis", "")][-MAX_NEW:]
    stamps, cubes = [], []
    for n in todo:
        try:
            t, v = read_hdf5(_get(f"{URL}raa01-rw_10000-{n}-dwd---bin.hdf5"), box)
        except Exception as e:                                # noqa: BLE001  eine fehlende Stunde darf den Rest nicht aufhalten
            print(f"   Radar {n}: {type(e).__name__}: {str(e)[:100]}")
            break                                             # beim nächsten Lauf ab hier weiter
        stamps.append(t)
        cubes.append(v)
        st["bis"] = n
    if not stamps:
        return "Radar: nichts Neues"
    np.savez_compressed(out / "radar_rw.npz", zeit=np.array(stamps), box=np.array(box), werte=np.stack(cubes))
    tmp = state_file.with_name(state_file.name + ".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    tmp.replace(state_file)
    return f"Radar: {len(stamps)} Stunde(n) bis {stamps[-1]} UTC"


def read_npz(raw: bytes) -> tuple[list[str], np.ndarray, list[int]]:
    with np.load(io.BytesIO(raw), allow_pickle=False) as z:
        return [str(s) for s in z["zeit"]], z["werte"], [int(x) for x in z["box"]]


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "gewichte":
        j = make_weights()
        WFILE.write_text(json.dumps(j, separators=(",", ":")), encoding="utf-8")
        print(j["box"], j["flaeche_km2"])
    elif len(sys.argv) >= 3 and sys.argv[1] == "test":
        box, W = load_weights()
        t, v = read_hdf5(Path(sys.argv[2]).read_bytes(), box)
        print(t, *areal(v, W))
    else:
        print(__doc__)
