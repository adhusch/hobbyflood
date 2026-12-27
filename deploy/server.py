"""Webserver des Containers: liefert gui/ aus wie `python -m http.server` und packt auf Anfrage Rohdaten und Seiten als Zip.

    python deploy/server.py [PORT] [--root /app]

    /download?stunden=24&was=alles     Zip mit allem aus den letzten 24 Stunden; stunden nur 24, 72, 168 oder 0 (= alles)
              was=roh                  nur Rohdaten (data/live/raw_*: Pegel, Stationsregen, ICON; dazu data/live/*.json und Tagesarchive)
              was=seiten               nur Seiten (gui/archiv/live_*.html, dazu live.html, auswertung.html und Tagesarchive)
              was=reihen               nur das Zeitreihenarchiv (data/live/reihen/*.csv, reihen.py), immer ganz
    /download/info                     JSON: Zahl der Läufe und Größe je Zeitraum (für die Live-Seite)

Schutz gegen Überlastung (der Endpunkt ist ohne Anmeldung erreichbar, der Rechner klein):
- nur die festen Werte oben, sonst 400;
- jedes Zip wird höchstens einmal je Lauf gepackt (stunden=0 höchstens alle 6 h), in data/live/download_cache/ abgelegt und von dort mit
  Content-Length ausgeliefert; weitere Anfragen kosten nur das Senden;
- immer nur ein Packvorgang gleichzeitig, mit niedriger Priorität; ist einer im Gang, 503 mit Retry-After;
- höchstens 3 gleichzeitige Downloads, je Adresse höchstens 10 in 10 min (sonst 429/503), Zeitlimit 60 s je Verbindungsschritt;
- packt nicht, wenn auf der Platte zu wenig frei ist; der Zwischenspeicher hält nur den aktuellen Stand, höchstens DOWNLOAD_CACHE_MB (600);
- DOWNLOAD_TOKEN (Umgebung): wenn gesetzt, nur mit ?token=… oder Kopfzeile X-Download-Token; DOWNLOAD_AUS=1 schaltet den Download ab.
Zeitraum nach Änderungszeit der Ordner bzw. Dateien (Tagesarchive nach ihrem Tag). Nur feste Verzeichnisse, keine Pfade aus der Anfrage.
"""
from __future__ import annotations

import calendar
import collections
import hmac
import json
import os
import re
import shutil
import sys
import threading
import time
import zipfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
HOURS = {"24": 24.0, "72": 72.0, "168": 168.0, "0": 0.0}      # die Zeiträume der Live-Seite; alles andere: 400
WAS = ("alles", "roh", "seiten", "reihen")
FULL_TTL_S = 6 * 3600                                          # stunden=0 höchstens alle 6 h neu packen
RATE_N, RATE_S = 10, 600                                       # je Adresse höchstens 10 Downloads in 10 min
MAX_SENDING = 3                                                # gleichzeitige Downloads
MIN_FREE = 500e6                                               # so viel muss nach dem Packen frei bleiben
STORED = (".zip", ".xz", ".gz")                                # schon gepackt: nicht noch einmal komprimieren

_build_lock = threading.Lock()
_sending = threading.BoundedSemaphore(MAX_SENDING)
_rate: dict[str, collections.deque] = {}
_rate_lock = threading.Lock()


def _collect(root: Path, hours: float, was: str) -> list[tuple[Path, str]]:
    cutoff = time.time() - hours * 3600 if hours > 0 else 0.0
    live, gui = root / "data" / "live", root / "gui"
    files: list[tuple[Path, str]] = []
    if was in ("alles", "reihen"):                                # Zeitreihenarchiv (reihen.py): immer ganz, unabhängig vom Zeitraum
        files += [(f, f"reihen/{f.name}") for f in sorted((live / "reihen").glob("*.csv")) if f.is_file()]
    if was in ("alles", "roh"):
        for d in sorted(live.glob("raw_*")):
            if d.is_dir() and d.stat().st_mtime >= cutoff:
                files += [(f, f"roh/{d.name}/{f.relative_to(d).as_posix()}") for f in sorted(d.rglob("*")) if f.is_file()]
        files += [(f, f"roh/{f.name}") for f in sorted(live.glob("*.json")) if f.is_file()]
        files += [(f, f"roh/archiv/{f.name}") for f in sorted((live / "archiv").glob("roh_*.tar.xz")) if _day_end(f.name) >= cutoff]
    if was in ("alles", "seiten"):
        files += [(f, f"seiten/archiv/{f.name}") for f in sorted((gui / "archiv").glob("live_*.html")) if f.stat().st_mtime >= cutoff]
        files += [(f, f"seiten/tage/{f.name}") for f in sorted((gui / "archiv" / "tage").glob("seiten_*.tar.xz")) if _day_end(f.name) >= cutoff]
        files += [(gui / n, f"seiten/{n}") for n in ("live.html", "auswertung.html") if (gui / n).is_file()]
    return files


def _day_end(name: str) -> float:
    """Tagesarchiv roh_20261115.tar.xz -> Ende dieses Tages (UTC) als Zeitstempel (archiv.py; Zeitraum nach dem Tag, nicht nach der Packzeit)."""
    try:
        d = time.strptime(name.split("_", 1)[1][:8], "%Y%m%d")
        return calendar.timegm(d) + 86400.0
    except (IndexError, ValueError):
        return 0.0


_INFO_CACHE: dict = {}
INFO_TTL_S = 600                                                # /download/info höchstens alle 10 min neu zählen (die Seite fragt bei jedem Aufruf)


def _info(root: Path) -> dict:
    """Zahl der Läufe und Größe je Zeitraum. Ein Durchgang über die Dateien für alle Zeiträume, Ergebnis 10 min gespeichert (bei vielen Monaten
    Archiv sonst viele tausend Dateizugriffe je Seitenaufruf)."""
    c = _INFO_CACHE.get(str(root))
    if c and time.time() - c[0] < INFO_TTL_S:
        return c[1]
    live, gui = root / "data" / "live", root / "gui"
    raw = []                                                    # (Änderungszeit des Ordners, Größe in Bytes)
    for d in live.glob("raw_*"):
        if d.is_dir():
            try:
                raw.append((d.stat().st_mtime, sum(f.stat().st_size for f in d.rglob("*") if f.is_file())))
            except OSError:
                pass
    js = sum(f.stat().st_size for f in live.glob("*.json") if f.is_file())
    pages = []
    for f in (gui / "archiv").glob("live_*.html"):
        try:
            st = f.stat()
            pages.append((st.st_mtime, st.st_size))
        except OSError:
            pass
    extra = sum((gui / n).stat().st_size for n in ("live.html", "auswertung.html") if (gui / n).is_file())
    reihen = sum(f.stat().st_size for f in (live / "reihen").glob("*.csv") if f.is_file())
    arc_raw = [(_day_end(f.name), f.stat().st_size) for f in (live / "archiv").glob("roh_*.tar.xz")]
    arc_pages = [(_day_end(f.name), f.stat().st_size) for f in (gui / "archiv" / "tage").glob("seiten_*.tar.xz")]
    now, out = time.time(), {}
    for h in (24, 72, 168, 0):
        cut = now - h * 3600 if h > 0 else 0.0
        r = [b for t, b in raw if t >= cut]
        p_ = [b for t, b in pages if t >= cut]
        ar = sum(b for t, b in arc_raw if t >= cut)               # Tagesarchive (archiv.py): als Läufe nicht gezählt, nur die Größe
        ap = sum(b for t, b in arc_pages if t >= cut)
        out[str(h)] = dict(laeufe=len(r), seiten=len(p_), mb_roh=round((sum(r) + js + ar) / 1e6, 1), mb_seiten=round((sum(p_) + extra + ap) / 1e6, 1),
                           tage_gepackt=len([1 for t, _ in arc_raw if t >= cut]), mb_reihen=round(reihen / 1e6, 1))
    _INFO_CACHE[str(root)] = (time.time(), out)
    return out


class Handler(SimpleHTTPRequestHandler):
    root = ROOT
    timeout = 60                                               # langsame oder hängende Verbindungen nicht ewig offen halten

    def do_GET(self):                                          # noqa: N802
        u = urlparse(self.path)
        p = u.path.rstrip("/")
        try:
            if p in ("/download", "/download/info") and os.environ.get("DOWNLOAD_AUS", "") == "1":
                self._plain(404, "Download abgeschaltet")
                return
            if p == "/download/info":
                body = json.dumps({**_info(self.root), "token": bool(os.environ.get("DOWNLOAD_TOKEN"))}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if p == "/download":
                self._zip(parse_qs(u.query))
                return
            if p == "/gesund":                                 # für die Zustandsprüfung des Containers: klein, ohne Dateizugriff
                self._plain(200, "ok")
                return
            super().do_GET()
        except (BrokenPipeError, ConnectionResetError):        # Gegenstelle hat aufgelegt (z. B. Zustandsprüfung, die den Inhalt nicht liest)
            return

    def log_message(self, fmt, *args):                         # Zugangsschlüssel nicht ins Protokoll schreiben
        super().log_message(fmt, *[re.sub(r"token=[^&\s]*", "token=***", a) if isinstance(a, str) else a for a in args])

    def _plain(self, code: int, text: str, retry: int | None = None) -> None:
        body = (text + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if retry:
            self.send_header("Retry-After", str(retry))
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self) -> bool:
        ip, now = self.client_address[0], time.time()
        with _rate_lock:
            d = _rate.setdefault(ip, collections.deque())
            while d and now - d[0] > RATE_S:
                d.popleft()
            if len(d) >= RATE_N:
                return False
            d.append(now)
            if len(_rate) > 10000:                             # Speicher begrenzen
                for k in [k for k, v in _rate.items() if not v or now - v[-1] > RATE_S]:
                    del _rate[k]
        return True

    def _zip(self, q: dict) -> None:
        h, was = q.get("stunden", ["24"])[0], q.get("was", ["alles"])[0]
        if len(q.get("stunden", [])) > 1 or len(q.get("was", [])) > 1 or h not in HOURS or was not in WAS:
            self._plain(400, "stunden: 24, 72, 168 oder 0; was: alles, roh, seiten oder reihen")
            return
        token = os.environ.get("DOWNLOAD_TOKEN", "")
        if token:
            given = q.get("token", [""])[0] or self.headers.get("X-Download-Token", "")
            if not hmac.compare_digest(given.encode(), token.encode()):
                self._plain(403, "Download nur mit Zugangsschlüssel")
                return
        if not self._allowed():
            self._plain(429, "zu viele Downloads von dieser Adresse, bitte später", retry=RATE_S)
            return
        if not _sending.acquire(blocking=False):
            self._plain(503, "gerade laufen schon mehrere Downloads, bitte gleich noch einmal", retry=30)
            return
        try:
            path, err = _cached_zip(self.root, h, was)
            if path is None:
                self._plain(503, err, retry=60)
                return
            stamp = time.strftime("%Y%m%d_%H%M", time.localtime(path.stat().st_mtime))
            name = f"hobbyflood_{was}_{'alles' if h == '0' else h + 'h'}_{stamp}.zip"
            with open(path, "rb") as f:                        # offen halten: wird die Datei inzwischen ersetzt, geht dieser Download weiter
                size = os.fstat(f.fileno()).st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(f, self.wfile, 1 << 20)
        finally:
            _sending.release()


def _state(root: Path) -> str:
    """Stand der Daten: neuester Rohabruf und neueste Seite (ändert sich mit jedem Lauf)."""
    live, gui = root / "data" / "live", root / "gui"
    r = max((d.name for d in live.glob("raw_*")), default="")
    p = max((f.stem for f in (gui / "archiv").glob("live_*.html")), default="")
    return (r.replace("raw_", "") + "-" + p.replace("live_", "")).replace(":", "")


def _cached_zip(root: Path, h: str, was: str) -> tuple[Path | None, str]:
    """Fertiges Zip aus dem Zwischenspeicher, sonst (einmal, mit niedriger Priorität) packen. (Pfad, Fehlertext)"""
    cache = root / "data" / "live" / "download_cache"
    cache.mkdir(parents=True, exist_ok=True)
    st = _state(root)
    want = cache / f"{was}_{h}_{st}.zip"

    def usable() -> Path | None:
        if want.exists():
            return want
        if h == "0":                                           # alles: auch ein älteres Zip, solange jünger als 6 h
            old = sorted(cache.glob(f"{was}_0_*.zip"), key=lambda p: p.stat().st_mtime)
            if old and time.time() - old[-1].stat().st_mtime < FULL_TTL_S:
                return old[-1]
        return None

    p = usable()
    if p:
        return p, ""
    if not _build_lock.acquire(blocking=False):
        return None, "es wird gerade ein anderes Zip gepackt, bitte in einer Minute noch einmal"
    try:
        p = usable()                                           # inzwischen von einer anderen Anfrage gepackt?
        if p:
            return p, ""
        files = _collect(root, HOURS[h], was)
        need = sum(f.stat().st_size for f, _ in files if f.exists())
        if shutil.disk_usage(cache).free < need + MIN_FREE:
            return None, "zu wenig Platz auf dem Datenträger zum Packen"
        res: dict = {}
        t = threading.Thread(target=_build, args=(files, want, res), daemon=True)
        t.start()
        t.join()
        if "err" in res:
            return None, "Packen fehlgeschlagen"
        _prune(cache, st, want)
        for old in cache.glob("*.tmp"):
            if time.time() - old.stat().st_mtime > 3600:
                old.unlink(missing_ok=True)
        return want, ""
    finally:
        _build_lock.release()


def _prune(cache: Path, st: str, keep: Path) -> None:
    """Zwischenspeicher klein halten: Zips eines älteren Stands weg (stunden=0 erst nach 6 h), dann die ältesten, bis höchstens
    DOWNLOAD_CACHE_MB (Standard 600) belegt sind. Wird eine Datei gerade gesendet, läuft das Senden weiter (Linux)."""
    now = time.time()
    zips = []
    for z in cache.glob("*.zip"):
        try:
            age = now - z.stat().st_mtime
        except OSError:
            continue
        current = z.name.endswith(f"_{st}.zip") or ("_0_" in z.name and age < FULL_TTL_S)
        if z != keep and not current:
            z.unlink(missing_ok=True)
        else:
            zips.append(z)
    limit = float(os.environ.get("DOWNLOAD_CACHE_MB", "600")) * 1e6
    zips.sort(key=lambda z: z.stat().st_mtime)
    total = sum(z.stat().st_size for z in zips)
    for z in zips:
        if total <= limit:
            break
        if z != keep:
            total -= z.stat().st_size
            z.unlink(missing_ok=True)


def _build(files: list[tuple[Path, str]], out: Path, res: dict) -> None:
    """Packt in eine Zwischendatei und benennt dann um. Eigener Thread mit niedriger Priorität (Linux: nice je Thread)."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 15)
    except (AttributeError, OSError):
        pass
    tmp = out.with_name(out.name + f".{threading.get_native_id()}.tmp")
    try:
        with zipfile.ZipFile(tmp, "w") as z:
            for f, arc in files:
                try:
                    stored = f.name.endswith(STORED)
                    z.write(f, arc, compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED, compresslevel=None if stored else 1)
                except FileNotFoundError:                      # während des Packens weggeräumt
                    pass
        os.replace(tmp, out)
    except Exception as e:                                     # noqa: BLE001
        tmp.unlink(missing_ok=True)
        res["err"] = repr(e)
        print(f"[download] Packen fehlgeschlagen: {e!r}", file=sys.stderr, flush=True)


def main(argv: list[str]) -> None:
    port, root = 8080, ROOT
    args = list(argv)
    if "--root" in args:
        i = args.index("--root")
        root = Path(args[i + 1]).resolve()
        del args[i:i + 2]
    if args:
        port = int(args[0])
    Handler.root = root
    srv = ThreadingHTTPServer(("", port), partial(Handler, directory=str(root / "gui")))
    print(f"Server auf Port {port}, Wurzel {root}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1:])
