"""Tagesarchive der Live-Daten: packt Rohabrufe und archivierte Seiten je Tag zu einem tar.xz, prüft das Archiv gegen die Dateien und löscht
erst dann die Dateien. Optional werden die Tagesarchive per FTP/FTPS hochgeladen.

    python archiv.py run [--tage 14] [--roh-tage 1] [--max-tage 3]   packen (höchstens --max-tage Tage je Aufruf) und, mit ARCHIV_FTP, hochladen
    python archiv.py liste                                           Tagesarchive mit Größe und Stand des Hochladens

Ablage: data/live/archiv/roh_JJJJMMTT.tar.xz (Ordner raw_JJJJMMTTTHHMMZ des Tages, UTC) und gui/archiv/tage/seiten_JJJJMMTT.tar.xz
(live_JJJJMMTTTHHMMZ.html). Jeder Rohabruf ist ein Komplettabzug (2,2 MB: Pegelverlauf der letzten Tage, 500 Tage Stundenregen je Station, ICON),
von dem je Lauf nur wenige Werte neu sind. Ungepackt sind das 54 MB am Tag, als Tagesarchiv rund 0,45 MB, weil xz die Wiederholungen erkennt.
Deshalb werden Rohabrufe schon nach einem Tag gepackt (ARCHIV_ROH_TAGE, --roh-tage; bis 24.12.2026 nach 14 Tagen: 760 MB für 14 Tage): Der
Betrieb liest nur den neuesten Abruf, live_training.py liest die Tagesarchive. Seiten (ein Tag rund 40 MB, gepackt rund 3 MB) bleiben
14 Tage einzeln, weil live_eval.py sie auswertet (ARCHIV_TAGE, --tage).

Hochladen (aus, solange ARCHIV_FTP fehlt): ARCHIV_FTP=ftps://benutzer:passwort@server[:port]/pfad (ftp:// ohne Verschlüsselung; Sonderzeichen
im Passwort mit %-Kodierung, z. B. @ als %40). Jedes Archiv
wird unter einem vorläufigen Namen hochgeladen, die Größe auf dem Server geprüft und dann umbenannt; der Stand steht in
data/live/archiv/hochgeladen.json. ARCHIV_LOKAL_TAGE (Standard 30): so viele Tage nach dem geprüften Hochladen wird die lokale Kopie gelöscht;
0 = lokal behalten. Ohne Hochladen wird lokal nie etwas gelöscht außer den Dateien, die geprüft in einem Tagesarchiv stecken.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

HERE = Path(__file__).parent
LIVE = HERE / "data" / "live"
PAGES = HERE / "gui" / "archiv"
KEEP_DAYS = 14                                                 # Seiten: so lange einzeln (live_eval.py wertet 14 Tage aus)
KEEP_RAW_DAYS = 1                                              # Rohabrufe: der Betrieb braucht nur den neuesten; heute und gestern bleiben ungepackt
XZ_PRESET = 6                                                  # -9 bringt 3 % und braucht 2,5-mal so lange und 7-mal so viel Speicher


def _day(name: str) -> str | None:
    """raw_20261115T1440Z / live_20261115T1440Z(.html) -> 20261115"""
    try:
        s = name.split("_", 1)[1][:8]
        datetime.strptime(s, "%Y%m%d")
        return s
    except (IndexError, ValueError):
        return None


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _members(items: list[Path], base: Path) -> list[tuple[Path, str]]:
    """Dateien (rekursiv) mit Namen im Archiv relativ zu base, sortiert (ähnliche Dateien nebeneinander packt xz besser)."""
    out = []
    for it in items:
        if it.is_dir():
            out += [(f, f.relative_to(base).as_posix()) for f in sorted(it.rglob("*")) if f.is_file()]
        elif it.is_file():
            out.append((it, it.relative_to(base).as_posix()))
    return out


def _verify(arc: Path, members: list[tuple[Path, str]]) -> bool:
    """Jede Datei steckt mit gleicher Größe und gleichem SHA-256 im Archiv."""
    want = {n: (p.stat().st_size, _sha(p)) for p, n in members}
    got = {}
    try:
        with tarfile.open(arc, "r:xz") as t:
            for m in t:
                if m.isfile():
                    f = t.extractfile(m)
                    h = hashlib.sha256()
                    for b in iter(lambda: f.read(1 << 20), b""):
                        h.update(b)
                    got[m.name] = (m.size, h.hexdigest())
    except (OSError, tarfile.TarError, EOFError):
        return False
    return all(got.get(n) == v for n, v in want.items())


def pack_day(items: list[Path], base: Path, arc: Path) -> bool:
    """items (Ordner/Dateien unter base) nach arc packen, prüfen, dann löschen. Gibt es arc schon (Lauf abgebrochen oder Nachzügler),
    kommt ein neues Archiv mit Zählnummer daneben."""
    members = _members(items, base)
    if not members:
        return False
    k = 2
    while arc.exists():
        if _verify(arc, members):                              # schon vollständig gepackt (z. B. Abbruch vor dem Löschen)
            break
        arc = arc.with_name(arc.name.replace(".tar.xz", "").split("~")[0] + f"~{k}.tar.xz")
        k += 1
    else:
        arc.parent.mkdir(parents=True, exist_ok=True)
        tmp = arc.with_name(arc.name + ".tmp")
        with tarfile.open(tmp, "w:xz", preset=XZ_PRESET) as t:
            for p, n in members:
                t.add(p, arcname=n, recursive=False)
        if not _verify(tmp, members):
            tmp.unlink(missing_ok=True)
            print(f"[archiv] Prüfung fehlgeschlagen, nichts gelöscht: {arc.name}", file=sys.stderr)
            return False
        os.replace(tmp, arc)
    for it in items:
        if it.is_dir():
            shutil.rmtree(it)
        else:
            it.unlink(missing_ok=True)
    return True


def due_days(live: Path, pages: Path, keep_days: int, now: datetime | None = None, keep_raw_days: int | None = None) -> list[tuple[str, str]]:
    """(Art, Tag) aller Tage vor dem Aufbewahrungszeitraum, älteste zuerst. Rohabrufe haben eine eigene, kürzere Frist (keep_raw_days)."""
    now = now or datetime.now(timezone.utc)
    lim = (now - timedelta(days=keep_days)).strftime("%Y%m%d")
    lim_raw = (now - timedelta(days=keep_days if keep_raw_days is None else keep_raw_days)).strftime("%Y%m%d")
    out = set()
    for d in live.glob("raw_*"):
        t = _day(d.name)
        if d.is_dir() and t and t < lim_raw:
            out.add(("roh", t))
    for f in pages.glob("live_*.html"):
        t = _day(f.name)
        if t and t < lim:
            out.add(("seiten", t))
    return sorted(out, key=lambda x: (x[1], x[0]))


def pack(live: Path = LIVE, pages: Path = PAGES, keep_days: int = KEEP_DAYS, max_days: int = 3, now: datetime | None = None,
         keep_raw_days: int | None = None) -> list[Path]:
    done = []
    for kind, day in due_days(live, pages, keep_days, now, keep_raw_days)[: max_days * 2]:
        if kind == "roh":
            items, base, arc = sorted(d for d in live.glob(f"raw_{day}T*") if d.is_dir()), live, live / "archiv" / f"roh_{day}.tar.xz"
        else:
            items, base, arc = sorted(pages.glob(f"live_{day}T*.html")), pages, pages / "tage" / f"seiten_{day}.tar.xz"
        t = time.time()
        if pack_day(items, base, arc):
            print(f"[archiv] {arc.name}: {len(items)} Einträge, {arc.stat().st_size / 1e6:.2f} MB, {time.time() - t:.0f} s")
            done.append(arc)
    return done


def archives(live: Path = LIVE, pages: Path = PAGES) -> list[Path]:
    return sorted([*(live / "archiv").glob("roh_*.tar.xz"), *(pages / "tage").glob("seiten_*.tar.xz")], key=lambda p: p.name)


# ---------- Hochladen ----------

def _state_path(live: Path) -> Path:
    return live / "archiv" / "hochgeladen.json"


def _load_state(live: Path) -> dict:
    try:
        return json.loads(_state_path(live).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(live: Path, st: dict) -> None:
    p = _state_path(live)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(st, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def _connect(url: str):
    import ftplib
    u = urlparse(url)
    if u.scheme not in ("ftp", "ftps"):
        raise ValueError("ARCHIV_FTP muss mit ftp:// oder ftps:// beginnen")
    ftp = ftplib.FTP_TLS(timeout=60) if u.scheme == "ftps" else ftplib.FTP(timeout=60)
    ftp.connect(u.hostname, u.port or 21)
    ftp.login(unquote(u.username or "anonymous"), unquote(u.password or ""))
    if u.scheme == "ftps":
        ftp.prot_p()                                           # auch die Daten verschlüsselt
    path = unquote(u.path or "/").rstrip("/") or "/"
    for part in [p for p in path.split("/") if p]:             # Zielordner anlegen, falls nötig
        try:
            ftp.cwd(part)
        except ftplib.error_perm:
            ftp.mkd(part)
            ftp.cwd(part)
    return ftp


def _remote_size(ftp, name: str) -> int | None:
    import ftplib
    try:
        ftp.voidcmd("TYPE I")
        return ftp.size(name)
    except ftplib.all_errors:
        return None


def upload(url: str, live: Path = LIVE, pages: Path = PAGES, keep_local_days: int = 30, now: float | None = None) -> int:
    """Lädt alle noch nicht (oder mit anderer Größe) hochgeladenen Tagesarchive hoch. Gibt die Zahl der hochgeladenen zurück."""
    st = _load_state(live)
    arcs = archives(live, pages)
    todo = [a for a in arcs if st.get(a.name, {}).get("bytes") != a.stat().st_size]
    n = 0
    if todo:
        ftp = _connect(url)
        try:
            for a in todo:
                tmp = a.name + ".part"
                with open(a, "rb") as f:
                    ftp.storbinary(f"STOR {tmp}", f)
                if _remote_size(ftp, tmp) != a.stat().st_size:
                    print(f"[archiv] Größe auf dem Server stimmt nicht: {a.name}", file=sys.stderr)
                    continue
                try:
                    ftp.delete(a.name)                         # ältere Fassung gleichen Namens
                except Exception:                              # noqa: BLE001
                    pass
                ftp.rename(tmp, a.name)
                st[a.name] = dict(bytes=a.stat().st_size, sha256=_sha(a), zeit=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"))
                _save_state(live, st)
                n += 1
                print(f"[archiv] hochgeladen: {a.name} ({a.stat().st_size / 1e6:.2f} MB)")
        finally:
            try:
                ftp.quit()
            except Exception:                                  # noqa: BLE001
                pass
    if keep_local_days > 0:                                    # lokale Kopie erst lange nach dem geprüften Hochladen löschen
        now = now or time.time()
        for a in arcs:
            s = st.get(a.name)
            if s and s.get("bytes") == a.stat().st_size:
                t = datetime.strptime(s["zeit"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc).timestamp()
                if now - t > keep_local_days * 86400:
                    a.unlink()
                    print(f"[archiv] lokal gelöscht (seit {s['zeit']} auf dem Server): {a.name}")
    return n


# ---------- Lesen (für live_training.py) ----------

def extract_into(arc: Path, dest: Path) -> None:
    """Tagesarchiv nach dest auspacken (roh_* -> dest/roh, seiten_* -> dest/seiten/archiv), ohne Pfade außerhalb von dest."""
    sub = dest / ("roh" if arc.name.startswith("roh_") else "seiten/archiv")
    sub.mkdir(parents=True, exist_ok=True)
    root = sub.resolve()
    with tarfile.open(arc, "r:xz") as t:
        for m in t:
            if not m.isfile():
                continue
            target = (sub / m.name).resolve()
            if root not in target.parents:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with t.extractfile(m) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "liste"])
    ap.add_argument("--tage", type=int, default=int(os.environ.get("ARCHIV_TAGE", KEEP_DAYS)), help="so viele Tage ungepackt lassen")
    ap.add_argument("--roh-tage", type=int, default=int(os.environ.get("ARCHIV_ROH_TAGE", KEEP_RAW_DAYS)), help="so viele Tage Rohabrufe ungepackt lassen")
    ap.add_argument("--max-tage", type=int, default=3, help="höchstens so viele Tage je Aufruf packen (der erste Aufruf nach dem Update)")
    a = ap.parse_args(argv)
    if a.cmd == "liste":
        st = _load_state(LIVE)
        for p in archives():
            s = st.get(p.name)
            print(f"{p.name:28s} {p.stat().st_size / 1e6:6.2f} MB  {'hochgeladen ' + s['zeit'] if s else 'nur lokal'}")
        return
    pack(keep_days=a.tage, max_days=a.max_tage, keep_raw_days=a.roh_tage)
    url = os.environ.get("ARCHIV_FTP", "").strip()
    if url:
        upload(url, keep_local_days=int(os.environ.get("ARCHIV_LOKAL_TAGE", "30")))


if __name__ == "__main__":
    main()
