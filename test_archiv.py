"""Prüfung von archiv.py an synthetischen Dateien (keine echten Daten): Packen je Tag, Prüfen, Löschen erst nach geprüftem Archiv,
Auspacken für live_training, Hochladen gegen einen nachgebauten FTP-Server.

    python test_archiv.py
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from pathlib import Path

import archiv


def _fill(root: Path) -> dict[str, bytes]:
    live, pages = root / "live", root / "pages"
    files = {}
    for day in ("20261101", "20261102", "20261120"):
        for hh in ("0040", "1340"):
            d = live / f"raw_{day}T{hh}Z"
            (d / "dwd").mkdir(parents=True)
            for rel, txt in (("hvz.json", f'{{"t":"{day}{hh}","w":[1,2,3]}}' * 200), ("dwd/x_akt.zip", "zip" * 50)):
                (d / rel).write_text(txt)
                files[f"roh/{d.name}/{rel}"] = txt.encode()
            p = pages / f"live_{day}T{hh}Z.html"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("<html>" + day * 300)
            files[f"seiten/archiv/{p.name}"] = p.read_bytes()
    return files


def test_pack_and_extract() -> None:
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        files = _fill(root)
        live, pages = root / "live", root / "pages"
        now = datetime(2026, 11, 25, tzinfo=timezone.utc)
        done = archiv.pack(live, pages, keep_days=14, max_days=10, now=now)
        assert sorted(a.name for a in done) == ["roh_20261101.tar.xz", "roh_20261102.tar.xz", "seiten_20261101.tar.xz", "seiten_20261102.tar.xz"]
        assert sorted(d.name for d in live.glob("raw_*")) == ["raw_20261120T0040Z", "raw_20261120T1340Z"], "nur die alten Tage gepackt"
        assert len(list(pages.glob("live_*.html"))) == 2
        assert archiv.pack(live, pages, keep_days=14, now=now) == [], "zweiter Aufruf: nichts mehr zu tun"
        out = root / "aus"
        for a in archiv.archives(live, pages):
            archiv.extract_into(a, out)
        for name, data in files.items():
            if "20261120" in name:
                continue
            assert (out / name).read_bytes() == data, name
    with tempfile.TemporaryDirectory() as t:                 # Rohabrufe früher als Seiten: nur der 20. bleibt (jetzt = 21.11., Frist 1 Tag)
        root = Path(t)
        _fill(root)
        live, pages = root / "live", root / "pages"
        now = datetime(2026, 11, 21, 12, tzinfo=timezone.utc)
        done = archiv.pack(live, pages, keep_days=14, max_days=10, now=now, keep_raw_days=1)
        assert sorted(a.name for a in done) == ["roh_20261101.tar.xz", "roh_20261102.tar.xz", "seiten_20261101.tar.xz", "seiten_20261102.tar.xz"]
        now = datetime(2026, 11, 22, 0, 30, tzinfo=timezone.utc)
        done = archiv.pack(live, pages, keep_days=14, max_days=10, now=now, keep_raw_days=1)
        assert [a.name for a in done] == ["roh_20261120.tar.xz"] and not list(live.glob("raw_*")), "Rohabrufe nach einem Tag gepackt"
        assert len(list(pages.glob("live_20261120*.html"))) == 2, "Seiten bleiben 14 Tage"
    print("Packen, Prüfen, Auspacken: ok")


def test_no_delete_on_bad_archive() -> None:
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        _fill(root)
        live = root / "live"
        orig = archiv._verify
        archiv._verify = lambda arc, members: False          # Prüfung schlägt fehl -> nichts löschen
        try:
            assert not archiv.pack_day(sorted(live.glob("raw_20261101T*")), live, live / "archiv" / "roh_20261101.tar.xz")
        finally:
            archiv._verify = orig
        assert len(list(live.glob("raw_20261101T*"))) == 2
        assert not list((live / "archiv").glob("*.tar.xz")) and not list((live / "archiv").glob("*.tmp"))
    print("Kein Löschen ohne geprüftes Archiv: ok")


class _FakeFTP:
    """Nachbau der benutzten ftplib-Befehle, Dateien im Speicher."""
    store: dict[str, bytes] = {}

    def storbinary(self, cmd, f):
        self.store[cmd.split(" ", 1)[1]] = f.read()

    def voidcmd(self, c):
        pass

    def size(self, n):
        return len(self.store[n])

    def delete(self, n):
        del self.store[n]

    def rename(self, a, b):
        self.store[b] = self.store.pop(a)

    def quit(self):
        pass


def test_upload() -> None:
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        _fill(root)
        live, pages = root / "live", root / "pages"
        archiv.pack(live, pages, keep_days=14, max_days=10, now=datetime(2026, 11, 25, tzinfo=timezone.utc))
        orig = archiv._connect
        archiv._connect = lambda url: _FakeFTP()
        try:
            assert archiv.upload("ftp://x", live, pages, keep_local_days=30) == 4
            assert sorted(_FakeFTP.store) == sorted(a.name for a in archiv.archives(live, pages))
            assert all(_FakeFTP.store[a.name] == a.read_bytes() for a in archiv.archives(live, pages))
            assert archiv.upload("ftp://x", live, pages, keep_local_days=30) == 0, "schon oben"
            import time
            archiv.upload("ftp://x", live, pages, keep_local_days=30, now=time.time() + 31 * 86400)
            assert archiv.archives(live, pages) == [], "lokal erst 30 Tage nach dem Hochladen gelöscht"
        finally:
            archiv._connect = orig
    print("Hochladen (nachgebauter Server): ok")


if __name__ == "__main__":
    test_pack_and_extract()
    test_no_delete_on_bad_archive()
    test_upload()
    print("alle Prüfungen bestanden (synthetische Daten)")
