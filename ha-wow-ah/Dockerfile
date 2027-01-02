FROM docker.io/library/python:3.12-slim-bookworm

LABEL org.opencontainers.image.title="ha-wow-ah" \
      org.opencontainers.image.description="Statistically rigorous WoW EU Auction House ingestion & casual gold-making Home Assistant App" \
      org.opencontainers.image.source="https://github.com/r4nt/ha-wow-ah"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HA_WOW_AH_DATA_DIR=/data

WORKDIR /srv/ha-wow-ah

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /srv/ha-wow-ah/requirements.txt
RUN pip install --upgrade pip && pip install -r /srv/ha-wow-ah/requirements.txt

COPY app /srv/ha-wow-ah/app
COPY addon /srv/ha-wow-ah/addon
COPY run.sh /srv/ha-wow-ah/run.sh
RUN chmod +x /srv/ha-wow-ah/run.sh

EXPOSE 8109 8180

ENTRYPOINT ["/srv/ha-wow-ah/run.sh"]
