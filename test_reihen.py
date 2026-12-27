"""Prüfung von reihen.py an synthetischen Abrufen (keine echten Daten): jeder Wert einmal, spätere Abrufe überschreiben, Nachfüllen aus
Tagesarchiven überschreibt nicht, zweiter Lauf ändert nichts.

    python test_reihen.py
"""
from __future__ import annotations

import io
import json
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

import archiv
import reihen


def _zip(name: str, text: str) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr(name, text)
    return b.getvalue()


def _fetch(live: Path, stamp: str, w: dict[str, float], run_hour: int, rain: float) -> None:
    """Abruf mit zwei Pegelwerten (15 min Abstand, der zweite = Zeit des Abrufs), einem ICON-Lauf und Regen."""
    d = live / f"raw_{stamp}"
    (d / "dwd").mkdir(parents=True)
    day = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
    hh = stamp[9:11]
    meas = lambda v: {"measurements": [{"x": f"{day}T{hh}:00:00Z", "y": v - 1}, {"x": f"{day}T{hh}:15:00Z", "y": v}]}   # noqa: E731
    hvz = {"pegel": {"26280504": {"W": meas(w["26280504"]), "Q": {**meas(w["26280504"] / 10),
                                  "predictions": {"time": f"{day}T{hh}:00:00Z", "p50": [{"x": f"{day}T{int(hh) + 1:02d}:00:00Z", "y": 5.0}]}}}},
           "kommunal": {"1034232010": {"W": meas(w["1034232010"])}}}
    (d / "hvz.json").write_text(json.dumps(hvz))
    init = int(datetime(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:8]), run_hour, tzinfo=timezone.utc).timestamp())
    times = [f"{day}T{h:02d}:00" for h in range(24)]
    icon = {"stationen": [["04508", 50.3, 6.4]], "data": {"icon_d2": [{"hourly": {"time": times, "precipitation": [0.1 * h for h in range(24)]}}],
                                                         "meta_d2": {"last_run_initialisation_time": init}}}
    (d / "icon.json").write_text(json.dumps(icon))
    ymd = stamp[:8]
    (d / "dwd" / "stundenwerte_RR_04508_akt.zip").write_bytes(_zip("produkt_rr_stunde_x.txt",
        f"STATIONS_ID;MESS_DATUM;QN_8;  R1;RS_IND;WRTR;eor\n 4508;2025010100;3; 9.9;0;-999;eor\n 4508;{ymd}{hh};3; {rain};0;-999;eor\n"))
    (d / "dwd" / "10minutenwerte_nieder_04508_now.zip").write_bytes(_zip("produkt_zehn_now_rr_x.txt",
        f"STATIONS_ID;MESS_DATUM;  QN;RWS_DAU_10;RWS_10;RWS_IND_10;eor\n 4508;{ymd}{hh}10;3;-999; {rain};-999;eor\n 4508;{ymd}{hh}20;3;-999; -999;-999;eor\n"))


def main() -> None:
    with tempfile.TemporaryDirectory() as t:
        live = Path(t) / "live"
        out = live / "reihen"
        # zwei alte Tage (werden gepackt), dann zwei Abrufe am selben Tag; der spätere korrigiert einen Wert
        _fetch(live, "20261101T1000Z", {"26280504": 100, "1034232010": 50}, 9, 0.5)
        _fetch(live, "20261102T1000Z", {"26280504": 110, "1034232010": 55}, 9, 0.0)
        archiv.pack(live, Path(t) / "seiten", keep_days=14, max_days=10, now=datetime(2026, 11, 20, tzinfo=timezone.utc), keep_raw_days=1)
        assert len(list((live / "archiv").glob("roh_*.tar.xz"))) == 2 and not list(live.glob("raw_*"))
        _fetch(live, "20261120T1000Z", {"26280504": 200, "1034232010": 70}, 9, 1.5)
        r = reihen.run(live, max_archives=0)
        assert r["abrufe"] == 1 and r["archive"] == 0
        w = pd.read_csv(out / "pegel_w_202611.csv", index_col=0)
        assert list(w.index) == ["2026-11-20 10:00", "2026-11-20 10:15"] and w.loc["2026-11-20 10:15", "26280504"] == 200
        # 500 Tage Stundenregen nur beim ersten Lauf: der alte Wert vom 01.01.2025 ist da
        assert (out / "regen_stunde_202501.csv").exists()
        _fetch(live, "20261120T1015Z", {"26280504": 205, "1034232010": 71}, 9, 1.5)       # gleiche Zeiten 10:00/10:15, andere Werte
        r = reihen.run(live, max_archives=0)
        w = pd.read_csv(out / "pegel_w_202611.csv", index_col=0)
        assert r["abrufe"] == 1 and len(w) == 2 and w.loc["2026-11-20 10:15", "26280504"] == 205, "späterer Abruf gilt, keine doppelte Zeile"
        # Nachfüllen: ältere Tage kommen dazu, Vorhandenes bleibt
        r = reihen.run(live, max_archives=1)
        assert r["archive"] == 1 and r["offen"] == 1
        r = reihen.run(live, max_archives=5)
        assert r["archive"] == 1 and r["offen"] == 0
        w = pd.read_csv(out / "pegel_w_202611.csv", index_col=0)
        assert len(w) == 6 and w.loc["2026-11-01 10:15", "26280504"] == 100 and w.loc["2026-11-20 10:15", "26280504"] == 205
        k = pd.read_csv(out / "kommunal_w_202611.csv", index_col=0)
        assert k.loc["2026-11-02 10:15", "1034232010"] == 55
        i = pd.read_csv(out / "icon_d2_202611.csv")
        assert sorted(i["lauf_utc"].unique()) == ["2026-11-01 09:00", "2026-11-02 09:00", "2026-11-20 09:00"]
        assert (i[i["lauf_utc"] == "2026-11-20 09:00"]["zeit_utc"].min() == "2026-11-20 09:00") and len(i[i["lauf_utc"] == "2026-11-20 09:00"]) == 15
        v = pd.read_csv(out / "hvz_vorhersage_202611.csv", dtype={"pegel": str})
        assert len(v) == 3 and set(v["groesse"]) == {"Q"} and v["p50"].eq(5.0).all()
        z = pd.read_csv(out / "regen_10min_202611.csv", index_col=0)
        assert len(z) == 3 and z.loc["2026-11-20 10:10", "04508"] == 1.5, "Fehlwert -999 nicht übernommen"
        st = pd.read_csv(out / "stationen.csv", dtype=str).set_index("kennung")
        assert st.loc["26280504", "name"] == "Prümzurlay" and st.loc["1034232010", "art"] == "kommunal"
        (live / "bodenfeuchte.csv").write_text(",P2,SI\n2026-11-19,101.5,99.0\n2026-11-20,102.5,100.0\n")      # Tabelle des Betriebs
        d = live / "raw_20261120T1100Z"
        d.mkdir()
        (d / "bodenfeuchte.csv").write_text(",P2,SI\n2026-11-20,103.0,100.5\n")                                  # im Rohabruf: Auszug zur Abrufzeit
        r = reihen.run(live, max_archives=0)
        b = pd.read_csv(out / "bodenfeuchte_202611.csv", index_col=0)
        assert r["abrufe"] == 1 and list(b.index) == ["2026-11-19", "2026-11-20"] and b.loc["2026-11-19", "P2"] == 101.5
        assert b.loc["2026-11-20", "P2"] == 102.5, "die Tabelle des Betriebs ist der neuere Stand und gilt"
        import numpy as np                                      # Radar-Ausschnitt: überall 2,0 mm, eine Zelle in P2 mit 30 mm, eine Stunde ganz ohne Daten
        import radar_live
        box, Wt = radar_live.load_weights()
        cube = np.full((2, box[1] - box[0], box[3] - box[2]), 20, np.uint16)
        r, c = np.unravel_index(np.argmax(Wt["P2"]), Wt["P2"].shape)
        cube[0, r, c] = 300
        cube[1] = radar_live.NODATA
        np.savez_compressed(d / "radar_rw.npz", zeit=np.array(["2026-11-20 10:00", "2026-11-20 11:00"]), box=np.array(box), werte=cube)
        (live / "raw_20261120T1100Z").rename(live / "raw_20261120T1130Z")
        r_ = reihen.run(live, max_archives=0)
        rm, rx = pd.read_csv(out / "radar_stunde_202611.csv", index_col=0), pd.read_csv(out / "radar_max_202611.csv", index_col=0)
        assert r_["abrufe"] == 1 and list(rm.index) == ["2026-11-20 10:00"], "Stunde ohne Daten gibt keine Zeile"
        assert rm.loc["2026-11-20 10:00", "SI"] == 2.0 and 2.0 < rm.loc["2026-11-20 10:00", "P2"] < 3.5 and rx.loc["2026-11-20 10:00", "P2"] == 30.0
        before = {f.name: f.stat().st_mtime_ns for f in out.glob("*.csv")}
        r = reihen.run(live, max_archives=5)
        assert r == dict(abrufe=0, archive=0, dateien=0, offen=0) and before == {f.name: f.stat().st_mtime_ns for f in out.glob("*.csv")}
        assert len(reihen.listing(out)) == len(list(out.glob("*_??????.csv")))
    print("alle Prüfungen bestanden (synthetische Daten)")


if __name__ == "__main__":
    main()
