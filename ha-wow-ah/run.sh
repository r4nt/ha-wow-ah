#!/usr/bin/env bash
set -euo pipefail

cd /srv/ha-wow-ah

echo "[ha-wow-ah] Running database migrations..."
python -m app.db.migrate

echo "[ha-wow-ah] Starting Ingress UI (:8109), Agent REST/MCP (:8180), and EU AH ingestor..."
exec python -m app.runner
