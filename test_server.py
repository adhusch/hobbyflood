"""Prüfung von deploy/server.py an synthetischen Dateien (keine echten Daten): nur erlaubte Werte, Zip einmal gepackt und danach aus dem
Zwischenspeicher, Content-Length, Grenze je Adresse, Zugangsschlüssel.

    python test_server.py
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("server", HERE / "deploy" / "server.py")
S = importlib.util.module_from_spec(spec)
spec.loader.exec_module(S)


def _get(url: str) -> tuple[int, bytes, dict]:
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def main() -> None:
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        for k in range(3):
            d = root / "data" / "live" / f"raw_2026120{k + 1}T1040Z"
            d.mkdir(parents=True)
            (d / "hvz.json").write_text('{"w": [1, 2, 3]}' * 1000)
            p = root / "gui" / "archiv" / f"live_2026120{k + 1}T1040Z.html"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("<html>" + "x" * 5000)
        (root / "gui" / "live.html").write_text("<html>live")
        S.Handler.root = root
        srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(S.Handler, directory=str(root / "gui")))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            for q in ("stunden=1&was=alles", "stunden=24&was=x", "stunden=24&stunden=0", "stunden=abc"):
                assert _get(f"{base}/download?{q}")[0] == 400, q
            c, body, h = _get(f"{base}/download?stunden=0&was=alles")
            assert c == 200 and int(h["Content-Length"]) == len(body)
            names = zipfile.ZipFile(io.BytesIO(body)).namelist()
            assert len([n for n in names if n.startswith("roh/raw_")]) == 3 and len([n for n in names if n.startswith("seiten/archiv/")]) == 3
            cached = list((root / "data" / "live" / "download_cache").glob("*.zip"))
            assert len(cached) == 1
            m0 = cached[0].stat().st_mtime_ns
            time.sleep(0.05)
            assert _get(f"{base}/download?stunden=0&was=alles")[1] == body
            assert cached[0].stat().st_mtime_ns == m0, "zweite Anfrage packt nicht neu"
            codes = [_get(f"{base}/download?stunden=24&was=seiten")[0] for _ in range(S.RATE_N)]
            assert codes.count(429) >= 1 and codes[0] == 200, codes
            S._rate.clear()
            os.environ["DOWNLOAD_TOKEN"] = "geheim"
            assert _get(f"{base}/download?stunden=24&was=seiten")[0] == 403
            assert _get(f"{base}/download?stunden=24&was=seiten&token=geheim")[0] == 200
            del os.environ["DOWNLOAD_TOKEN"]
            assert _get(f"{base}/download/info")[0] == 200
            assert _get(f"{base}/gesund")[:2] == (200, b"ok\n")
            (root / "data" / "live" / "reihen").mkdir()
            (root / "data" / "live" / "reihen" / "pegel_w_202612.csv").write_text("zeit_utc,26280504\n2026-12-01 10:00,40\n")
            S._INFO_CACHE.clear()
            S._rate.clear()
            c, body, _ = _get(f"{base}/download?stunden=0&was=reihen")
            assert c == 200 and zipfile.ZipFile(io.BytesIO(body)).namelist() == ["reihen/pegel_w_202612.csv"]
            assert json.loads(_get(f"{base}/download/info")[1])["0"]["mb_reihen"] == 0.0
            import socket                                      # Gegenstelle legt auf, ohne zu lesen: kein Fehler im Server
            big = root / "gui" / "gross.html"
            big.write_bytes(b"x" * 8_000_000)
            errs = []
            srv.handle_error = lambda *a: errs.append(a)
            for _ in range(3):
                c = socket.create_connection(("127.0.0.1", srv.server_address[1]))
                c.sendall(b"GET /gross.html HTTP/1.0\r\n\r\n")
                c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, __import__("struct").pack("ii", 1, 0))
                c.close()
            time.sleep(1.0)
            assert not errs, "abgebrochene Verbindung darf keinen Fehlerbericht auslösen"
        finally:
            srv.shutdown()
    print("alle Prüfungen bestanden (synthetische Daten)")


if __name__ == "__main__":
    main()
