"""Prüfung der Schneedecke im Live-Betrieb (snow.py, schnee_live.py) an synthetischen Reihen (keine echten Daten).

    python test_schnee.py
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

import schnee_live as SL
import snow


def test_model() -> None:
    rng = np.random.default_rng(0)
    p = rng.gamma(0.2, 2, 600)
    t = np.sin(np.arange(600) / 30) * 4
    a, b = snow.run(p, t)
    assert abs(p.sum() - (a.sum() + b[-1])) < 1e-9, "Wasserbilanz Stundenraster"
    p4, t4 = np.repeat(p, 4), np.repeat(t, 4)
    a4, b4 = snow.run(p4, t4, dt_h=0.25)
    assert abs(p4.sum() * 0.25 - (a4.sum() * 0.25 + b4[-1])) < 1e-9, "Wasserbilanz 15-min-Raster"
    warm = snow.run(p, np.full(600, 5.0))
    assert np.array_equal(warm[0], p) and warm[1].max() == 0, "ohne Frost unverändert"
    cold = snow.run(p, np.full(600, -3.0))
    assert cold[0].sum() == 0 and abs(cold[1][-1] - p.sum()) < 1e-9, "bei Frost bleibt alles liegen"
    nan = np.full(2400, np.nan)
    L = snow.Live(999, 0.25, {"P2": t4}, {"P2": nan}, {"P2": nan}, {"P2": p4})
    x, sw = L.apply("P2", p4)
    assert np.allclose(x, a4) and np.allclose(sw, b4), "Vergangenheit einmal, Zukunft ab t0: gleich dem ganzen Lauf"
    v = p4.copy()
    v[1000:] *= 3
    x2, _ = L.apply("P2", v)
    assert np.allclose(x2[:1000], a4[:1000]) and np.allclose(x2, snow.run(v, t4, dt_h=0.25)[0]), "andere Vorhersage, gleiche Vergangenheit"
    assert L.apply("XX", p4)[0] is not None and np.array_equal(L.apply("XX", p4)[0], p4), "Gebiet ohne Temperatur unverändert"
    # eigene Temperatur je Lauf: gilt nur nach t0, Lücken füllt die gemeinsame
    own = np.full(2400, 5.0)
    own[2000:] = np.nan
    M = snow.Live(999, 0.25, {"P2": t4}, {"P2": nan}, {"P2": nan}, {"P2": p4}, temp_run={"EPS 01": {"P2": own}})
    mix = np.concatenate([t4[:1000], own[1000:2000], t4[2000:]])
    y, _ = M.apply("P2", p4, "EPS 01")
    assert np.allclose(y, snow.run(p4, mix, dt_h=0.25)[0]) and np.allclose(y[:1000], a4[:1000]), "Temperatur des Laufs nur nach t0"
    assert np.allclose(M.apply("P2", p4)[0], a4) and np.allclose(M.apply("P2", p4, "ICON-D2")[0], a4), "ohne eigene Temperatur die gemeinsame"
    # Temperaturvariante: nach t0 verschoben, Vergangenheit gleich
    for base, ref in (("EPS 01", mix), ("ICON-D2", t4)):
        sh = M.shifted(base, 1.5)["P2"]
        assert np.allclose(sh[:1000], t4[:1000]) and np.allclose(sh[1000:], ref[1000:] + 1.5), "Variante nur nach t0 verschoben"
        M.temp_run["v"] = {"P2": sh}
        M._cache.clear()
        assert np.allclose(M.apply("P2", p4, "v")[0], snow.run(p4, sh, dt_h=0.25)[0]), "Variante rechnet mit verschobener Temperatur"
    assert np.allclose(M.inflow("P2", p4, "EPS 01", 1.5), snow.run(p4, M.shifted("EPS 01", 1.5)["P2"], dt_h=0.25)[0]), "inflow wie apply mit Verschiebung"
    assert np.allclose(M.inflow("P2", p4), a4) and np.array_equal(M.inflow("XX", p4), p4), "inflow ohne Lauf und ohne Temperatur"
    tg = np.full(8, np.nan)
    tg[2], tg[5] = 30.0, 0.0
    fl = np.full(8, np.nan)
    fl[6] = 12.0
    _, s = snow.run(np.zeros(8), np.full(8, -1.0), target=tg, floor=fl)
    assert list(s) == [0, 0, 30, 30, 30, 0, 12, 12], "Messung hebt an und leert, Modellhöhe hebt nur an"
    print("Schneemodell: ok")


def test_prepare() -> None:
    with tempfile.TemporaryDirectory() as t:
        raw = Path(t)
        t0 = pd.Timestamp("2027-01-05 10:00")
        grid = pd.date_range(t0 - pd.Timedelta(days=6), t0 + pd.Timedelta(hours=48), freq="15min")
        days = pd.date_range("2026-12-28", "2027-01-03")                       # Tageswerte enden zwei Tage vor t0
        kl = lambda sh: [[d.strftime("%Y%m%d"), -2.0, 0.0, -4.0, s] for d, s in zip(days, sh)]   # noqa: E731
        hrs_utc = pd.date_range("2026-12-30 00:00", "2027-01-08 00:00", freq="1h")
        icon = lambda temp, sh: dict(time=[h.strftime("%Y-%m-%dT%H:%M") for h in hrs_utc], t=[temp] * len(hrs_utc), sh_m=[sh] * len(hrs_utc))   # noqa: E731
        tu = [[h.strftime("%Y%m%d%H%M"), 3.0] for h in pd.date_range("2027-01-05 00:00", "2027-01-05 08:50", freq="10min")]
        doc = dict(kl={"04508": kl([0, 0, 0, 10, 20, 20, 20]), "01964": kl([None] * 7)}, tu={"04508": tu, "01964": tu},
                   icon={"04508": icon(1.0, 0.30), "01964": icon(1.0, 0.30)})
        (raw / "schnee.json").write_text(json.dumps(doc))
        P = SL.prepare(raw, grid, t0, ["P2", "PZ", "WI"])
        assert set(P["temp"]) == {"P2", "PZ"}, "nur Gebiete mit bekannter Höhe"
        T = pd.Series(P["temp"]["P2"], index=grid)
        assert abs(T["2027-01-05 09:00"] - 3.0) < 1e-9, "heute: gemessene 10-Minuten-Werte"
        assert abs(T["2027-01-04 12:00"] - 1.0) < 1e-9 and abs(T["2027-01-06 12:00"] - 1.0) < 1e-9, "gestern und Zukunft: ICON"
        assert T["2027-01-02 15:00"] < 0 and T["2027-01-02 15:00"] > T["2027-01-02 03:00"], "davor: Tageswerte mit Tagesgang"
        tg = pd.Series(P["target"]["P2"], index=grid).dropna()
        assert set(tg.index.hour) == {7} and tg.index.max() == pd.Timestamp("2027-01-03 07:00"), "Messung nur 07 Uhr, bis zum letzten Tageswert"
        want = 20.0 * (snow.ELEV["P2"] - 250.0) / (snow.HI[1] - 250.0) * snow.RHO
        assert abs(tg.iloc[-1] - want) < 1e-6, "Schneehöhe nur oben gemessen: anteilig nach der Höhe"
        fl = pd.Series(P["floor"]["P2"], index=grid).dropna()
        assert fl.index.min() > pd.Timestamp("2027-01-03 07:00") and fl.index.max() <= t0 and abs(fl.iloc[0] - 60.0) < 1e-6, "ICON-Schneehöhe nur zwischen Messung und jetzt"
        assert P["info"]["schneehoehe_cm"] == dict(tag="2027-01-03", wert=20.0) and P["info"]["temperatur_gemessen"] == 2
        # Temperatur je Lauf: aus dem Ensemble, sonst gestreut um die gemeinsame
        names = ["EPS Kontrolle", "EPS 01", "EPS 02"]
        i0 = int(grid.get_loc(t0))
        Q = SL.prepare(raw, grid, t0, ["P2"], runs=names)
        assert Q["info"]["temperatur_laeufe"]["quelle"] == "gemeinsam" and Q["temp_run"] == {}, "ohne Ensemble-Temperatur die gemeinsame"
        assert 0.0 in SL.VAR_K, "die Variante ohne Verschiebung ist der Lauf selbst"
        eps = dict(time=icon(0, 0)["time"], temperature_2m=[0.0] * len(hrs_utc), temperature_2m_member01=[2.0] * len(hrs_utc), temperature_2m_member02=[-2.0] * len(hrs_utc))
        (raw / "schnee.json").write_text(json.dumps(dict(doc, eps={"04508": eps, "01964": eps})))
        Q = SL.prepare(raw, grid, t0, ["P2"], runs=names)
        assert Q["info"]["temperatur_laeufe"]["quelle"] == "ICON-D2-EPS" and [Q["temp_run"][n]["P2"][i0 + 40] for n in names] == [0.0, 2.0, -2.0], "Temperatur je Lauf"
        assert np.array_equal(Q["temp"]["P2"], P["temp"]["P2"], equal_nan=True), "gemeinsame Temperatur unverändert"
        # 7-Tage-Läufe: nur aus demselben Ensemble wie der Niederschlag, getrennt von den Läufen "EPS ..."
        (raw / "schnee.json").write_text(json.dumps(dict(doc, eps={}, eps7=dict(modell="m7", stationen={"04508": eps, "01964": eps}))))
        n7 = ["EPS7 Kontrolle", "EPS7 01"]
        Q = SL.prepare(raw, grid, t0, ["P2"], runs=names, runs7=n7, model7="m7")
        assert sorted(Q["temp_run"]) == sorted(n7) and Q["temp_run"]["EPS7 01"]["P2"][i0 + 40] == 2.0, "Temperatur der 7-Tage-Läufe"
        assert SL.prepare(raw, grid, t0, ["P2"], runs=names, runs7=n7, model7="anderes")["temp_run"] == {}, "anderes Ensemble: gemeinsame Temperatur"
        (raw / "schnee.json").write_text("{}")
        assert SL.prepare(raw, grid, t0, ["P2"]) is None, "ohne Temperatur keine Schneedecke"
    print("Aufbereitung: ok")


if __name__ == "__main__":
    test_model()
    test_prepare()
    print("alle Prüfungen bestanden (synthetische Daten)")
