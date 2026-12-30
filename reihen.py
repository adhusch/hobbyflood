"""Zeitreihenarchiv der Live-Daten: zieht aus jedem Rohabruf nur die Werte selbst und hängt sie an Monatsdateien an.

    python reihen.py run [--max-archive 4]    neue Rohabrufe einarbeiten, dazu höchstens so viele ältere Tagesarchive nachfüllen
    python reihen.py liste                    Dateien mit Zeilenzahl, Zeitraum und Größe

Jeder Rohabruf (data/live/raw_*, 2,2 MB) ist ein Komplettabzug: Pegelverlauf der letzten fünf Tage, 500 Tage Stundenregen je Station, alle
ICON-Läufe. Neu sind je Lauf nur wenige Werte. Hier steht jeder Wert einmal, in data/live/reihen/ als CSV je Monat (Zeit in UTC):

    pegel_w_JJJJMM.csv        Wasserstand der acht Landespegel, cm, 15 min (Spalten = Messstellennummer, Namen in stationen.csv)
    pegel_q_JJJJMM.csv        Abfluss der acht Landespegel, m³/s, 15 min
    kommunal_w_JJJJMM.csv     Wasserstand der kommunalen Messstellen und des Stausees Bitburg, cm, 15 min (ungeprüfte Rohdaten der Betreiber)
    regen_stunde_JJJJMM.csv   DWD-Stundenwerte Niederschlag, mm, Zeitstempel wie in der DWD-Datei (Spalten = Stationskennung)
    regen_10min_JJJJMM.csv    DWD-10-Minuten-Werte Niederschlag, mm
    hvz_vorhersage_JJJJMM.csv amtliche Vorhersage der Hochwasservorhersagezentrale je Ausgabe (p10 bis p90), nur wo veröffentlicht
    icon_d2_JJJJMM.csv        ICON-D2-Regenvorhersage je Modelllauf an den neun Stationspunkten, mm je Stunde, ab Laufbeginn
    icon_ruc_JJJJMM.csv       ICON-RUC ebenso (stündliche Läufe)
    bodenfeuchte_JJJJMM.csv   Bodenfeuchte je Teilgebiet, % nutzbare Feldkapazität (DWD, 0-60 cm unter Gras), täglich
    radar_stunde_JJJJMM.csv   Radarregen (DWD RADOLAN RW) als Gebietsmittel je Teilgebiet, mm je Stunde, Zeit = Ende der Stunde
    radar_max_JJJJMM.csv      größte Radarzelle (1 km) im Teilgebiet, mm je Stunde
    schnee_tag_JJJJMM.csv     Tagesmittel der Temperatur und Schneehöhe am Morgen (cm) der DWD-Stationen Schneifelforsthaus und Olsdorf
    stationen.csv             Kennung, Name, Art

Nicht enthalten: die Ensembles (ICON-D2-EPS, 7-Tage-Ensemble), ICON-EU/global und die Nachbarschaftsläufe. Sie sind je Lauf einige hunderttausend
Werte und bleiben vollständig in den Tagesarchiven der Rohabrufe (archiv.py), aus denen sich auch dieses Archiv neu aufbauen lässt.

Regeln: Meldet ein späterer Abruf für denselben Zeitpunkt einen anderen Wert (Nachkorrektur der Messstelle), gilt der spätere. Beim Nachfüllen
älterer Tagesarchive bleibt dagegen stehen, was schon da ist. Geschrieben wird in eine Zwischendatei und dann umbenannt. Der Stand steht in
data/live/reihen/stand.json.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tarfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

HERE = Path(__file__).parent
LIVE = HERE / "data" / "live"
PEGEL = {"26280050": "Prüm 2", "26280300": "Echtershausen", "26280402": "Wiersdorf", "26280504": "Prümzurlay", "26280650": "Sinspelt",
         "26280708": "Giesdorf", "26280800": "Seffern", "26280854": "Alsdorf-Oberecken"}
KOMMUNAL = {"1034232010": "Hermespand", "1034232020": "Niederprüm", "1034232030": "Niedermehlen", "1034232040": "Pittenbach",
            "1034232050": "Habscheid", "1034232060": "Kinzenburg", "1034232070": "Mauel", "1034232080": "Merkeshausen", "1034232090": "Brecht",
            "1034232100": "Bettingen", "1034232110": "Holsthum Prüm", "1034232120": "Neurath / Arzfeld", "1034232130": "Neuerburg",
            "1034232140": "Sinspelt Gemeindehaus", "1034232150": "Enzen", "1034232160": "Holsthum Schloss", "1034232240": "Rommersheim",
            "1034232250": "Nimsreuland", "1034232260": "Rittersdorf", "1034232270": "Dockendorf", "26280366": "Stausee Bitburg"}
# Tabelle -> Schlüsselspalten (die erste bestimmt den Monat der Datei)
KEYS = {"pegel_w": ["zeit_utc"], "pegel_q": ["zeit_utc"], "kommunal_w": ["zeit_utc"], "regen_stunde": ["zeit_utc"], "regen_10min": ["zeit_utc"],
        "hvz_vorhersage": ["ausgabe_utc", "pegel", "groesse", "zeit_utc"], "icon_d2": ["lauf_utc", "zeit_utc"], "icon_ruc": ["lauf_utc", "zeit_utc"], "bodenfeuchte": ["datum"],
        "radar_stunde": ["zeit_utc"], "radar_max": ["zeit_utc"], "schnee_tag": ["datum"]}
RAIN_DAYS = 10                                                # Stundenregen: je Abruf nur die letzten Tage (die Datei reicht 500 Tage zurück)
FMT = "%Y-%m-%d %H:%M"


def _t(s: str) -> str:
    """'2026-12-24T20:30:00Z' oder '2026-12-24T20:30' -> '2026-12-24 20:30'"""
    return s[:10] + " " + s[11:16]


class Rows:
    """Sammelt Werte: Tabelle -> Schlüssel -> Spalte -> Wert. Ein späterer Eintrag überschreibt."""

    def __init__(self) -> None:
        self.t: dict[str, dict[tuple, dict[str, object]]] = {k: {} for k in KEYS}
        self.stations: dict[str, tuple[str, str]] = {}

    def put(self, table: str, key: tuple, col: str, val) -> None:
        if val is None:
            return
        self.t[table].setdefault(key, {})[col] = val


def _series(rows: Rows, table: str, col: str, block: dict | None) -> None:
    for m in (block or {}).get("measurements") or []:
        if m.get("y") is not None and m.get("x"):
            rows.put(table, (_t(m["x"]),), col, m["y"])


def _hvz(rows: Rows, raw: bytes) -> None:
    j = json.loads(raw)
    for num, p in (j.get("pegel") or {}).items():
        rows.stations[num] = (PEGEL.get(num, ""), "Landespegel")
        _series(rows, "pegel_w", num, p.get("W"))
        _series(rows, "pegel_q", num, p.get("Q"))
        for kind in ("W", "Q"):
            pr = (p.get(kind) or {}).get("predictions")
            if not pr or not pr.get("time"):
                continue
            for q, vals in pr.items():
                if not (q.startswith("p") and isinstance(vals, list)):
                    continue
                for m in vals:
                    if m.get("y") is not None:
                        rows.put("hvz_vorhersage", (_t(pr["time"]), num, kind, _t(m["x"])), q, m["y"])
    for num, p in (j.get("kommunal") or {}).items():
        rows.stations[num] = (KOMMUNAL.get(num, ""), "Stausee" if num == "26280366" else "kommunal")
        _series(rows, "kommunal_w", num, p.get("W"))


def _dwd(raw: bytes) -> tuple[list[str], list[list[str]]]:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        name = [n for n in z.namelist() if n.startswith("produkt")][0]
        lines = z.read(name).decode("latin-1").splitlines()
    head = [c.strip() for c in lines[0].split(";")]
    return head, [[c.strip() for c in ln.split(";")] for ln in lines[1:] if ln.strip()]


def _rain(rows: Rows, name: str, raw: bytes, since: str | None) -> None:
    """name: stundenwerte_RR_<id>_akt.zip oder 10minutenwerte_nieder_<id>_now.zip"""
    sid = name.split("_")[2]
    hourly = name.startswith("stundenwerte")
    head, data = _dwd(raw)
    ic, it = head.index("R1" if hourly else "RWS_10"), head.index("MESS_DATUM")
    rows.stations.setdefault(sid, ("", "DWD-Regenstation"))
    for r in data:
        d = r[it]
        t = f"{d[:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12] if len(d) >= 12 else '00'}"
        if since is not None and t < since:
            continue
        try:
            v = float(r[ic])
        except ValueError:
            continue
        if v >= 0:
            rows.put("regen_stunde" if hourly else "regen_10min", (t,), sid, v)


def _icon(rows: Rows, raw: bytes) -> None:
    j = json.loads(raw)
    ids = [s[0] for s in j.get("stationen") or []]
    for s in j.get("stationen") or []:                         # Lage der Stationspunkte (Name gibt es im Abruf nicht)
        if len(s) >= 3:
            rows.stations[s[0]] = (f"{s[1]:.4f} N, {s[2]:.4f} O", "DWD-Regenstation / ICON-Punkt")
    d = j.get("data") or {}
    for table, key, meta in (("icon_d2", "icon_d2", "meta_d2"), ("icon_ruc", "icon_ruc", "meta_ruc")):
        blocks, init = d.get(key), (d.get(meta) or {}).get("last_run_initialisation_time")
        if not isinstance(blocks, list) or not init or len(blocks) != len(ids):
            continue
        run = datetime.fromtimestamp(init, timezone.utc).strftime(FMT)
        for sid, b in zip(ids, blocks):
            h = (b or {}).get("hourly") or {}
            for t, v in zip(h.get("time") or [], h.get("precipitation") or []):
                tt = _t(t)
                if tt >= run and v is not None:
                    rows.put(table, (run, tt), sid, v)


def _soil(rows: Rows, raw: bytes) -> None:
    """bodenfeuchte.csv: Datum x Teilgebiet, % nutzbare Feldkapazität (0-60 cm unter Gras, DWD)"""
    lines = raw.decode("utf-8").splitlines()
    cols = lines[0].split(",")[1:]
    for ln in lines[1:]:
        p = ln.split(",")
        if len(p) != len(cols) + 1 or len(p[0]) < 10:
            continue
        for c, v in zip(cols, p[1:]):
            try:
                rows.put("bodenfeuchte", (p[0][:10],), c, float(v))
            except ValueError:
                pass


def _snow(rows: Rows, raw: bytes) -> None:
    """schnee.json (schnee_live.py): Tageswerte der DWD-Stationen -> Tagesmittel der Temperatur (°C) und Schneehöhe am Morgen (cm)."""
    for sid, days in (json.loads(raw).get("kl") or {}).items():
        for d, tmk, _, _, sh in days:
            key = (f"{d[:4]}-{d[4:6]}-{d[6:8]}",)
            rows.put("schnee_tag", key, f"{sid}_temperatur", tmk)
            rows.put("schnee_tag", key, f"{sid}_schneehoehe", sh)


_RW: dict = {}


def _radar(rows: Rows, raw: bytes) -> None:
    """radar_rw.npz (radar_live.py): Ausschnitte der Stundensummen -> Gebietsmittel und größte Zelle je Teilgebiet, mm. Zeit = Ende der Stunde, UTC."""
    import radar_live as RL
    if "w" not in _RW:
        _RW["box"], _RW["w"] = RL.load_weights()
    stamps, cube, box = RL.read_npz(raw)
    if box != _RW["box"]:
        raise ValueError(f"Ausschnitt {box} passt nicht zu den Gewichten {_RW['box']}")
    for t, v in zip(stamps, cube):
        mean, mx = RL.areal(v, _RW["w"])
        for k, x in mean.items():
            rows.put("radar_stunde", (t,), k, x)
        for k, x in mx.items():
            rows.put("radar_max", (t,), k, x)


def collect(rows: Rows, read, names: list[str], stamp: str, full_rain: bool = False, hourly_rain: bool = True) -> None:
    """Einen Rohabruf einsammeln. read(name) -> bytes; names = Dateien des Abrufs (relativ); stamp = 'JJJJMMTTTHHMMZ' aus dem Ordnernamen."""
    try:
        t0 = datetime.strptime(stamp, "%Y%m%dT%H%MZ")
    except ValueError:
        t0 = None
    since = None if (full_rain or t0 is None) else (t0 - timedelta(days=RAIN_DAYS)).strftime(FMT)
    for n in names:
        base = n.rsplit("/", 1)[-1]
        try:
            if base == "hvz.json":
                _hvz(rows, read(n))
            elif base == "icon.json":
                _icon(rows, read(n))
            elif base == "schnee.json":
                _snow(rows, read(n))
            elif base == "radar_rw.npz":
                _radar(rows, read(n))
            elif base == "bodenfeuchte.csv":
                _soil(rows, read(n))
            elif base.startswith("stundenwerte_RR_") and base.endswith(".zip"):
                if hourly_rain:
                    _rain(rows, base, read(n), since)
            elif base.startswith("10minutenwerte_nieder_") and base.endswith(".zip"):
                _rain(rows, base, read(n), None)
        except (ValueError, KeyError, IndexError, zipfile.BadZipFile, OSError) as e:     # eine kaputte Datei darf den Lauf nicht anhalten
            print(f"[reihen] {stamp}/{base}: {type(e).__name__}: {e}", file=sys.stderr)


def _read_csv(p: Path, keys: list[str]) -> pd.DataFrame:
    return pd.read_csv(p, dtype={k: str for k in keys}).set_index(keys)


def merge(rows: Rows, out: Path, keep_existing: bool = False) -> int:
    """Gesammelte Werte in die Monatsdateien einarbeiten. keep_existing: Vorhandenes gilt (Nachfüllen). Gibt die Zahl geänderter Dateien zurück."""
    out.mkdir(parents=True, exist_ok=True)
    n = 0
    for table, data in rows.t.items():
        if not data:
            continue
        keys = KEYS[table]
        by_month: dict[str, dict] = {}
        for k, v in data.items():
            by_month.setdefault(k[0][:4] + k[0][5:7], {})[k] = v
        for month, part in by_month.items():
            new = pd.DataFrame.from_dict(part, orient="index")
            new.index = pd.MultiIndex.from_tuples(new.index, names=keys) if len(keys) > 1 else pd.Index([k[0] for k in new.index], name=keys[0])
            f = out / f"{table}_{month}.csv"
            if f.exists():
                old = _read_csv(f, keys)
                both = old.combine_first(new) if keep_existing else new.combine_first(old)
                both = both[[*old.columns, *[c for c in new.columns if c not in old.columns]]]
                if both.shape == old.shape and both.equals(old.reindex(both.index)[both.columns]):
                    continue
            else:
                both = new
            both = both.sort_index()
            both = both[sorted(both.columns)]
            tmp = f.with_name(f.name + ".tmp")
            both.to_csv(tmp)
            os.replace(tmp, f)
            n += 1
    if rows.stations:
        f = out / "stationen.csv"
        st = {}
        if f.exists():
            for _, r in pd.read_csv(f, dtype=str).fillna("").iterrows():
                st[r["kennung"]] = (r["name"], r["art"])
        before = dict(st)
        st.update({k: v for k, v in rows.stations.items() if k not in st or v[0]})
        if st != before:
            pd.DataFrame([(k, *v) for k, v in sorted(st.items())], columns=["kennung", "name", "art"]).to_csv(f.with_name("stationen.csv.tmp"), index=False)
            os.replace(f.with_name("stationen.csv.tmp"), f)
    return n


def _dir_reader(d: Path):
    names = sorted(str(f.relative_to(d)) for f in d.rglob("*") if f.is_file())
    return (lambda n: (d / n).read_bytes()), names


def _stamp(name: str) -> str:
    return name.split("_", 1)[1] if "_" in name else name


def _state(out: Path) -> dict:
    try:
        return json.loads((out / "stand.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(out: Path, st: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "stand.json.tmp"
    tmp.write_text(json.dumps(st, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, out / "stand.json")


def run(live: Path = LIVE, out: Path | None = None, max_archives: int = 4) -> dict:
    """Neue Rohabrufe einarbeiten, dann ältere Tagesarchive nachfüllen (neueste zuerst, höchstens max_archives je Aufruf)."""
    out = out or live / "reihen"
    st = _state(out)
    res = dict(abrufe=0, archive=0, dateien=0)
    raws = sorted(d for d in live.glob("raw_*") if d.is_dir())
    new = [d for d in raws if not st.get("bis") or d.name > st["bis"]]
    if new:
        rows = Rows()
        for i, d in enumerate(new):
            read, names = _dir_reader(d)
            # Stundenregen vollständig (500 Tage) nur einmal, aus dem neuesten Abruf des ersten Laufs
            collect(rows, read, names, _stamp(d.name), full_rain=(not st.get("regen_voll") and i == len(new) - 1))
        res["dateien"] += merge(rows, out)
        st["bis"] = new[-1].name
        st.setdefault("ab", new[0].name)
        st["regen_voll"] = True
        res["abrufe"] = len(new)
        _save(out, st)
    sm = live / "bodenfeuchte.csv"                              # ganze Tabelle des Betriebs (auch die Tage vor dem ersten Rohabruf mit Bodenfeuchte)
    if sm.exists() and st.get("bodenfeuchte_mtime") != int(sm.stat().st_mtime):
        rows = Rows()
        try:
            _soil(rows, sm.read_bytes())
            res["dateien"] += merge(rows, out)
            st["bodenfeuchte_mtime"] = int(sm.stat().st_mtime)
            _save(out, st)
        except (OSError, ValueError, IndexError) as e:
            print(f"[reihen] bodenfeuchte.csv: {type(e).__name__}: {e}", file=sys.stderr)
    if st.get("ab") and max_archives > 0:
        first_day = _stamp(st["ab"])[:8]
        done = set(st.get("archive", []))
        todo = sorted((a for a in (live / "archiv").glob("roh_*.tar.xz") if a.name not in done and a.name[4:12] <= first_day), reverse=True)
        for a in todo[:max_archives]:
            rows = Rows()
            try:
                with tarfile.open(a, "r:xz") as t:
                    files: dict[str, dict[str, bytes]] = {}
                    for m in t:
                        if m.isfile() and "/" in m.name:
                            top, rel = m.name.split("/", 1)
                            files.setdefault(top, {})[rel] = t.extractfile(m).read()
                for top in sorted(files):
                    collect(rows, files[top].__getitem__, sorted(files[top]), _stamp(top), hourly_rain=False)
            except (OSError, tarfile.TarError, EOFError) as e:
                print(f"[reihen] {a.name}: {type(e).__name__}: {e}", file=sys.stderr)
                continue
            res["dateien"] += merge(rows, out, keep_existing=True)
            done.add(a.name)
            st["archive"] = sorted(done)
            _save(out, st)
            res["archive"] += 1
        res["offen"] = max(len(todo) - max_archives, 0)
    return res


def listing(out: Path) -> list[tuple[str, int, str, str, float]]:
    rows = []
    for f in sorted(out.glob("*_??????.csv")):
        keys = KEYS[f.name.rsplit("_", 1)[0]]
        d = pd.read_csv(f, usecols=[keys[0]], dtype=str)[keys[0]]
        rows.append((f.name, len(d), d.min(), d.max(), f.stat().st_size / 1e6))
    return rows


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "liste"])
    ap.add_argument("--max-archive", type=int, default=4, help="höchstens so viele ältere Tagesarchive je Aufruf nachfüllen")
    a = ap.parse_args(argv)
    out = LIVE / "reihen"
    if a.cmd == "liste":
        tot = 0.0
        for name, n, t0, t1, mb in listing(out):
            tot += mb
            print(f"{name:30s} {n:7d} Zeilen  {t0} bis {t1}  {mb:6.2f} MB")
        print(f"zusammen {tot:.1f} MB")
        return
    t = time.time()
    r = run(max_archives=a.max_archive)
    if r["abrufe"] or r["archive"]:
        print(f"[reihen] {r['abrufe']} Abrufe, {r['archive']} Tagesarchive nachgefüllt" + (f" (noch {r['offen']} offen)" if r.get("offen") else "")
              + f", {r['dateien']} Dateien geschrieben, {time.time() - t:.0f} s")


if __name__ == "__main__":
    main()
