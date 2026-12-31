ARG BUILD_FROM=python:3.12-slim-bookworm
FROM ${BUILD_FROM}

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
