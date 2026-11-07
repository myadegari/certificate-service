# --- Runtime image: DeckCraft headless pptx->pdf (no LibreOffice) ---
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    LANG=fa_IR.UTF-8 \
    LC_ALL=fa_IR.UTF-8

# Persian locale (matches LANG/LC_ALL above) + Arial-metric fonts for latin
# substitution + curl for the healthcheck. LibreOffice is gone: DeckCraft
# needs none of its runtime, which is the bulk of the image size and RAM.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        locales \
        fonts-liberation \
        curl && \
    rm -rf /var/lib/apt/lists/*

# Generate the Persian locale (append the entry, then generate; the
# `locale-gen <name>` argument form is unreliable on this base image).
RUN echo "fa_IR.UTF-8 UTF-8" >> /etc/locale.gen && locale-gen

# Certificate-template fonts. DeckCraft scans /usr/share/fonts itself (no
# fontconfig), so this directory is the one that matters.
COPY docker/fonts/ /usr/share/fonts/certificate-system/

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# DeckCraft CLI (the only render engine). Only the CLI is installed; the
# 120 MB GUI binary and icons stay unpacked.
COPY deckcraft-0.15.1-linux-x86_64.tar.gz /tmp/deckcraft.tar.gz
RUN tar -xzf /tmp/deckcraft.tar.gz -C /tmp \
        deckcraft-0.15.1-linux-x86_64/bin/deckcraft-cli && \
    mv /tmp/deckcraft-0.15.1-linux-x86_64/bin/deckcraft-cli /usr/local/bin/deckcraft-cli && \
    chmod 0755 /usr/local/bin/deckcraft-cli && \
    rm -rf /tmp/deckcraft.tar.gz /tmp/deckcraft-0.15.1-linux-x86_64

COPY app.py worker.py ./
COPY api/ ./api/
COPY core/ ./core/
COPY models/ ./models/
COPY services/ ./services/
COPY assets/ ./assets/
COPY templates/ ./templates/

RUN useradd -m appuser && \
    mkdir -p tmp temp_certificates /data && \
    chown -R appuser:appuser /app /data
USER appuser

EXPOSE 8000

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
