# Agent Guide (`ha-wow-ah`)

## If You Are Running on the User's Gaming PC

Follow **[docs/gaming-pc-agent-setup.md](docs/gaming-pc-agent-setup.md)** end-to-end. It walks through:
1. Discovering the user's World of Warcraft `_retail_` and `WTF/Account/<ACCOUNT>/SavedVariables/` paths (Windows, Linux/Steam/Lutris/Bottles/Wine, or macOS).
2. Installing/updating `ha-wow-ah/addon/HaWowAhCompanion` into `_retail_/Interface/AddOns/HaWowAhCompanion`.
3. Storing the dedicated write-only `COMPANION_UPLOAD_TOKEN` (`haw_sync_...`) in a restricted file outside this repo.
4. Installing a persistent auto-starting background watcher (`scripts/sync_savedvars.py --watch`) pointing at `http://<HA-HOST>:8180/api/v1/companion/import` and verifying end-to-end health/uploads.

## If You Are Developing the Home Assistant Add-on

- Local dev server (embedded PostgreSQL via `pgserver`):
  - Demo data: `.venv/bin/python scripts/dev_local.py --seed-demo`
  - Live EU data: `.venv/bin/python scripts/dev_local.py --state-dir data/local_live`
- Verification suite:
  ```bash
  .venv/bin/ruff format --check ha-wow-ah tests scripts
  .venv/bin/ruff check ha-wow-ah tests scripts
  .venv/bin/mypy ha-wow-ah/app
  .venv/bin/pytest -v
  ```
- Security boundaries:
  - Ingress UI (`:8109`) accepts HA Ingress proxy traffic only (unless `DEV_MODE=1`).
  - Agent API (`:8180`) enforces strict bidirectional token isolation: read-only `/api/v1/*` and `/mcp` accept ONLY `AGENT_TOKEN` (`ha_wow_ah_agent_api` read-only DB role), while `POST /api/v1/companion/import` accepts ONLY `COMPANION_UPLOAD_TOKEN` (`haw_sync_...`).
