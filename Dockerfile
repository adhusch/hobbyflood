# Live-Betrieb: holt alle INTERVAL_MIN Minuten Pegel, Stationsregen und ICON-D2, rechnet die Kette und stellt gui/live.html bereit.
# Eigene Modellrechnung, keine amtliche Warnung.
# Zwei Stufen: In der ersten werden der C-Rechenkern übersetzt und die Python-Pakete in /opt/venv installiert (ohne Testordner, Quelltexte der Erweiterungen und pip), in die zweite
# kommen nur diese beiden. Übersetzer (gcc, rund 200 MB) und die Pakete nur für die Anpassung (scipy, scikit-learn: requirements-train.txt) fehlen
# im Image.

FROM python:3.12-slim AS bau
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
    && find /opt/venv -depth -type d -name tests -exec rm -rf {} + \
    && find /opt/venv \( -name "*.pyx" -o -name "*.pxd" -o -name "*.c" \) -delete \
    && /opt/venv/bin/pip uninstall -y -q pip
COPY routing_core.c /tmp/
# Rechenkern (routing_core.c: Routing, Speicher des Zwischengebiets, Vorregenindex); ohne ihn rechnet Python, 10-mal langsamer
RUN cc -O2 -shared -fPIC -o /tmp/_routing_core.so /tmp/routing_core.c -lm

FROM python:3.12-slim
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1
COPY --from=bau /opt/venv /opt/venv
# Nutzer und /app vorher anlegen und mit --chown kopieren (ein chown -R danach legte alle Dateien ein zweites Mal ins Image)
RUN useradd --create-home app && install -d -o app -g app /app
WORKDIR /app
COPY --chown=app:app . .
COPY --chown=app:app --from=bau /tmp/_routing_core.so /app/_routing_core.so
USER app
RUN touch /app/_routing_core.so \
    && python -c "import routing; assert routing._load_lib(), 'C-Rechenkern fehlt'" \
    && python -m compileall -q /app \
    && mkdir -p gui/archiv data/live

ENV INTERVAL_MIN=30 PORT=8080
EXPOSE 8080
VOLUME ["/app/data/live", "/app/gui/archiv"]
CMD ["sh", "deploy/run_live.sh"]
