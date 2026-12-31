"""Continuous EU Auction House sync orchestrator (commodities, all EU realms, metadata)."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from app.blizzard.client import BlizzardAPIError, BlizzardClient, BlizzardNotFoundError
from app.config import Settings
from app.db.repositories import IngestorRepository, MarketReadRepository
from app.ha.supervisor import HASupervisorClient
from app.ingestion.diff_engine import (
    diff_commodities,
    diff_realm_auctions,
    parse_commodity_auctions,
    parse_realm_auctions,
)
from app.ingestion.state_store import ActiveAuctionStateStore

logger = logging.getLogger(__name__)
_TIER_SUFFIX_RE = re.compile(r"\s*\|\s*Tier\s*([123])$", re.IGNORECASE)
_WOW_MARKUP_RE = re.compile(r"\|[Aa]:[^|]+\|[aA]")


def _floor_hour(dt: datetime) -> datetime:
    utc = dt.astimezone(UTC)
    return utc.replace(minute=0, second=0, microsecond=0)


def _parse_item_payload(payload: dict[str, Any], *, is_commodity: bool = False) -> dict[str, Any]:
    item_id = int(payload["id"])
    name = str(payload.get("name") or f"Item #{item_id}")
    quality = str((payload.get("quality") or {}).get("type") or "COMMON")
    item_class = str((payload.get("item_class") or {}).get("name") or "")
    item_subclass = str((payload.get("item_subclass") or {}).get("name") or "")
    inv_type = str((payload.get("inventory_type") or {}).get("type") or "")
    item_level = int(payload.get("level") or 0)
    sell_price = int(payload.get("sell_price") or 0)
    purchase_price = int(payload.get("purchase_price") or 0)
    is_stackable = bool(payload.get("is_stackable", False))
    craft_tier: int | None = None
    base_name: str | None = None
    m = _TIER_SUFFIX_RE.search(name)
    if m:
        craft_tier = int(m.group(1))
        base_name = _TIER_SUFFIX_RE.sub("", name).strip()
    return {
        "item_id": item_id,
        "name": name,
        "quality": quality,
        "item_class": item_class,
        "item_subclass": item_subclass,
        "inventory_type": inv_type,
        "item_level": item_level,
        "sell_price_copper": sell_price,
        "purchase_price_copper": purchase_price,
        "is_stackable": is_stackable,
        "is_commodity": is_commodity or is_stackable,
        "craft_tier": craft_tier,
        "base_item_name": base_name,
        "icon_url": "",
    }


class MarketSyncOrchestrator:
    """Coordinates periodic EU AH polling, in-flight diffing, metadata refresh, and HA sensors."""

    def __init__(
        self,
        *,
        settings: Settings,
        blizzard: BlizzardClient,
        ingestor_repo: IngestorRepository,
        read_repo: MarketReadRepository,
        state_store: ActiveAuctionStateStore,
        ha_client: HASupervisorClient,
    ) -> None:
        self._settings = settings
        self._blizzard = blizzard
        self._ingestor = ingestor_repo
        self._read = read_repo
        self._state = state_store
        self._ha = ha_client
        self._comm_lock = asyncio.Lock()
        self._realm_lock = asyncio.Lock()
        self._meta_lock = asyncio.Lock()
        self._item_hydrate_lock = asyncio.Lock()
        self._last_metadata_run: datetime | None = None
        self._last_prune_run: datetime | None = None
        self._active_tasks: set[asyncio.Task[Any]] = set()

    def is_syncing(self) -> dict[str, bool]:
        return {
            "commodities": self._comm_lock.locked(),
            "realms": self._realm_lock.locked(),
            "metadata": self._meta_lock.locked() or self._item_hydrate_lock.locked(),
        }

    async def sync_commodities(self) -> dict[str, Any]:
        async with self._comm_lock:
            cursor = await self._ingestor.get_cursor("commodities")
            ims = (
                str(cursor["last_modified_raw"])
                if cursor and cursor.get("last_modified_raw")
                else None
            )
            try:
                res = await self._blizzard.fetch_commodities(if_modified_since=ims)
            except BlizzardAPIError as exc:
                await self._ingestor.mark_cursor_polled(
                    "commodities", status="error", error_message=str(exc)
                )
                return {"status": "error", "error": str(exc)}

            if res.not_modified:
                await self._ingestor.mark_cursor_polled("commodities", status="ok")
                return {"status": "not_modified"}

            raw_auctions = list((res.payload or {}).get("auctions") or [])
            bucket_at = _floor_hour(res.last_modified or datetime.now(UTC))

            # CPU-heavy parse + diff runs in worker thread so FastAPI event loop stays responsive
            prev_state = await asyncio.to_thread(self._state.load_scope, "commodities")
            curr_rows = await asyncio.to_thread(parse_commodity_auctions, raw_auctions)
            diff = await asyncio.to_thread(diff_commodities, prev_state, curr_rows, bucket_at)

            await self._ingestor.record_commodity_snapshot(
                diff,
                last_modified=res.last_modified,
                last_modified_raw=res.last_modified_raw,
            )
            await asyncio.to_thread(self._state.replace_scope, "commodities", diff.next_state)
            logger.info(
                "Ingested EU commodities (%d listings, %d items, %d T1 sales / %d units)",
                diff.total_auctions,
                len(diff.hourly_rows),
                diff.total_t1_sales,
                diff.total_t1_units,
            )
            return {
                "status": "ingested",
                "bucket_at": bucket_at.isoformat(),
                "auctions": diff.total_auctions,
                "items": len(diff.hourly_rows),
                "t1_proven_sales": diff.total_t1_sales,
                "t1_proven_units": diff.total_t1_units,
            }

    async def sync_connected_realms_index(self) -> int:
        realm_ids = await self._blizzard.fetch_connected_realm_ids()
        sem = asyncio.Semaphore(max(1, self._settings.realm_sync_concurrency))
        results: list[dict[str, Any]] = []

        async def _fetch_one(rid: int) -> None:
            async with sem:
                try:
                    data = await self._blizzard.fetch_connected_realm(rid)
                except BlizzardAPIError as exc:
                    logger.warning("Failed to fetch connected realm %s metadata: %s", rid, exc)
                    return
                realms_arr = data.get("realms") or []
                names = sorted(str(r.get("name") or "") for r in realms_arr if r.get("name"))
                primary = names[0] if names else f"ConnectedRealm-{rid}"
                locale = str(realms_arr[0].get("locale") or "") if realms_arr else ""
                results.append(
                    {
                        "connected_realm_id": rid,
                        "region": self._settings.blizzard_region,
                        "realm_names": names,
                        "primary_name": primary,
                        "locale": locale,
                        "population_type": str((data.get("population") or {}).get("type") or ""),
                        "status_type": str((data.get("status") or {}).get("type") or ""),
                    }
                )

        await asyncio.gather(*(_fetch_one(rid) for rid in realm_ids))
        return await self._ingestor.upsert_connected_realms(results)

    async def sync_all_connected_realms(self) -> dict[str, Any]:
        async with self._realm_lock:
            existing_realms = await self._read.list_connected_realms()
            if not existing_realms:
                await self.sync_connected_realms_index()
                existing_realms = await self._read.list_connected_realms()

            cursors = await self._ingestor.get_all_cursors()
            sem = asyncio.Semaphore(max(1, self._settings.realm_sync_concurrency))
            ingested = 0
            not_modified = 0
            errors = 0
            newest_bucket = _floor_hour(datetime.now(UTC))

            async def _sync_one(rid: int) -> None:
                nonlocal ingested, not_modified, errors
                scope_key = f"realm:{rid}"
                cur = cursors.get(scope_key)
                ims = (
                    str(cur["last_modified_raw"]) if cur and cur.get("last_modified_raw") else None
                )
                async with sem:
                    try:
                        res = await self._blizzard.fetch_realm_auctions(rid, if_modified_since=ims)
                        if res.not_modified:
                            not_modified += 1
                            await self._ingestor.mark_cursor_polled(scope_key, status="ok")
                            return

                        raw_auctions = list((res.payload or {}).get("auctions") or [])
                        bucket_at = _floor_hour(res.last_modified or datetime.now(UTC))
                        prev_state = await asyncio.to_thread(self._state.load_scope, scope_key)
                        curr_rows = await asyncio.to_thread(parse_realm_auctions, raw_auctions)
                        diff = await asyncio.to_thread(
                            diff_realm_auctions, rid, prev_state, curr_rows, bucket_at
                        )
                        await self._ingestor.record_realm_snapshot(
                            rid,
                            diff,
                            last_modified=res.last_modified,
                            last_modified_raw=res.last_modified_raw,
                        )
                        await asyncio.to_thread(
                            self._state.replace_scope, scope_key, diff.next_state
                        )
                        ingested += 1
                    except Exception as exc:
                        errors += 1
                        logger.warning("Failed syncing connected realm %s: %s", rid, exc)
                        await self._ingestor.mark_cursor_polled(
                            scope_key, status="error", error_message=str(exc)[:300]
                        )

            await asyncio.gather(
                *(_sync_one(int(r["connected_realm_id"])) for r in existing_realms)
            )
            eu_rolled = 0
            if ingested > 0:
                eu_rolled = await self._ingestor.rollup_eu_realm_hourly(newest_bucket)
            logger.info(
                "EU realms sync done: %d ingested, %d unchanged, %d errors, %d EU rollups",
                ingested,
                not_modified,
                errors,
                eu_rolled,
            )
            return {
                "ingested": ingested,
                "not_modified": not_modified,
                "errors": errors,
                "eu_rolled": eu_rolled,
            }

    async def sync_missing_items(self, *, batch_limit: int = 100) -> int:
        async with self._item_hydrate_lock:
            missing_ids = await self._ingestor.list_missing_item_ids(limit=batch_limit)
            if not missing_ids:
                return 0
            sem = asyncio.Semaphore(max(1, min(8, self._settings.realm_sync_concurrency)))
            fetched: list[dict[str, Any]] = []

            async def _fetch_item(iid: int) -> None:
                async with sem:
                    try:
                        payload = await self._blizzard.fetch_item(iid, background=True)
                    except BlizzardNotFoundError:
                        # Record 404 placeholder so continuous hydration never retries it forever
                        fetched.append(
                            {
                                "item_id": iid,
                                "name": f"Item #{iid}",
                                "quality": "UNKNOWN",
                                "item_class": "Unavailable",
                                "item_subclass": "",
                                "inventory_type": "",
                                "item_level": 0,
                                "sell_price_copper": 0,
                                "purchase_price_copper": 0,
                                "is_stackable": False,
                                "is_commodity": False,
                                "craft_tier": None,
                                "base_item_name": None,
                                "icon_url": "",
                            }
                        )
                        return
                    except BlizzardAPIError:
                        return
                    if payload and payload.get("id"):
                        fetched.append(_parse_item_payload(payload))

            await asyncio.gather(*(_fetch_item(iid) for iid in missing_ids))
            return await self._ingestor.upsert_items(fetched)

    async def _run_item_hydration_forever(self, stop_event: asyncio.Event) -> None:
        """Continuously hydrate missing item metadata at ~7.5 req/s (<30k/hr) until backlog=0."""
        logger.info("Continuous item metadata hydration loop started (<=7.5 req/s, <27k/hr)")
        hydrated_since_log = 0
        while not stop_event.is_set():
            try:
                if (
                    not self._blizzard.is_configured()
                    or self._comm_lock.locked()
                    or self._realm_lock.locked()
                ):
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                    continue

                n = await self.sync_missing_items(batch_limit=100)
                if n > 0:
                    hydrated_since_log += n
                    if hydrated_since_log >= 500:
                        reconciled = await self._ingestor.reconcile_craft_tiers_and_recipes()
                        remaining = await self._ingestor.count_missing_item_ids()
                        rstats = self._blizzard.rate_stats()
                        logger.info(
                            "Item hydration progress: +%d items (%d remaining, %d/%d req/hr, "
                            "tiered +%d / linked +%d recipes)",
                            hydrated_since_log,
                            remaining,
                            rstats["requests_last_hour"],
                            rstats["hourly_limit"],
                            reconciled["items_tiered"],
                            reconciled["tiered_recipes_linked"],
                        )
                        hydrated_since_log = 0
                    continue

                if hydrated_since_log > 0:
                    reconciled = await self._ingestor.reconcile_craft_tiers_and_recipes()
                    logger.info(
                        "Item hydration backlog cleared (+%d final items, tiered +%d / linked +%d)",
                        hydrated_since_log,
                        reconciled["items_tiered"],
                        reconciled["tiered_recipes_linked"],
                    )
                    hydrated_since_log = 0
                await asyncio.wait_for(stop_event.wait(), timeout=120.0)
            except TimeoutError:
                continue
            except Exception:
                logger.exception("Error in continuous item hydration loop")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=30.0)
                except TimeoutError:
                    continue

    async def sync_professions_and_recipes(self, *, max_recipes_per_tier: int | None = None) -> int:
        """Fetch all current-expansion crafting recipes & reagents from Blizzard Static API."""
        async with self._meta_lock:
            profs = await self._blizzard.fetch_professions_index()
            recipes_out: list[dict[str, Any]] = []
            reagents_out: list[dict[str, Any]] = []
            sem = asyncio.Semaphore(max(1, self._settings.realm_sync_concurrency))

            for prof in profs:
                pid = int(prof.get("id") or 0)
                pname = str(prof.get("name") or "")
                if not pid:
                    continue
                try:
                    pdetail = await self._blizzard.fetch_profession(pid)
                except BlizzardAPIError:
                    continue
                tiers = list(pdetail.get("skill_tiers") or [])
                if not tiers:
                    continue
                # Pick highest skill_tier_id (current expansion tier)
                latest_tier = max(tiers, key=lambda t: int(t.get("id") or 0))
                tid = int(latest_tier.get("id") or 0)
                tname = str(latest_tier.get("name") or "")
                if not tid:
                    continue
                try:
                    tdetail = await self._blizzard.fetch_skill_tier(pid, tid)
                except BlizzardAPIError:
                    continue

                recipe_ids: list[int] = []
                for cat in tdetail.get("categories") or []:
                    for rec in cat.get("recipes") or []:
                        if rec.get("id"):
                            recipe_ids.append(int(rec["id"]))
                recipe_ids = sorted(set(recipe_ids))
                if max_recipes_per_tier is not None:
                    recipe_ids = recipe_ids[:max_recipes_per_tier]

                async def _fetch_recipe(
                    rid: int,
                    _pid: int = pid,
                    _pname: str = pname,
                    _tid: int = tid,
                    _tname: str = tname,
                ) -> None:
                    async with sem:
                        try:
                            rd = await self._blizzard.fetch_recipe(rid)
                        except BlizzardAPIError:
                            return
                    if not rd or not rd.get("id"):
                        return
                    qty_obj = rd.get("crafted_quantity") or {}
                    q_min = float(qty_obj.get("minimum") or qty_obj.get("value") or 1.0)
                    q_max = float(qty_obj.get("maximum") or qty_obj.get("value") or q_min)
                    crafted = rd.get("crafted_item") or {}
                    crafted_id = int(crafted["id"]) if crafted.get("id") else None
                    raw_name = str(rd.get("name") or f"Recipe #{rid}")
                    clean_name = _WOW_MARKUP_RE.sub("", raw_name).strip()
                    mod_slots = rd.get("modified_crafting_slots") or []
                    slot_names = [
                        str((s.get("slot_type") or {}).get("name") or "")
                        for s in mod_slots
                        if isinstance(s, dict) and (s.get("slot_type") or {}).get("name")
                    ]
                    recipes_out.append(
                        {
                            "recipe_id": rid,
                            "profession_id": _pid,
                            "profession_name": _pname,
                            "skill_tier_id": _tid,
                            "skill_tier_name": _tname,
                            "name": clean_name,
                            "crafted_item_id": crafted_id,
                            "crafted_item_id_r1": None,
                            "crafted_item_id_r2": None,
                            "crafted_item_id_r3": None,
                            "crafted_qty_min": q_min,
                            "crafted_qty_max": q_max,
                            "concentration_cost": None,
                            "has_unquantified_slots": len(slot_names) > 0,
                            "unquantified_slot_names": slot_names,
                        }
                    )
                    for reag in rd.get("reagents") or []:
                        item_obj = reag.get("reagent") or {}
                        if item_obj.get("id") and int(reag.get("quantity") or 0) > 0:
                            reagents_out.append(
                                {
                                    "recipe_id": rid,
                                    "item_id": int(item_obj["id"]),
                                    "quantity": int(reag["quantity"]),
                                    "is_optional": False,
                                }
                            )

                await asyncio.gather(*(_fetch_recipe(rid) for rid in recipe_ids))

            upserted = await self._ingestor.upsert_recipes(recipes_out, reagents_out)
            await self._ingestor.reconcile_craft_tiers_and_recipes()
            return upserted

    async def publish_ha_sensors(self) -> None:
        overview = await self._read.get_market_overview()
        counts = overview.get("counts") or {}
        realms = overview.get("realms_sync") or {}
        dash = await self._read.get_dashboard_opportunities(per_strategy=3)
        all_opps = [
            *dash["hard_floors"],
            *dash["concentration"],
            *dash["commodity_cycles"],
            *dash["crafting"],
            *dash["arbitrage"],
        ]
        headline = all_opps[0].action_summary if all_opps else None
        char_plans = await self._read.get_character_action_plans()
        await self._ha.publish_market_sensors(
            proven_trades_24h=int(counts.get("proven_trades_24h") or 0),
            proven_units_24h=int(counts.get("proven_units_24h") or 0),
            realms_synced=int(realms.get("realms_ok") or 0),
            total_realms=int(counts.get("known_connected_realms") or 0),
            top_opportunity_count=len(all_opps),
            top_headline=headline,
            concentration_alerts=char_plans.get("near_cap_alerts") or [],
        )

    def spawn_background_task(self, coro: Any) -> bool:
        task = asyncio.create_task(coro)
        self._active_tasks.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            self._active_tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.error("Background sync task failed", exc_info=exc)

        task.add_done_callback(_on_done)
        return True

    async def run_once(self) -> None:
        if not self._blizzard.is_configured():
            logger.info("Battle.net credentials not configured yet; waiting for setup on /setup")
            return
        if self._settings.sync_commodities_enabled:
            await self.sync_commodities()
        if self._settings.sync_connected_realms_enabled:
            await self.sync_all_connected_realms()

        now = datetime.now(UTC)
        if self._last_metadata_run is None or now - self._last_metadata_run >= timedelta(
            hours=self._settings.metadata_refresh_hours
        ):
            try:
                await self.sync_connected_realms_index()
                await self.sync_professions_and_recipes()
                self._last_metadata_run = now
            except BlizzardAPIError as exc:
                logger.warning("Metadata refresh skipped/failed: %s", exc)
        else:
            await self._ingestor.reconcile_craft_tiers_and_recipes()

        if self._last_prune_run is None or now - self._last_prune_run >= timedelta(hours=24):
            pruned = await self._ingestor.prune_old_history(
                hourly_days=self._settings.retention_days_hourly,
                proven_sales_days=self._settings.retention_days_proven_sales,
            )
            logger.info("Retention prune summary: %s", pruned)
            self._last_prune_run = now

        await self.publish_ha_sensors()

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        interval_sec = max(300, self._settings.poll_interval_minutes * 60)
        logger.info("EU AH sync scheduler started (poll interval %ds)", interval_sec)

        async def _ah_poll_loop() -> None:
            while not stop_event.is_set():
                try:
                    await self.run_once()
                except Exception:
                    logger.exception("Unhandled error in EU AH sync cycle")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
                except TimeoutError:
                    continue

        await asyncio.gather(
            _ah_poll_loop(),
            self._run_item_hydration_forever(stop_event),
        )

    async def shutdown(self) -> None:
        for task in list(self._active_tasks):
            task.cancel()
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
        await self._blizzard.close()
        self._state.close()
