# ha-wow-ah

A **Home Assistant App (Add-on)** that ingests **World of Warcraft Auction House** data, cross-references it against your own WoW characters, exposes structured market & character data to **AI agents**, and generates actionable recommendations on what to do next to maximize Auction House gold making.

> **Handoff Note for Next Conversation:** This repository is initialized as a public workspace ready for a specialized conversation to design and implement the app. Start with the **Kickoff Checklist** below to confirm realm/version details, storage, and agent integration before coding.

---

## Goals & Architecture

1. **Home Assistant App (Add-on)**
   - Installable and configurable via Home Assistant (custom App repository: `repository.yaml`, `config.yaml`, `Dockerfile`, Ingress web UI, and optional HA sensors/notifications for high-value opportunities or price spikes).
   - Scheduled hourly polling aligned with Blizzard's Auction House snapshot cadence (`If-Modified-Since` / `Last-Modified` aware to avoid redundant fetches).

2. **Auction House & Game Data Ingestion**
   - Uses Blizzard's official **Battle.net Game Data API** (OAuth2 Client Credentials, read-only):
     - **Region-wide Commodities** (`/data/wow/auctions/commodities`) — reagents, consumables, crafting materials.
     - **Connected-Realm Auctions** (`/data/wow/connected-realm/{id}/auctions`) — gear, BoEs, mounts, battle pets, recipes.
     - **Static Item & Profession Metadata** — item names, quality/craft tiers (ranks), crafting recipes, reagent lists, and icons.
   - Persists time-series price history (min buyout, median/VWAP, market depth/quantity walls, hourly/daily rolling trends, and volatility).

3. **Character Cross-Referencing**
   - **Battle.net Profile API** (OAuth2 user auth, read-only) for account characters, realms, professions, and learned recipes.
   - **Optional In-Game Companion Sync** (e.g., syncing `SavedVariables` from addons like *TradeSkillMaster*, *CraftSim*, *Syndicator/Bagnon*, or a lightweight custom companion addon) for data Blizzard's web API does not expose:
     - Exact bags, reagent bank, Warband bank, and mailbox stock
     - Active auctions, cancel/undercut state, and realized sale ledger
     - Profession specialization knowledge points, skill, multicraft, resourcefulness, and concentration

4. **Agent Interface & AI Gold-Making Advisor**
   - Exposes structured query tools (e.g., **MCP server** and/or **HTTP/JSON API** + SQL views) so AI agents can analyze:
     - **Crafting profitability:** reagent cost vs. finished good price across quality ranks, factoring in the 5% AH cut, multicraft/resourcefulness procs, and concentration value.
     - **Flip / reset opportunities:** items priced significantly below rolling historical averages or thin market walls.
     - **Character-aware action plans:** prioritizes what *your specific characters* can craft, restock, buy, or post right now given learned recipes, current inventory, and available concentration/cooldowns.
   - Surfaces prioritized "what to do next" recommendations in the HA Ingress UI, HA notifications, and/or interactive agent sessions.

---

## Privacy & Compliance

- **Public Repo / Private Secrets:** Code is public and MIT-licensed; Battle.net API credentials (`client_id`/`client_secret`), OAuth tokens, character exports, and local databases must never be committed (excluded via `.gitignore`).
- **Blizzard ToS Compliance:** Strictly **read-only** API ingestion and **advisory** AI recommendations — zero in-game automation or botting.

---

## Kickoff Checklist for Specialized Conversation

Confirm these details with the user before writing code:

1. **WoW Flavor & Scope**
   - Which game version(s): **Retail**, **Classic Era / Anniversary**, **Cataclysm / MoP Classic**?
   - Region (`eu` vs `us`) and connected realm(s) to track.
   - Primary gold-making styles to optimize first (crafting/concentration, commodities flipping, BoE/transmog/pets, raid-night consumable cycles).
2. **Storage Backend**
   - Reuse the user's existing HA **PostgreSQL + TimescaleDB** instance (in a dedicated `wow_ah` schema) or run self-contained storage inside the HA App (SQLite / DuckDB)?
3. **Character Data Sources**
   - Start with **Battle.net Profile API** only (character list + professions + recipes), and/or add a lightweight sync endpoint for WoW `SavedVariables` (*CraftSim*, *TSM*, *Syndicator*, etc.) from the gaming PC?
4. **Agent Integration & Delivery**
   - How should agents consume the data: built-in **MCP server**, REST API, direct read-only DB views, or all of the above?
   - How should AI recommendations be delivered: on-demand interactive chat (e.g. via Antigravity + MCP), scheduled daily/pre-raid briefing in the HA App UI, and/or HA push notifications?
5. **Stack & MVP Milestone**
   - Choose stack (e.g. Python + FastAPI + asyncpg/SQLAlchemy or Rust/TypeScript).
   - MVP slice: HA App scaffold + Battle.net OAuth + hourly commodities & realm AH ingestion + basic price history + character profession sync + first agent query endpoint/MCP tool.

---

## License

MIT — see [LICENSE](./LICENSE).
